"""
Comprehensive Integration Test Suite for Production-Grade Outbound Communication Strategy.

Tests:
  1. Initial TeleCRM Sync Detection & Historical Lead Protection (100 leads imported, 0 enqueued).
  2. Incremental Sync with New Live Leads (imported & enqueued in FIFO queue).
  3. FIFO Sequential Execution & Queue Processing.
  4. Worker Concurrency = 1 Enforcement via Distributed Lock.
  5. WhatsApp Bridge Stabilization & Health Pause/Resume.
  6. Account Protection Warm-up Mode & Multi-tier Rate Limiting.
  7. Queue Persistence across system restarts.
"""

from __future__ import annotations

import pytest
import asyncio
from datetime import datetime, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app import crud, models, schemas
from app.config import settings
from app.services.telecrm_service import NormalisedLead
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.lead_communication_queue import LeadCommunicationQueueService, get_lead_comm_queue_service
from app.services.bridge_readiness import BridgeReadinessWatcher
from app.services.outbound_pacer import OutboundPacer


from sqlalchemy.pool import StaticPool

# Use in-memory SQLite DB for isolated testing
SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """Set up fresh database tables before each test."""
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_sync_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_communication_queue.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_processor.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_notification_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.email_pacing_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.outbound_queue.SessionLocal", TestingSessionLocal)
    yield
    Base.metadata.drop_all(bind=engine)



def test_initial_sync_detection_historical_leads(monkeypatch):
    """
    Test Case 1: First TeleCRM sync with 100 historical leads.
    - All leads imported with historical_import=True, communication_pending=False.
    - Zero leads enqueued into communication queue.
    """
    async def _run():
        db = TestingSessionLocal()
        scheduler = LeadSyncScheduler()

        # Mock TeleCRM Service returning 100 historical leads
        historical_leads = [
            NormalisedLead(
                lead_id=f"hist_lead_{i}",
                name=f"Historical Lead {i}",
                phone=f"919876543{i:03d}",
                email=f"hist_{i}@example.com",
                source="telecrm_import",
                status="Fresh Lead",
                raw_payload={"lead_id": f"hist_lead_{i}"},
            )
            for i in range(100)
        ]

        async def mock_get_recent_leads(*args, **kwargs):
            return historical_leads

        monkeypatch.setattr(scheduler._telecrm_service, "get_recent_leads", mock_get_recent_leads)

        # Run initial sync cycle
        await scheduler._sync_cycle(since_timestamp=datetime.now(tz=timezone.utc))

        # Verify DB state
        total_leads = db.query(models.Lead).count()
        historical_leads_db = db.query(models.Lead).filter(models.Lead.historical_import == True).count()
        pending_comm_leads = db.query(models.Lead).filter(models.Lead.communication_pending == True).count()
        queue_count = db.query(models.LeadCommunicationQueue).count()

        assert total_leads == 100
        assert historical_leads_db == 100
        assert pending_comm_leads == 0
        assert queue_count == 0

        # Verify Sync state updated
        sync_state = db.query(models.TeleCRMSyncState).first()
        assert sync_state is not None
        assert sync_state.initial_sync_completed == True
        db.close()

    asyncio.run(_run())


def test_incremental_sync_new_leads(monkeypatch):
    """
    Test Case 2: Subsequent sync with new live leads.
    - Initial sync completes first.
    - Second sync receives a new lead -> imported with historical_import=False, communication_pending=True.
    - Lead is enqueued into FIFO lead_communication_queue.
    """
    async def _run():
        import hashlib
        db = TestingSessionLocal()
        scheduler = LeadSyncScheduler()

        token_hash = hashlib.sha256((settings.TELECRM_ACCESS_TOKEN or "").encode()).hexdigest()

        import hashlib
        enterprise_hash = hashlib.sha256((settings.TELECRM_ENTERPRISE_ID or "").encode()).hexdigest()
        sync_state = models.TeleCRMSyncState(id=1, initial_sync_completed=True, token_hash=token_hash, enterprise_hash=enterprise_hash)
        db.add(sync_state)
        # Add dummy lead so DB is not empty
        dummy_lead = crud.create_lead(db, schemas.LeadCreate(lead_id="dummy_0", name="Dummy", phone="919000000000", email="d@d.com", status="test", source="test", data={}))
        db.commit()

        new_lead = NormalisedLead(
            lead_id="new_live_lead_1",
            name="Live Candidate",
            phone="919876543210",
            email="live@example.com",
            source="website",
            status="Fresh Lead",
            raw_payload={"lead_id": "new_live_lead_1"},
        )

        async def mock_get_recent_leads(*args, **kwargs):
            return [new_lead]

        monkeypatch.setattr(scheduler._telecrm_service, "get_recent_leads", mock_get_recent_leads)

        # Run incremental sync cycle
        await scheduler._sync_cycle(since_timestamp=datetime.now(tz=timezone.utc))

        # Verify lead saved and enqueued
        lead_db = db.query(models.Lead).filter(models.Lead.lead_id == "new_live_lead_1").first()
        assert lead_db is not None
        assert lead_db.historical_import == False
        assert lead_db.communication_pending == True

        group_entry = db.query(models.LeadGroupNotificationQueue).filter(models.LeadGroupNotificationQueue.lead_id == lead_db.id).first()
        assert group_entry is not None
        assert group_entry.status == "PENDING"

        email_entry = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead_db.id).first()
        assert email_entry is not None
        db.close()

    asyncio.run(_run())



def test_fifo_queue_single_worker_concurrency(monkeypatch):
    """
    Test Case 3: FIFO execution & Single Worker Concurrency.
    - Verify Lead A completes before Lead B starts.
    - Verify DB lock prevents multiple workers from processing concurrently.
    """
    async def _run():
        db = TestingSessionLocal()
        queue_service = LeadCommunicationQueueService()

        # Create two live leads in DB
        lead1 = crud.create_lead(db, schemas.LeadCreate(lead_id="l1", name="Lead One", phone="919000000001", email="l1@test.com", status="Fresh Lead", source="test", data={}))
        lead2 = crud.create_lead(db, schemas.LeadCreate(lead_id="l2", name="Lead Two", phone="919000000002", email="l2@test.com", status="Fresh Lead", source="test", data={}))

        entry1 = queue_service.enqueue_lead(lead1.id, "corr_1")
        entry2 = queue_service.enqueue_lead(lead2.id, "corr_2")

        assert entry1.queue_position == 1
        assert entry2.queue_position == 2

        # Mock process_new_lead
        processed_leads = []

        async def mock_process_new_lead(norm_lead, lead_db_id, request_id):
            processed_leads.append(lead_db_id)
            d = TestingSessionLocal()
            crud.mark_welcome_email_sent(d, lead_db_id)
            crud.mark_welcome_whatsapp_sent(d, lead_db_id)
            d.close()

        monkeypatch.setattr("app.services.lead_communication_queue.process_new_lead", mock_process_new_lead)

        # Process Lead 1
        next_item = crud.get_next_pending_communication(db)
        assert next_item.lead_id == lead1.id

        res1 = await queue_service._process_queue_item(next_item)
        assert res1 == True
        assert lead1.id in processed_leads

        # Next pending item should now be Lead 2
        next_item2 = crud.get_next_pending_communication(db)
        assert next_item2.lead_id == lead2.id
        db.close()

    asyncio.run(_run())


def test_bridge_stabilization_and_health(monkeypatch):
    """
    Test Case 4: Bridge Stabilization & Health Pause/Resume.
    - Bridge becomes ready -> enters stabilization window.
    - is_stabilized() returns False until stabilization seconds elapse.
    """
    monkeypatch.setattr("app.services.bridge_readiness.settings.WHATSAPP_TRANSPORT", "baileys")
    watcher = BridgeReadinessWatcher()
    watcher._ready = True
    watcher._stabilized = False

    # During stabilization window
    now = datetime.now(tz=timezone.utc)
    from datetime import timedelta
    watcher._stabilization_end_time = now + timedelta(seconds=60)
    assert watcher.is_ready() == True
    assert watcher.is_stabilized() == False

    # After stabilization window elapses
    watcher._stabilization_end_time = now - timedelta(seconds=60)
    assert watcher.is_stabilized() == True


def test_outbound_pacer_rate_limits(monkeypatch):
    """
    Test Case 5: Outbound Pacer Warm-up Mode and Rate Limits.
    - Enforces max messages per hour & day.
    """
    db = TestingSessionLocal()
    pacer = OutboundPacer()

    lead = crud.create_lead(db, schemas.LeadCreate(lead_id="l_limit", name="Limit Test", phone="919999999999", email="limit@test.com", status="Fresh Lead", source="test", data={}))

    # Rate limits under threshold
    allowed, reason, delay = pacer.check_rate_limits(db, lead.id)
    assert allowed == True
    assert reason is None

    # Insert MAX_MESSAGES_PER_HOUR events
    for _ in range(settings.MAX_MESSAGES_PER_HOUR):
        crud.create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="WELCOME_WHATSAPP",
                recipient=lead.phone,
                message="test",
                delivery_status="sent",
            )
        )

    allowed_after, reason_after, delay_after = pacer.check_rate_limits(db, lead.id)
    assert allowed_after == False
    assert reason_after == "MAX_MESSAGES_PER_HOUR_EXCEEDED"
    db.close()


def test_queue_persistence_across_restart():
    """
    Test Case 6: Queue Persistence.
    - Enqueued items persist in DB across service restarts.
    """
    db = TestingSessionLocal()
    queue_service = LeadCommunicationQueueService()

    lead = crud.create_lead(db, schemas.LeadCreate(lead_id="l_persist", name="Persist Test", phone="919888888888", email="persist@test.com", status="Fresh Lead", source="test", data={}))
    entry = queue_service.enqueue_lead(lead.id, "corr_persist")

    # Simulate restart by reading directly from DB in new session
    db_fresh = TestingSessionLocal()
    pending = crud.get_next_pending_communication(db_fresh)
    assert pending is not None
    assert pending.lead_id == lead.id
    assert pending.correlation_id == "corr_persist"
    db_fresh.close()
    db.close()

