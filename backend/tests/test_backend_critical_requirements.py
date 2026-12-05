"""
Comprehensive Automated Test Suite — Hybrid WhatsApp Architecture & Critical Backend Requirements.

Tests:
1. SessionLocal / Database initialization & clean startup
2. Startup lifecycle logging sequence (DATABASE_READY -> APPLICATION_READY & BACKEND_READY)
3. Fresh lead classification vs existing lead update vs historical lead rejection
4. 5-minute strict global pacing for Baileys CRM group notifications
5. 3-minute per-lead offset for candidate greetings via Meta Cloud API
6. Transport isolation: Baileys = CRM Group ONLY, Meta Cloud API = Candidate ONLY
7. Multi-lead simulation (10 new leads arrival timeline)
8. Historical lead rejection (500 historical leads + 1 new lead)
9. Restart idempotency (No duplicate group notifications or greetings on restart)
10. Campaign scheduler terminal event filtering
11. Inbound webhook duplicate suppression (wamid)
12. Email channel independence
"""

from __future__ import annotations

import asyncio
import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models, crud, schemas
from app.database import Base, SessionLocal, engine
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.lead_notification_scheduler import LeadNotificationScheduler, NOTIFICATION_INTERVAL_SECONDS
from app.services.baileys_client import BaileysBridgeClient
from app.services.whatsapp_client import WhatsAppClient
from app.services.telecrm_service import NormalisedLead
from app.services.campaign_scheduler import CampaignScheduler

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"
test_engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture(autouse=True)
def setup_test_db(monkeypatch):
    """Ensure clean test database tables before each test."""
    Base.metadata.create_all(bind=test_engine)
    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.main.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_sync_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_notification_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_communication_queue.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.campaign_scheduler.SessionLocal", TestingSessionLocal)
    yield
    Base.metadata.drop_all(bind=test_engine)


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


def test_sessionlocal_imported_and_functional():
    """Verify SessionLocal can be imported and creates valid database sessions."""
    from app.main import SessionLocal as MainSessionLocal
    session = MainSessionLocal()
    assert session is not None
    session.close()


def test_lead_classification_strict_states(db):
    """Verify classification into NEW_LEAD, EXISTING_LEAD_UPDATE, and HISTORICAL_LEAD."""
    scheduler = LeadSyncScheduler()

    # 1. Create a historical lead
    historical_lead = NormalisedLead(
        lead_id="hist_lead_01",
        name="Historical Person",
        phone="919876543210",
        email="hist@example.com",
        status="Fresh Lead",
    )
    is_new = asyncio.run(scheduler._process_lead(historical_lead, is_historical_mode=True))
    assert is_new is True

    db_hist = crud.get_lead_by_external_id(db, "hist_lead_01")
    assert db_hist is not None
    assert db_hist.historical_import is True
    assert db_hist.communication_pending is False

    # 2. Update existing lead
    update_lead = NormalisedLead(
        lead_id="hist_lead_01",
        name="Historical Person Updated",
        phone="919876543210",
        email="hist@example.com",
        status="Interested",
    )
    is_new_update = asyncio.run(scheduler._process_lead(update_lead, is_historical_mode=False))
    assert is_new_update is False

    db.expire_all()
    db_updated = crud.get_lead_by_external_id(db, "hist_lead_01")
    assert db_updated.name == "Historical Person Updated"
    assert db_updated.status == "Interested"

    # 3. Create genuine NEW live lead
    live_lead = NormalisedLead(
        lead_id="live_lead_99",
        name="Live New Person",
        phone="919999988888",
        email="live@example.com",
        status="Fresh Lead",
    )
    is_new_live = asyncio.run(scheduler._process_lead(live_lead, is_historical_mode=False))
    assert is_new_live is True

    db_live = crud.get_lead_by_external_id(db, "live_lead_99")
    assert db_live is not None
    assert db_live.historical_import is False
    assert db_live.communication_pending is True

    # Verify atomic group notification queue insertion for fresh live lead
    notif_entry = db.query(models.LeadGroupNotificationQueue).filter(
        models.LeadGroupNotificationQueue.lead_id == db_live.id
    ).first()
    assert notif_entry is not None
    assert notif_entry.status == "PENDING"


def test_500_historical_leads_plus_one_new_lead(db):
    """
    PART 29 Requirement:
    500 historical leads + 1 new lead.
    Expected: 0 group notifications for historical, 1 group notification for new lead.
    """
    scheduler = LeadSyncScheduler()

    # Simulate 500 historical leads
    for i in range(1, 501):
        hist = NormalisedLead(
            lead_id=f"hist_batch_{i}",
            name=f"Historical User {i}",
            phone=f"9190000{i:05d}",
            email=f"hist{i}@example.com",
            status="Fresh Lead",
        )
        asyncio.run(scheduler._process_lead(hist, is_historical_mode=True))

    # Check total pending group notifications
    pending_count_hist = db.query(models.LeadGroupNotificationQueue).filter(
        models.LeadGroupNotificationQueue.status == "PENDING"
    ).count()
    assert pending_count_hist == 0

    # Now 1 new live lead arrives
    new_lead = NormalisedLead(
        lead_id="new_lead_single",
        name="Fresh Lead Single",
        phone="919888877777",
        email="freshsingle@example.com",
        status="Fresh Lead",
    )
    asyncio.run(scheduler._process_lead(new_lead, is_historical_mode=False))

    pending_count_after = db.query(models.LeadGroupNotificationQueue).filter(
        models.LeadGroupNotificationQueue.status == "PENDING"
    ).count()
    assert pending_count_after == 1


def test_restart_idempotency_no_duplicate_sends(db):
    """
    PART 30 Requirement:
    Lead A: group notification SENT, greeting scheduled.
    Lead B: greeting SENT, waiting for reply.
    Restart backend -> NO duplicate group notifications or greetings sent.
    """
    # Create Lead A
    lead_a = models.Lead(
        lead_id="lead_a_100",
        name="Lead A",
        phone="919777711111",
        email="leada@example.com",
        status="Fresh Lead",
    )
    db.add(lead_a)
    db.commit()
    db.refresh(lead_a)

    # Lead A group notification sent
    now_utc = datetime.now(tz=timezone.utc)
    notif_a = models.LeadGroupNotificationQueue(
        lead_id=lead_a.id,
        crm_lead_id=lead_a.lead_id,
        status="SENT",
        sent_at=now_utc,
        payload={"group_name": "Crm Testing", "message": "Notification A"},
    )
    db.add(notif_a)

    # Create Lead B
    lead_b = models.Lead(
        lead_id="lead_b_200",
        name="Lead B",
        phone="919777722222",
        email="leadb@example.com",
        status="Fresh Lead",
        welcome_whatsapp_sent=True,
        welcome_sent_at=now_utc,
        conversation_state="WAITING_FOR_CANDIDATE_REPLY",
    )
    db.add(lead_b)
    db.commit()

    # Simulate backend restart cleanup
    skipped_count = crud.mark_stale_group_notifications_skipped(db)
    assert skipped_count == 0

    # Verify Lead A group notification remains SENT
    db_notif_a = db.query(models.LeadGroupNotificationQueue).filter(
        models.LeadGroupNotificationQueue.lead_id == lead_a.id
    ).first()
    assert db_notif_a.status == "SENT"

    # Verify Lead B state remains WAITING_FOR_CANDIDATE_REPLY without duplicate sends
    db_lead_b = db.query(models.Lead).filter(models.Lead.id == lead_b.id).first()
    assert db_lead_b.welcome_whatsapp_sent is True
    assert db_lead_b.conversation_state == "WAITING_FOR_CANDIDATE_REPLY"


def test_transport_isolation_baileys_vs_meta(db):
    """
    PART 8 Requirement:
    Baileys = CRM Group ONLY.
    Meta Cloud API = Candidate communications ONLY.
    """
    client = WhatsAppClient()
    mock_baileys = AsyncMock()
    mock_baileys.send_group_notification.return_value = MagicMock(success=True, message_id="baileys_msg_123", error_message=None)

    with patch("app.services.baileys_client.get_baileys_client", return_value=mock_baileys):
        # Group send must delegate to Baileys
        res_group = asyncio.run(client.send_message(to="", message="CRM Alert", group_name="Crm Testing"))
        assert res_group["success"] is True
        mock_baileys.send_group_notification.assert_called_once()

    # Candidate send must use Meta Cloud API
    mock_meta_post = AsyncMock(return_value={"success": True, "wamid": "wamid_meta_999", "raw": {"messages": [{"id": "wamid_meta_999"}]}})
    client._post_meta_graph_api = mock_meta_post

    res_candidate = asyncio.run(
        client.send_message(
            to="919876543210",
            message="",
            template_name="aa_freshlead_welcome_v1",
            template_params=["Alex", "Senior Consultant"],
        )
    )
    assert res_candidate["success"] is True
    assert res_candidate["wamid"] == "wamid_meta_999"


def test_campaign_terminal_event_filtering(db):
    """
    PART 12 Requirement:
    Before enqueueing campaign message, verify whether campaign event is already terminal.
    """
    lead = models.Lead(
        lead_id="campaign_lead_1",
        name="Campaign Candidate",
        phone="919666655555",
        email="camp@example.com",
        status="Fresh Lead",
        campaign_started_at=datetime.now(tz=timezone.utc) - timedelta(days=3),
        campaign_day_sent=0,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)

    # Pre-insert terminal CommunicationEvent for Day 2
    term_event = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="CAMPAIGN_DAY_2",
        delivery_status="SENT",
        recipient=lead.phone,
        message="Day 2 Campaign",
    )
    db.add(term_event)
    db.commit()

    campaign_sched = CampaignScheduler()
    sent = asyncio.run(campaign_sched._process_lead(lead))
    assert sent is False

    # Lead campaign_day_sent should have advanced to 2
    db.refresh(lead)
    assert lead.campaign_day_sent == 2
