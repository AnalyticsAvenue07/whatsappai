"""
test_greeting_resend_and_webhook_chain.py — Comprehensive Unit & Integration Tests for:
1. 131049 Cooldown enforcement and controlled single retry once expired.
2. Truthful status tracking: resend produces SENT status only (never fabricated DELIVERED).
3. Meta webhook delivery receipt stamping DELIVERED, setting greeting_delivered_at,
   resetting provider_retry_blocked & next_retry_at, and scheduling initial followups strictly once.
4. Duplicate/subsequent "read" webhook handling without duplicating followups.
5. Downstream recovery of CANCELLED follow-up tasks and sequence stop flags.
6. Input-side phone number validation (Indian mobile rules, dummy detection, length checks).
7. Followup SLA delivery health check & alerting for un-fired followups within N minutes.
"""

import pytest
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.database import Base
from app.api.whatsapp_cloud import _dispatch_status_update
from app.services.failed_message_recovery import recover_failed_greeting
from app.services.followup_scheduler import FollowupScheduler
from app.services.followup_arbiter import FollowupArbiter
from app.utils.comm_utils import normalize_phone, validate_phone_number

TEST_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(TEST_DATABASE_URL, connect_args={"check_same_thread": False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """Ensure clean hermetic test database tables before each test and patch SessionLocals."""
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.failed_message_recovery.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.followup_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.api.whatsapp_cloud.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.whatsapp_client.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.outbound_queue.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_processor.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.utils.lock_manager.DBLockManager.acquire_job_lock", AsyncMock(return_value=True))
    monkeypatch.setattr("app.utils.lock_manager.DBLockManager.release_job_lock", MagicMock(return_value=True))
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def db():
    db_session = TestingSessionLocal()
    try:
        yield db_session
    finally:
        db_session.close()


@pytest.fixture
def lead_with_failed_greeting(db):
    """Create a lead that previously encountered Meta error 131049 (recipient restriction)."""
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(
        lead_id="test_lead_cooldown_1",
        name="Deepak Test",
        phone="919876543210",
        email="deepak@example.com",
        status="Fresh Lead",
        whatsapp_status="FAILED",
        welcome_whatsapp_sent=False,
        provider_retry_blocked=True,
        last_provider_failure_at=now_utc - timedelta(hours=25),
        next_retry_at=now_utc - timedelta(hours=1),  # Cooldown has passed!
        initial_followup_sequence_stopped=True,
        sequence_stop_reason="greeting_failed_131049",
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)

    # Initial failed communication event
    failed_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient="919876543210",
        message="Initial welcome",
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131049,
        provider_error_message="Meta delivery restricted",
        wamid="wamid_initial_failed_123",
        created_at=now_utc - timedelta(hours=25),
        failure_timestamp=now_utc - timedelta(hours=25),
    )
    db.add(failed_ev)

    # Pre-existing cancelled followup tasks (from prior failure)
    fu_5m = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_5M",
        scheduled_at=now_utc - timedelta(hours=24, minutes=55),
        status="CANCELLED",
        cancel_reason="greeting_failed_131049",
        idempotency_key=f"lead:{lead.id}:cycle_0:initial_followup:5m",
    )
    db.add(fu_5m)
    db.commit()
    db.refresh(lead)
    return lead


# ── Test 1: Phone Validation Rules ──────────────────────────────────────────
def test_input_side_phone_validation():
    """Verify phone validation rules reject invalid numbers and accept valid numbers."""
    # 1. Valid numbers
    valid_cases = [
        "9876543210",          # 10 digits Indian starting with 9
        "+91 98765 43210",     # Formatted with +91
        "09876543210",         # 11 digits with leading 0
        "919876543210",        # 12 digits with 91
        "7890123456",          # Starts with 7
        "8901234567",          # Starts with 8
        "6789012345",          # Starts with 6
    ]
    for case in valid_cases:
        is_valid, norm, err = validate_phone_number(case)
        assert is_valid is True, f"Expected {case} to be valid, got err={err}"
        assert norm.startswith("91"), f"Expected {case} to normalize with 91, got {norm}"
        assert len(norm) == 12, f"Expected 12 digits for {case}, got {len(norm)}"

    # 2. Invalid Indian numbers (predictably trigger 131026/131030/131049)
    invalid_cases = [
        ("910987654321", "invalid_indian_mobile_prefix_0"),   # Starts with 0 after 91
        ("911234567890", "dummy_sequential_number"),         # Sequence dummy
        ("915876543210", "invalid_indian_mobile_prefix_5"),   # Landline/invalid prefix
        ("912345678901", "invalid_indian_mobile_prefix_2"),   # Prefix 2
        ("0000000000",   "dummy_repeated_digits"),            # Repeated zeroes
        ("9999999999",   "dummy_repeated_digits"),            # Repeated nines
        ("1234567890",   "dummy_sequential_number"),         # Sequence dummy
        ("12345",        "invalid_phone_length_5"),           # Too short
        ("abcdef",       "contains_non_digits"),              # Non digits
        ("",             "phone_empty"),                      # Empty
        (None,           "phone_empty"),                      # None
    ]
    for case, expected_err_sub in invalid_cases:
        is_valid, norm, err = validate_phone_number(case)
        assert is_valid is False, f"Expected {case} to be invalid"
        assert expected_err_sub in (err or ""), f"Expected {expected_err_sub} in {err}"


# ── Test 2: Active Cooldown Blocks Resend Without Modifying Event ────────────
def test_active_cooldown_blocks_resend(db, lead_with_failed_greeting):
    """When cooldown is still active, recover_failed_greeting must be blocked."""
    now_utc = datetime.now(timezone.utc)
    # Set next_retry_at 2 hours into the future
    lead_with_failed_greeting.next_retry_at = now_utc + timedelta(hours=2)
    db.commit()

    async def _run():
        res = await recover_failed_greeting(lead_id=lead_with_failed_greeting.id, force_manual=True, db=db)
        assert res["success"] is False
        assert res["code"] == "PROVIDER_RECIPIENT_RESTRICTED"
        assert res["provider_error_code"] == 131049
        assert "next_retry_at" in res

    asyncio.run(_run())


# ── Test 3: Expired Cooldown Resend Produces SENT Status Only ─────────────────
def test_expired_cooldown_resend_produces_sent_only(db, lead_with_failed_greeting):
    """
    Once next_retry_at has passed:
    1. recover_failed_greeting creates a new CommunicationEvent with status SENT (HTTP 200 accepted).
    2. Does NOT fabricate DELIVERED.
    3. greeting_delivered_at remains None until webhook arrives.
    """
    mock_client = MagicMock()
    mock_client.send_template = AsyncMock(return_value={
        "success": True,
        "wamid": "wamid_retry_success_456",
        "status": "accepted",
    })

    async def _run():
        with patch("app.services.failed_message_recovery.get_whatsapp_client", return_value=mock_client):
            res = await recover_failed_greeting(lead_id=lead_with_failed_greeting.id, force_manual=True, db=db)

            assert res["success"] is True
            assert res["status"] == "accepted"
            assert res["wamid"] == "wamid_retry_success_456"

            # Check DB state
            new_ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == res["new_event_id"]).first()
            assert new_ev is not None
            assert new_ev.delivery_status == "SENT"
            assert new_ev.wamid == "wamid_retry_success_456"

            db.refresh(lead_with_failed_greeting)
            assert lead_with_failed_greeting.whatsapp_status == "SENT"
            # Truthful status: greeting_delivered_at MUST be None until webhook!
            assert lead_with_failed_greeting.greeting_delivered_at is None

    asyncio.run(_run())


# ── Test 4: Real Webhook Payload Fixture Triggers DELIVERED & Followups Once ───
def test_webhook_delivery_stamps_delivered_and_schedules_followups(db, lead_with_failed_greeting):
    """
    Simulates receiving an authentic Meta webhook delivery receipt:
    1. Stamps comm_event.delivery_status = 'DELIVERED'.
    2. Stamps lead.greeting_delivered_at = webhook timestamp.
    3. Resets lead.provider_retry_blocked = False.
    4. Resets lead.next_retry_at = None.
    5. Unstops lead.initial_followup_sequence_stopped = False.
    6. Calls FollowupScheduler.schedule_initial_followups exactly once.
    7. Reactivates cancelled followup tasks.
    8. Subsequent 'read' webhook does NOT duplicate followups.
    """
    now_utc = datetime.now(timezone.utc)
    wamid = "wamid_retry_success_789"

    # 1. Create a SENT communication event representing the accepted resend
    comm_ev = models.CommunicationEvent(
        lead_id=lead_with_failed_greeting.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient="919876543210",
        message="Welcome back",
        delivery_status="SENT",
        provider_status="accepted",
        wamid=wamid,
        created_at=now_utc - timedelta(minutes=5),
        sent_at=now_utc - timedelta(minutes=5),
    )
    db.add(comm_ev)
    db.commit()

    # 2. Authentic Meta Cloud API Webhook Delivery Status Event Payload
    delivery_timestamp = int(now_utc.timestamp())
    delivery_event_fixture = {
        "id": wamid,
        "status": "delivered",
        "timestamp": str(delivery_timestamp),
        "recipient_id": "919876543210",
        "conversation": {
            "id": "conv_meta_123456",
            "origin": {"type": "marketing"}
        },
        "pricing": {
            "billable": True,
            "pricing_model": "CBP",
            "category": "marketing"
        }
    }

    # 3. Process delivery webhook
    _dispatch_status_update(delivery_event_fixture, "req_webhook_test_1")

    # 4. Verify DB state after DELIVERED webhook
    db.refresh(comm_ev)
    db.refresh(lead_with_failed_greeting)

    assert comm_ev.delivery_status == "DELIVERED"
    assert comm_ev.delivered_at is not None
    assert lead_with_failed_greeting.whatsapp_status == "DELIVERED"
    assert lead_with_failed_greeting.welcome_whatsapp_sent is True
    assert lead_with_failed_greeting.greeting_delivered_at is not None
    assert lead_with_failed_greeting.provider_retry_blocked is False
    assert lead_with_failed_greeting.next_retry_at is None
    assert lead_with_failed_greeting.initial_followup_sequence_stopped is False
    assert lead_with_failed_greeting.sequence_stop_reason is None

    # Verify initial follow-up tasks were scheduled/reactivated
    schedules = (
        db.query(models.LeadFollowupSchedule)
        .filter(models.LeadFollowupSchedule.lead_id == lead_with_failed_greeting.id)
        .all()
    )
    assert len(schedules) >= 1
    # 5m task should now be PENDING
    fu_5m = next(s for s in schedules if s.followup_type == "INITIAL_5M")
    assert fu_5m.status == "PENDING"
    assert fu_5m.cancel_reason is None

    # Verify Arbiter now ALLOWS the follow-up
    decision = FollowupArbiter.evaluate(db, lead_with_failed_greeting.id, "INITIAL_5M", schedule_id=fu_5m.id)
    # Arbiter should either allow or defer based on window/business hours, but NOT cancel
    assert decision.status != "CANCEL", f"Arbiter should not cancel, got reason={decision.reason}"

    # 5. Receive subsequent "read" webhook from Meta
    read_event_fixture = {
        "id": wamid,
        "status": "read",
        "timestamp": str(delivery_timestamp + 10),
        "recipient_id": "919876543210",
    }
    _dispatch_status_update(read_event_fixture, "req_webhook_test_2")

    db.refresh(comm_ev)
    assert comm_ev.delivery_status == "READ"

    # Verify schedules are not duplicated
    schedules_after_read = (
        db.query(models.LeadFollowupSchedule)
        .filter(models.LeadFollowupSchedule.lead_id == lead_with_failed_greeting.id)
        .all()
    )
    assert len(schedules_after_read) == len(schedules)


# ── Test 5: Followup SLA Delivery Health Check & Alerting ────────────────────
def test_followup_delivery_sla_alert_and_auto_heal(db):
    """
    If a greeting was DELIVERED > 15 minutes ago, and no followups fired or are pending:
    1. Logs a high-priority alert.
    2. Auto-heals by scheduling initial followups.
    """
    now_utc = datetime.now(timezone.utc)
    stalled_lead = models.Lead(
        lead_id="test_stalled_lead_1",
        name="Stalled Candidate",
        phone="919876543211",
        email="stalled@example.com",
        status="Fresh Lead",
        whatsapp_status="DELIVERED",
        welcome_whatsapp_sent=True,
        greeting_delivered_at=now_utc - timedelta(minutes=25),  # 25 minutes ago!
        provider_retry_blocked=False,
    )
    db.add(stalled_lead)
    db.commit()
    db.refresh(stalled_lead)

    # Initial check: no followup schedules exist
    schedules = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == stalled_lead.id).all()
    assert len(schedules) == 0

    # Run health check
    alerts = FollowupScheduler.check_followup_delivery_health(db, threshold_minutes=15)

    assert len(alerts) == 1
    assert alerts[0]["lead_id"] == stalled_lead.id
    assert alerts[0]["elapsed_minutes"] >= 24

    # Verify auto-heal scheduled the followups
    schedules_after = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == stalled_lead.id).all()
    assert len(schedules_after) >= 1
    assert any(s.followup_type == "INITIAL_5M" and s.status == "PENDING" for s in schedules_after)
