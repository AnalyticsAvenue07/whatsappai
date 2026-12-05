"""
test_production_followup_reactivation_final.py
==============================================
Production verification test suite covering:
1. test_successful_resend_reactivates_stopped_followups
2. test_provider_failure_stop_can_reactivate
3. test_terminal_stop_cannot_reactivate
4. test_optout_stop_cannot_reactivate
5. test_lead_635_regression
6. test_lead_629_regression
7. test_no_duplicate_followups_on_resend
8. test_old_failed_event_remains_failed
9. test_new_event_delivered
10. test_exact_four_followups_created
11. test_no_initial_15m
12. test_followups_remain_text
13. test_session_closed_defers
14. test_session_open_dispatches
15. test_delivered_webhook_updates_ui
16. test_websocket_refreshes_followups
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
from app.api.whatsapp_cloud import _dispatch_status_update, _dispatch_inbound_message
from app.services.failed_message_recovery import recover_failed_greeting
from app.services.followup_scheduler import FollowupScheduler, classify_stop_reason
from app.services.followup_arbiter import FollowupArbiter
from app.services.initial_followup_generator import InitialFollowupMessageGenerator

TEST_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(TEST_DATABASE_URL, connect_args={"check_same_thread": False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """Hermetic SQLite DB setup per test."""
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
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def sample_lead_failed(db):
    """Create a lead that experienced prior greeting failure."""
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(
        lead_id="test_lead_failed_prod",
        name="Aarav Sharma",
        phone="919876501234",
        email="aarav@example.com",
        status="Fresh Lead",
        whatsapp_status="FAILED",
        welcome_whatsapp_sent=False,
        provider_retry_blocked=True,
        last_provider_failure_at=now_utc - timedelta(hours=25),
        next_retry_at=now_utc - timedelta(hours=1),  # Cooldown expired
        initial_followup_sequence_stopped=True,
        sequence_stop_reason="PROVIDER_131049",
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)

    # Prior failed communication event (immutable)
    orig_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        message="Welcome Aarav!",
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131049,
        provider_error_message="Meta delivery restricted",
        wamid="wamid.ORIGINAL_FAILED_101",
        created_at=now_utc - timedelta(hours=25),
        failure_timestamp=now_utc - timedelta(hours=25),
    )
    db.add(orig_ev)

    # Cancelled followup schedules from prior failure
    for ftype, offset in [("INITIAL_5M", 5), ("INITIAL_30M", 30), ("INITIAL_1H", 60), ("INITIAL_6H", 360)]:
        sch = models.LeadFollowupSchedule(
            lead_id=lead.id,
            followup_type=ftype,
            scheduled_at=now_utc - timedelta(hours=24, minutes=-offset),
            status="CANCELLED",
            cancel_reason="PROVIDER_131049",
            idempotency_key=f"lead:{lead.id}:cycle_0:initial_followup:{ftype.split('_')[1].lower()}",
        )
        db.add(sch)

    db.commit()
    db.refresh(lead)
    return lead


# ==============================================================================
# TEST CASES 1 - 16
# ==============================================================================

def test_successful_resend_reactivates_stopped_followups(db, sample_lead_failed):
    """
    1. Successful greeting resend delivery receipt reactivates previously provider-stopped
    follow-up sequence and reconciles schedules to PENDING.
    """
    now_utc = datetime.now(timezone.utc)
    new_wamid = "wamid.RESEND_ACCEPTED_202"

    # Replacement event in SENT state
    new_ev = models.CommunicationEvent(
        lead_id=sample_lead_failed.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=sample_lead_failed.phone,
        message="Welcome Aarav! Resend.",
        delivery_status="SENT",
        provider_status="accepted",
        wamid=new_wamid,
        created_at=now_utc - timedelta(minutes=2),
        sent_at=now_utc - timedelta(minutes=2),
    )
    db.add(new_ev)
    db.commit()

    # Incoming Meta delivery webhook
    webhook_payload = {
        "id": new_wamid,
        "status": "delivered",
        "timestamp": str(int(now_utc.timestamp())),
        "recipient_id": sample_lead_failed.phone,
    }

    _dispatch_status_update(webhook_payload, request_id="req_test_01")

    db.refresh(sample_lead_failed)
    db.refresh(new_ev)

    assert new_ev.delivery_status == "DELIVERED"
    assert sample_lead_failed.whatsapp_status == "DELIVERED"
    assert sample_lead_failed.greeting_delivered_at is not None
    assert sample_lead_failed.initial_followup_sequence_stopped is False
    assert sample_lead_failed.sequence_stop_reason is None

    # Follow-ups must be reconciled to PENDING
    schedules = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == sample_lead_failed.id
    ).all()
    assert len(schedules) == 4
    for s in schedules:
        assert s.status == "PENDING"
        assert s.cancel_reason is None


def test_provider_failure_stop_can_reactivate(db):
    """
    2. Any provider-error stopped sequence can be reactivated once greeting delivery succeeds.
    """
    reasons = ["PROVIDER_131049", "PROVIDER_131026", "greeting_failed_131049", "provider_failure", "greeting_delivery_failed"]
    for r in reasons:
        lead = models.Lead(name="Test Prov", phone="919876543210", initial_followup_sequence_stopped=True, sequence_stop_reason=r)
        norm_reason, is_terminal = classify_stop_reason(r, lead)
        assert is_terminal is False, f"Reason {r} should be recoverable but got is_terminal=True"


def test_terminal_stop_cannot_reactivate(db):
    """
    3. Terminal stops (Won, Enrolled, Handoff, Consultation, Manual Stop) MUST NOT be reactivated.
    """
    terminal_cases = [
        ("HANDOFF", {"handoff_active": True}),
        ("CONSULTATION", {"consultation_requested": True}),
        ("TERMINAL_STAGE", {"status": "Won"}),
        ("MANUAL_STOP", {"sequence_stop_reason": "manual_stop"}),
        ("CANDIDATE_REPLIED", {"sequence_stop_reason": "candidate_replied"}),
    ]
    for expected_reason, attrs in terminal_cases:
        lead = models.Lead(name="Terminal Lead", phone="919876543210", initial_followup_sequence_stopped=True, **attrs)
        db.add(lead)
        db.commit()

        norm_reason, is_terminal = classify_stop_reason(lead.sequence_stop_reason, lead)
        assert is_terminal is True, f"Failed for {expected_reason}: is_terminal must be True"

        # Attempt reactivation
        res = FollowupScheduler.reactivate_initial_followups(db, lead.id, "req_term_test")
        assert res is False, f"Reactivation must be blocked for {expected_reason}"
        db.refresh(lead)
        assert lead.initial_followup_sequence_stopped is True


def test_optout_stop_cannot_reactivate(db):
    """
    4. Explicit opt-out (STOP, UNSUBSCRIBE, opted_out) MUST NOT be reactivated.
    """
    lead = models.Lead(
        name="Optout Lead",
        phone="919876543210",
        opted_out=True,
        initial_followup_sequence_stopped=True,
        sequence_stop_reason="candidate_opted_out",
    )
    db.add(lead)
    db.commit()

    norm_reason, is_terminal = classify_stop_reason(lead.sequence_stop_reason, lead)
    assert is_terminal is True
    assert norm_reason == "OPTOUT"

    res = FollowupScheduler.reactivate_initial_followups(db, lead.id, "req_optout_test")
    assert res is False
    db.refresh(lead)
    assert lead.initial_followup_sequence_stopped is True


def test_lead_635_regression(db):
    """
    5. Lead 635 exact regression:
    Event 4504 delivered -> sequence reactivated -> INITIAL_5M, 30M, 1H, 6H created.
    Must NOT produce FOLLOWUP_SCHEDULE_SKIPPED reason=sequence_already_stopped.
    """
    now_utc = datetime.now(timezone.utc)
    lead_635 = models.Lead(
        id=635,
        lead_id="lead_635_prod",
        name="Lead 635 Candidate",
        phone="919876543635",
        status="Fresh Lead",
        whatsapp_status="FAILED",
        initial_followup_sequence_stopped=True,
        sequence_stop_reason="PROVIDER_131049",
        greeting_delivered_at=None,
    )
    db.add(lead_635)
    db.commit()

    ev_4504 = models.CommunicationEvent(
        id=4504,
        lead_id=lead_635.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead_635.phone,
        message="Welcome Lead 635",
        delivery_status="SENT",
        provider_status="accepted",
        wamid="wamid.LEAD_635_EVENT_4504",
        created_at=now_utc - timedelta(minutes=1),
        sent_at=now_utc - timedelta(minutes=1),
    )
    db.add(ev_4504)
    db.commit()

    webhook_payload = {
        "id": "wamid.LEAD_635_EVENT_4504",
        "status": "delivered",
        "timestamp": str(int(now_utc.timestamp())),
        "recipient_id": lead_635.phone,
    }

    _dispatch_status_update(webhook_payload, request_id="req_lead_635_test")

    db.refresh(lead_635)
    assert lead_635.initial_followup_sequence_stopped is False
    assert lead_635.greeting_delivered_at is not None

    schedules = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == lead_635.id
    ).all()
    assert len(schedules) == 4
    types = {s.followup_type for s in schedules}
    assert types == {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}


def test_lead_629_regression(db):
    """
    6. Lead 629 exact regression:
    GREETING_RESEND_DELIVERED -> INITIAL_FOLLOWUP_SEQUENCE_REACTIVATED -> 4 stages scheduled.
    """
    now_utc = datetime.now(timezone.utc)
    lead_629 = models.Lead(
        id=629,
        lead_id="lead_629_prod",
        name="Lead 629 Candidate",
        phone="919876543629",
        status="Fresh Lead",
        whatsapp_status="FAILED",
        initial_followup_sequence_stopped=True,
        sequence_stop_reason="PROVIDER_131049",
    )
    db.add(lead_629)
    db.commit()

    ev_629 = models.CommunicationEvent(
        lead_id=lead_629.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead_629.phone,
        message="Welcome Lead 629",
        delivery_status="SENT",
        provider_status="accepted",
        wamid="wamid.LEAD_629_EVENT",
        created_at=now_utc - timedelta(minutes=1),
        sent_at=now_utc - timedelta(minutes=1),
    )
    db.add(ev_629)
    db.commit()

    webhook_payload = {
        "id": "wamid.LEAD_629_EVENT",
        "status": "delivered",
        "timestamp": str(int(now_utc.timestamp())),
        "recipient_id": lead_629.phone,
    }

    _dispatch_status_update(webhook_payload, request_id="req_lead_629_test")

    db.refresh(lead_629)
    assert lead_629.initial_followup_sequence_stopped is False
    schedules = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == lead_629.id
    ).all()
    assert len(schedules) == 4


def test_no_duplicate_followups_on_resend(db, sample_lead_failed):
    """
    7. Duplicate delivery receipts (e.g. delivered then read) do NOT duplicate schedules.
    """
    now_utc = datetime.now(timezone.utc)
    wamid = "wamid.NO_DUP_TEST_303"

    ev = models.CommunicationEvent(
        lead_id=sample_lead_failed.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=sample_lead_failed.phone,
        message="Welcome",
        delivery_status="SENT",
        provider_status="accepted",
        wamid=wamid,
        created_at=now_utc,
        sent_at=now_utc,
    )
    db.add(ev)
    db.commit()

    # 1. Delivery webhook
    deliv_payload = {"id": wamid, "status": "delivered", "timestamp": str(int(now_utc.timestamp())), "recipient_id": sample_lead_failed.phone}
    _dispatch_status_update(deliv_payload, request_id="req_dup_1")

    # Count schedules after delivered
    count_1 = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == sample_lead_failed.id).count()
    assert count_1 == 4

    # 2. Subsequent read webhook
    read_payload = {"id": wamid, "status": "read", "timestamp": str(int(now_utc.timestamp()) + 5), "recipient_id": sample_lead_failed.phone}
    _dispatch_status_update(read_payload, request_id="req_dup_2")

    count_2 = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == sample_lead_failed.id).count()
    assert count_2 == 4, f"Schedules duplicated! count_1={count_1}, count_2={count_2}"


def test_old_failed_event_remains_failed(db, sample_lead_failed):
    """
    8. Historical failed greeting event remains immutable with status FAILED.
    """
    orig_ev = db.query(models.CommunicationEvent).filter(
        models.CommunicationEvent.lead_id == sample_lead_failed.id,
        models.CommunicationEvent.delivery_status == "FAILED"
    ).first()
    assert orig_ev is not None

    # Simulate resend & delivery of new event
    now_utc = datetime.now(timezone.utc)
    new_ev = models.CommunicationEvent(
        lead_id=sample_lead_failed.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=sample_lead_failed.phone,
        message="New Welcome",
        delivery_status="SENT",
        provider_status="accepted",
        wamid="wamid.IMMUTABLE_TEST_404",
        created_at=now_utc,
        sent_at=now_utc,
    )
    db.add(new_ev)
    db.commit()

    deliv_payload = {"id": "wamid.IMMUTABLE_TEST_404", "status": "delivered", "timestamp": str(int(now_utc.timestamp())), "recipient_id": sample_lead_failed.phone}
    _dispatch_status_update(deliv_payload, request_id="req_immutable_test")

    db.refresh(orig_ev)
    assert orig_ev.delivery_status == "FAILED"
    assert orig_ev.provider_error_code == 131049


def test_new_event_delivered(db, sample_lead_failed):
    """
    9. Replacement CommunicationEvent reaches DELIVERED with delivered_at stamped.
    """
    now_utc = datetime.now(timezone.utc)
    new_ev = models.CommunicationEvent(
        lead_id=sample_lead_failed.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=sample_lead_failed.phone,
        delivery_status="SENT",
        provider_status="accepted",
        wamid="wamid.DELIV_EVENT_505",
        created_at=now_utc,
        sent_at=now_utc,
    )
    db.add(new_ev)
    db.commit()

    deliv_payload = {"id": "wamid.DELIV_EVENT_505", "status": "delivered", "timestamp": str(int(now_utc.timestamp())), "recipient_id": sample_lead_failed.phone}
    _dispatch_status_update(deliv_payload, request_id="req_deliv_event_test")

    db.refresh(new_ev)
    assert new_ev.delivery_status == "DELIVERED"
    assert new_ev.delivered_at is not None


def test_exact_four_followups_created(db):
    """
    10. Fresh lead greeting delivered creates exactly 4 follow-up stages.
    """
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(
        name="Fresh Candidate",
        phone="919876543999",
        status="Fresh Lead",
        welcome_whatsapp_sent=True,
        greeting_delivered_at=now_utc,
    )
    db.add(lead)
    db.commit()

    count = FollowupScheduler.schedule_initial_followups(db, lead.id, lead.greeting_delivered_at, "req_exact_4")
    assert count == 4

    schedules = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).all()
    assert len(schedules) == 4
    types = {s.followup_type for s in schedules}
    assert types == {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}


def test_no_initial_15m(db):
    """
    11. Initial follow-up sequence does NOT contain any INITIAL_15M.
    """
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(name="Candidate", phone="919876543888", status="Fresh Lead", greeting_delivered_at=now_utc)
    db.add(lead)
    db.commit()

    FollowupScheduler.schedule_initial_followups(db, lead.id, lead.greeting_delivered_at, "req_no_15m")
    schedules = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).all()
    types = [s.followup_type for s in schedules]
    assert "INITIAL_15M" not in types


def test_followups_remain_text(db):
    """
    12. Initial follow-ups generate transport=text and template_name=None.
    """
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(name="Aarav Patel", phone="919876543777", status="Fresh Lead")
    db.add(lead)
    db.commit()

    sch = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_5M",
        scheduled_at=now_utc,
        idempotency_key=f"lead:{lead.id}:INITIAL_5M",
    )
    db.add(sch)
    db.commit()

    res = asyncio.run(InitialFollowupMessageGenerator.generate_message(lead, sch.followup_type, request_id="test_req"))
    assert res["transport_mode"] == "text"
    assert res["template_name"] is None
    assert len(res["message"]) > 0


def test_session_closed_defers(db):
    """
    13. When 24h WhatsApp session window is closed, dispatch defers with DEFERRED_WINDOW_CLOSED.
    """
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(
        name="Lead Closed Win",
        phone="919876543666",
        greeting_delivered_at=now_utc - timedelta(hours=3),
        last_customer_message_at=None,  # Window closed
    )
    db.add(lead)
    db.commit()

    sch_5m = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_5M",
        scheduled_at=now_utc - timedelta(minutes=10),
        idempotency_key=f"lead:{lead.id}:INITIAL_5M:closed_test",
        cycle=1,
    )
    db.add(sch_5m)
    db.commit()

    scheduler = FollowupScheduler()
    with patch("app.services.followup_scheduler.is_business_hours", return_value=True), \
         patch("app.services.whatsapp_client.WhatsAppClient.is_session_window_open", return_value=False):
        asyncio.run(scheduler._dispatch_initial_followup(db, sch_5m, lead, "req_closed_test"))

    db.refresh(sch_5m)
    assert sch_5m.status == "DEFERRED_WINDOW_CLOSED"
    assert sch_5m.defer_reason == "whatsapp_session_window_closed"


def test_session_open_dispatches(db):
    """
    14. Candidate inbound message opens session window and wakes scheduler.
    """
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(name="Lead Inbound", phone="919876543555")
    db.add(lead)
    db.commit()

    sch = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_5M",
        scheduled_at=now_utc,
        status="DEFERRED_WINDOW_CLOSED",
        idempotency_key=f"lead:{lead.id}:INITIAL_5M:inbound_test",
    )
    db.add(sch)
    db.commit()

    msg = {
        "from": lead.phone,
        "id": "wamid.inbound_lead_test",
        "type": "text",
        "text": {"body": "Hi, I am interested"},
        "timestamp": str(int(now_utc.timestamp())),
    }
    val = {"contacts": [{"profile": {"name": lead.name}, "wa_id": lead.phone}], "messages": [msg]}

    mock_scheduler = MagicMock()
    with patch.dict("sys.modules", {"app.services.message_handler": MagicMock()}), \
         patch("app.services.followup_scheduler.get_followup_scheduler", return_value=mock_scheduler), \
         patch("app.services.followup_scheduler.FollowupScheduler.evaluate_lead_followups", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.broadcast", new_callable=AsyncMock), \
         patch("app.api.webhooks.get_user_queue_manager", return_value=MagicMock()):
        _dispatch_inbound_message(val, msg, "req_inbound_test", now_utc.isoformat())

    mock_scheduler.wake.assert_called_once()
    db.refresh(lead)
    assert lead.last_customer_message_at is not None


def test_delivered_webhook_updates_ui(db):
    """
    15. Greeting delivery webhook broadcasts COMMUNICATION_STATUS_CHANGED to WebSocket clients.
    """
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(name="WS Lead", phone="919876543444")
    db.add(lead)
    db.commit()

    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="SENT",
        provider_status="accepted",
        wamid="wamid.WS_TEST_606",
        created_at=now_utc,
        sent_at=now_utc,
    )
    db.add(ev)
    db.commit()

    broadcast_mock = AsyncMock()
    with patch("app.websocket_manager.manager.broadcast", broadcast_mock):
        deliv_payload = {"id": "wamid.WS_TEST_606", "status": "delivered", "timestamp": str(int(now_utc.timestamp())), "recipient_id": lead.phone}
        _dispatch_status_update(deliv_payload, request_id="req_ws_test")

    broadcast_mock.assert_called_once()
    call_arg = broadcast_mock.call_args[0][0]
    assert call_arg["update_type"] == "COMMUNICATION_STATUS_CHANGED"
    assert call_arg["lead_id"] == lead.id
    assert call_arg["data"]["delivery_status"] == "DELIVERED"


def test_websocket_refreshes_followups(db):
    """
    16. After delivery reconciliation, timeline API returns active follow-up cards for the lead.
    """
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(name="Timeline Lead", phone="919876543333", greeting_delivered_at=now_utc)
    db.add(lead)
    db.commit()

    # Schedule the 4 followups
    FollowupScheduler.schedule_initial_followups(db, lead.id, lead.greeting_delivered_at, "req_timeline_test")

    timeline_items = crud.get_lead_timeline(db, lead.id)
    fu_item_types = [item.item_type for item in timeline_items if item.item_type.startswith("INITIAL_")]

    assert len(fu_item_types) == 4
    assert "INITIAL_5M" in fu_item_types
    assert "INITIAL_30M" in fu_item_types
    assert "INITIAL_1H" in fu_item_types
    assert "INITIAL_6H" in fu_item_types
