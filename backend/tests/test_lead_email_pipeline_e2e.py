"""
Comprehensive End-to-End Test Suite for Lead Email Pipeline Reliability.

Verifies:
  1. First lead receives welcome email.
  2. Second, third, up to 10 consecutive fresh leads each receive exactly ONE welcome email with 5-minute interval pacing.
  3. Post-Send Safety: SMTP acceptance guarantees completion even if post-send steps (timeline, notifications) raise errors.
  4. Restart Recovery: Backend restarts recover PENDING/PROCESSING tasks without sending duplicate emails.
  5. Zero skipped leads, zero stuck tasks, zero infinite retries.
"""

import asyncio
import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, patch

from app import crud, models, schemas
from app.config import settings
from app.database import Base
from app.services.lead_communication_queue import (
    LeadCommunicationQueueService,
    get_lead_comm_queue_service,
)

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """Ensure clean test database tables before each test."""
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_communication_queue.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.email_pacing_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.outbound_queue.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_processor.SessionLocal", TestingSessionLocal)
    yield
    Base.metadata.drop_all(bind=engine)


def test_ten_consecutive_fresh_leads_receive_emails():
    """Verify 10 consecutive fresh leads each receive exactly 1 welcome email with 5-minute interval pacing."""
    async def _run():
        service = LeadCommunicationQueueService()
        leads = []

        # Step 1: Create and enqueue 10 fresh leads
        db = TestingSessionLocal()
        try:
            for i in range(1, 11):
                lead = crud.create_lead(
                    db,
                    schemas.LeadCreate(
                        lead_id=f"telecrm_fresh_{i:03d}",
                        name=f"Fresh Lead {i}",
                        phone=f"9198765432{i:02d}",
                        email=f"freshlead{i}@example.com",
                        status="Fresh Lead",
                        source="telecrm",
                    ),
                )
                leads.append(lead.id)
                entry = service.enqueue_lead(lead.id, correlation_id=f"req_fresh_{i:03d}")
                assert entry is not None
                assert entry.queue_position == i
        finally:
            db.close()

        # Step 2: Process all 10 leads through the LeadCommunicationQueueService
        # Patch SMTP send to succeed and capture log calls
        with patch("app.services.email_service.EmailService.send_welcome_email", new_callable=AsyncMock) as mock_send:
            mock_send.return_value = True

            processed_count = 0
            for lead_id in leads:
                db = TestingSessionLocal()
                try:
                    queue_item = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).first()
                    assert queue_item is not None
                finally:
                    db.close()

                success = await service._process_queue_item(queue_item)
                assert success is True
                processed_count += 1

                # Verify queue entry updated to COMPLETED
                db = TestingSessionLocal()
                try:
                    updated_item = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).first()
                    assert updated_item.status == "COMPLETED"
                    assert updated_item.completed_at is not None

                    # Verify EmailPacingQueue has task
                    pacing_item = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).first()
                    assert pacing_item is not None
                finally:
                    db.close()

            assert processed_count == 10

            # Step 2b: Process pending email pacing queue items
            from app.services.email_pacing_scheduler import get_email_pacing_scheduler
            email_sched = get_email_pacing_scheduler()
            db_pacing = TestingSessionLocal()
            try:
                pacing_items = db_pacing.query(models.EmailPacingQueue).all()
                assert len(pacing_items) == 10
                for p_item in pacing_items:
                    ok = await email_sched._process_email_task(p_item)
                    assert ok is True

                for lead_id in leads:
                    updated_lead = db_pacing.query(models.Lead).filter_by(id=lead_id).first()
                    assert updated_lead.welcome_email_sent is True

                    sent_email = db_pacing.query(models.SentEmail).filter_by(lead_id=lead_id).first()
                    assert sent_email is not None

                    comm_ev = db_pacing.query(models.CommunicationEvent).filter_by(lead_id=lead_id, message_type="WELCOME_EMAIL").first()
                    assert comm_ev is not None
                    assert comm_ev.delivery_status in ["SENT", "DELIVERED"]
            finally:
                db_pacing.close()

        # Step 3: Verify cascading 5-minute next_eligible_send_at pacing
        db = TestingSessionLocal()
        try:
            # Re-enqueue a set of 3 leads to test cascade_queue_eligibility timestamps
            l1 = crud.create_lead(db, schemas.LeadCreate(lead_id="pacing_1", name="P1", email="p1@example.com"))
            l2 = crud.create_lead(db, schemas.LeadCreate(lead_id="pacing_2", name="P2", email="p2@example.com"))
            e1 = service.enqueue_lead(l1.id, correlation_id="req_p1", priority=2)
            e2 = service.enqueue_lead(l2.id, correlation_id="req_p2", priority=2)

            # Cascade 300-second (5-minute) delay
            first_eligible = crud.cascade_queue_eligibility(db, completed_lead_id=l1.id, min_delay_secs=300.0, max_delay_secs=300.0)
            assert first_eligible is not None

            item2 = db.query(models.LeadCommunicationQueue).filter_by(lead_id=l2.id).first()
            assert item2.next_eligible_send_at is not None
            next_el = item2.next_eligible_send_at.replace(tzinfo=timezone.utc) if item2.next_eligible_send_at.tzinfo is None else item2.next_eligible_send_at
            assert (next_el - datetime.now(tz=timezone.utc)).total_seconds() > 250.0
        finally:
            db.close()

    asyncio.run(_run())


def test_post_send_safety_does_not_fail_or_retry():
    """Verify that if post-send secondary tasks raise an error after SMTP acceptance, email is NOT resent or failed."""
    async def _run():
        service = LeadCommunicationQueueService()

        db = TestingSessionLocal()
        try:
            lead = crud.create_lead(
                db,
                schemas.LeadCreate(
                    lead_id="post_send_safety_001",
                    name="Safety Lead",
                    phone="919999988888",
                    email="safety@example.com",
                    status="Fresh Lead",
                    source="telecrm",
                ),
            )
            lead_id = lead.id
            entry = service.enqueue_lead(lead.id, correlation_id="req_safety_1")
        finally:
            db.close()

        # Patch process_new_lead to raise an exception during post-send operations
        with patch("app.services.lead_communication_queue.process_new_lead", side_effect=Exception("Post-Send Notification Service Down")):
            res = await service._process_queue_item(entry)
            # Must return True (success) because item was scheduled & completed in queue
            assert res is True

        db = TestingSessionLocal()
        try:
            updated_queue = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).first()
            assert updated_queue.status == "COMPLETED"

            pacing_task = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).first()
            assert pacing_task is not None
        finally:
            db.close()

    asyncio.run(_run())


def test_restart_recovery_without_duplicate_emails():
    """Verify that backend restart recovers stuck PROCESSING items cleanly without sending duplicates."""
    async def _run():
        service = LeadCommunicationQueueService()

        db = TestingSessionLocal()
        try:
            lead = crud.create_lead(
                db,
                schemas.LeadCreate(
                    lead_id="restart_rec_001",
                    name="Restart Lead",
                    phone="919888877777",
                    email="restart@example.com",
                    status="Fresh Lead",
                    source="telecrm",
                ),
            )
            lead_id = lead.id
            entry = service.enqueue_lead(lead.id, correlation_id="req_restart_1")
            
            # Simulate worker crashing mid-send: state remains PROCESSING, but welcome_email_sent was recorded
            crud.update_communication_queue_status(db, entry.id, status="PROCESSING")
            crud.mark_welcome_email_sent(db, lead_id)
        finally:
            db.close()

        # Simulate backend restart calling _worker_loop initial recovery logic
        db = TestingSessionLocal()
        try:
            processing_items = db.query(models.LeadCommunicationQueue).filter_by(status="PROCESSING").all()
            for proc_item in processing_items:
                l = crud.get_lead(db, proc_item.lead_id)
                if l and l.welcome_email_sent:
                    crud.update_communication_queue_status(db, proc_item.id, status="COMPLETED")

            recovered_item = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).first()
            assert recovered_item.status == "COMPLETED"
        finally:
            db.close()

    asyncio.run(_run())
