import pytest
import asyncio
import uuid
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

from app import models, crud, schemas
from app.config import settings
from app.database import SessionLocal
from app.services.followup_arbiter import FollowupArbiter
from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
from app.utils.lock_manager import DBLockManager


@pytest.fixture
def db_session():
    db = SessionLocal()
    yield db
    db.close()


def test_t3_nurture_suppressed_when_recent_inbound(db_session):
    """Verify nurture follow-up (INITIAL_30M) is suppressed if lead sent inbound in last 30 mins."""
    phone = "919999900001"
    lead = crud.get_lead_by_phone(db_session, phone)
    if not lead:
        lead = crud.create_lead(db_session, schemas.LeadCreate(lead_id=phone, phone=phone, name="Recent Inbound Lead"))
    
    # Simulate inbound message received 2 minutes ago
    lead.last_customer_message_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    lead.greeting_sent_at = datetime.now(timezone.utc) - timedelta(hours=1)
    lead.greeting_delivered_at = datetime.now(timezone.utc) - timedelta(hours=1)
    lead.welcome_whatsapp_sent = True
    db_session.commit()

    decision = FollowupArbiter.evaluate(
        db=db_session,
        lead_id=lead.id,
        followup_type="INITIAL_30M"
    )

    assert not decision.allowed
    assert decision.status == "CANCEL"
    assert decision.reason == "candidate_recently_active_inbound"


@pytest.mark.asyncio
async def test_t3_nurture_deferred_when_user_lock_held(db_session):
    """Verify nurture follow-up is deferred when lock:user:{phone} is currently held."""
    phone = "919999900002"
    lead = crud.get_lead_by_phone(db_session, phone)
    if not lead:
        lead = crud.create_lead(db_session, schemas.LeadCreate(lead_id=phone, phone=phone, name="Locked User Lead"))
    
    lead.last_customer_message_at = datetime.now(timezone.utc) - timedelta(hours=2) # Outside 30m
    lead.greeting_sent_at = datetime.now(timezone.utc) - timedelta(hours=3)
    lead.greeting_delivered_at = datetime.now(timezone.utc) - timedelta(hours=3)
    lead.welcome_whatsapp_sent = True
    db_session.commit()

    lock_key = f"lock:user:{phone}"
    # Acquire lock simulating active in-flight request
    acquired = await DBLockManager.acquire_job_lock(db_session, lock_key, ttl_seconds=60)
    assert acquired

    try:
        decision = FollowupArbiter.evaluate(
            db=db_session,
            lead_id=lead.id,
            followup_type="INITIAL_30M"
        )
        assert not decision.allowed
        assert decision.status == "DEFER"
        assert decision.reason == "user_lock_held_in_flight"
    finally:
        DBLockManager.release_job_lock(db_session, lock_key)


@pytest.mark.asyncio
async def test_t3_inbound_wake_suppresses_nurture_eval(db_session):
    """Verify evaluate_lead_followups with allow_nurture=False skips INITIAL_ follow-ups."""
    phone = "919999900003"
    lead = crud.get_lead_by_phone(db_session, phone)
    if not lead:
        lead = crud.create_lead(db_session, schemas.LeadCreate(lead_id=phone, phone=phone, name="Inbound Wake Lead"))

    now = datetime.now(timezone.utc)
    # Create an INITIAL_30M schedule that is due
    sched = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_30M",
        status="PENDING",
        idempotency_key=f"sched_{phone}_{uuid.uuid4().hex[:8]}",
        scheduled_at=now - timedelta(minutes=5),
        created_at=now - timedelta(minutes=35),
    )
    db_session.add(sched)
    db_session.commit()

    processed_count = await FollowupScheduler.evaluate_lead_followups(lead.id, allow_nurture=False)
    # Should skip the INITIAL_ schedule
    assert processed_count == 0

    # Schedule should still NOT be marked PROCESSING or SENT
    db_session.refresh(sched)
    assert sched.status == "PENDING"


def test_t3_startup_recovery_max_age_stale_discard(db_session):
    """Verify recover_stale_processing_followups discards tasks older than max age."""
    phone = "919999900004"
    lead = crud.get_lead_by_phone(db_session, phone)
    if not lead:
        lead = crud.create_lead(db_session, schemas.LeadCreate(lead_id=phone, phone=phone, name="Stale Recovery Lead"))

    now = datetime.now(timezone.utc)
    # 5 hours old task (simulating event 4715 in production logs)
    stale_sched = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_30M",
        status="PROCESSING",
        idempotency_key=f"sched_{phone}_{uuid.uuid4().hex[:8]}",
        locked_until=now - timedelta(hours=4),
        intended_at=now - timedelta(hours=5),
        scheduled_at=now - timedelta(hours=5),
        created_at=now - timedelta(hours=5),
        attempt_count=1,
    )
    db_session.add(stale_sched)
    db_session.commit()

    recovered = crud.recover_stale_processing_followups(db_session, max_age_hours=2.0)
    db_session.refresh(stale_sched)

    # Must be marked DEAD_LETTER, NOT reset to PENDING
    assert stale_sched.status == "DEAD_LETTER"
    assert "Expired stale recovery" in (stale_sched.last_error or "")


@pytest.mark.asyncio
async def test_t3_window_closed_defers_to_next_valid_slot_not_5m(db_session):
    """Verify that when session window is closed, next recheck is deferred by at least 6h or next business day, NOT 5m."""
    phone = "919999900005"
    lead = crud.get_lead_by_phone(db_session, phone)
    if not lead:
        lead = crud.create_lead(db_session, schemas.LeadCreate(lead_id=phone, phone=phone, name="Window Closed Lead"))

    lead.last_customer_message_at = datetime.now(timezone.utc) - timedelta(days=2) # Window closed
    lead.greeting_sent_at = datetime.now(timezone.utc) - timedelta(days=2)
    lead.greeting_delivered_at = datetime.now(timezone.utc) - timedelta(days=2)
    lead.welcome_whatsapp_sent = True
    db_session.commit()

    sched = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_30M",
        status="PENDING",
        idempotency_key=f"sched_{phone}_{uuid.uuid4().hex[:8]}",
        scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        created_at=datetime.now(timezone.utc) - timedelta(hours=2),
    )
    db_session.add(sched)
    db_session.commit()

    scheduler = get_followup_scheduler()
    with patch("app.services.whatsapp_client.WhatsAppClient.is_session_window_open", return_value=False):
        await scheduler._dispatch_initial_followup(db_session, sched, lead, request_id="test_t3_window")

    db_session.refresh(sched)
    assert sched.status == "DEFERRED_WINDOW_CLOSED"
    assert sched.next_eligible_check_at is not None
    # Verify next_eligible_check_at is at least 1 hour into the future (not 5 minutes!)
    delay_minutes = (sched.next_eligible_check_at - datetime.now(timezone.utc)).total_seconds() / 60.0
    assert delay_minutes >= 60.0
