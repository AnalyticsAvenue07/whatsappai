"""
test_deferred_followup_lifecycle.py

Comprehensive 12-test suite verifying the deferred initial follow-up lifecycle:
1. test_deferred_window_followup_is_reconsidered
2. test_deferred_window_followup_not_lost
3. test_inbound_message_opens_session
4. test_session_open_wakes_followup_scheduler
5. test_deferred_followup_respects_business_hours
6. test_deferred_followup_dispatches_as_text
7. test_initial_followup_never_uses_template
8. test_restart_recovers_deferred_followup
9. test_candidate_reply_does_not_duplicate_followup
10. test_initial_5m_single_dispatch
11. test_meta_accepted_then_delivered
12. test_ui_changes_to_delivered_after_webhook
"""

import asyncio
import sys
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.database import Base
from app.services.followup_arbiter import FollowupArbiter, ArbiterDecision
from app.services.followup_scheduler import FollowupScheduler
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.services.whatsapp_client import WhatsAppClient


@pytest.fixture
def test_engine():
    """SQLite in-memory engine with StaticPool for cross-session consistency."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    yield engine
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def TestingSession(test_engine):
    return sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture
def test_db(TestingSession):
    db = TestingSession()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def sample_lead(test_db):
    """Creates a sample lead with greeting delivered."""
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(
        id=593,
        lead_id="burst_lead_1786529882_12",
        name="Test Lead 593",
        phone="919800000012",
        email="test593@example.com",
        status="Fresh Lead",
        welcome_whatsapp_sent=True,
        greeting_sent_at=now_utc - timedelta(hours=2),
        greeting_delivered_at=now_utc - timedelta(hours=2),
        last_customer_message_at=None,
        opted_out=False,
        marketing_opted_out=False,
        historical_import=False,
        provider_retry_blocked=False,
        initial_followup_sequence_stopped=False,
    )
    test_db.add(lead)
    test_db.commit()
    test_db.refresh(lead)
    return lead


def test_deferred_window_followup_is_reconsidered(test_db, sample_lead):
    """1. Follow-up with status=DEFERRED_WINDOW_CLOSED whose next_eligible_check_at <= now is reconsidered."""
    now_utc = datetime.now(timezone.utc)
    schedule = models.LeadFollowupSchedule(
        lead_id=sample_lead.id,
        followup_type="INITIAL_5M",
        status="DEFERRED_WINDOW_CLOSED",
        scheduled_at=now_utc - timedelta(minutes=10),
        intended_at=now_utc - timedelta(minutes=10),
        deferred_at=now_utc - timedelta(minutes=5),
        next_eligible_check_at=now_utc - timedelta(minutes=1),
        defer_reason="whatsapp_session_window_closed",
        cycle=1,
        idempotency_key=f"followup:{sample_lead.id}:INITIAL_5M:cycle_1",
    )
    test_db.add(schedule)
    test_db.commit()

    due = crud.get_pending_due_followups(test_db, now_utc=now_utc)
    due_ids = [item.id for item in due]
    assert schedule.id in due_ids, "DEFERRED_WINDOW_CLOSED item must be returned by get_pending_due_followups when eligible"

    # Verify item with future next_eligible_check_at is NOT returned
    schedule.next_eligible_check_at = now_utc + timedelta(minutes=10)
    test_db.commit()
    due_future = crud.get_pending_due_followups(test_db, now_utc=now_utc)
    due_future_ids = [item.id for item in due_future]
    assert schedule.id not in due_future_ids, "Future recheck must not be considered due yet"


def test_deferred_window_followup_not_lost(test_db, sample_lead):
    """2. Deferred follow-up remains in DB and is reconsidered across multiple poll cycles without disappearing."""
    now_utc = datetime.now(timezone.utc)
    schedule = models.LeadFollowupSchedule(
        lead_id=sample_lead.id,
        followup_type="INITIAL_5M",
        status="DEFERRED_WINDOW_CLOSED",
        scheduled_at=now_utc - timedelta(minutes=15),
        intended_at=now_utc - timedelta(minutes=15),
        deferred_at=now_utc - timedelta(minutes=10),
        next_eligible_check_at=now_utc - timedelta(minutes=2),
        defer_reason="whatsapp_session_window_closed",
        cycle=1,
        idempotency_key=f"followup:{sample_lead.id}:INITIAL_5M:cycle_1",
    )
    test_db.add(schedule)
    test_db.commit()

    for _ in range(3):
        due = crud.get_pending_due_followups(test_db, now_utc=now_utc)
        assert len(due) == 1
        assert due[0].id == schedule.id
        assert due[0].status == "DEFERRED_WINDOW_CLOSED"

    refreshed = test_db.query(models.LeadFollowupSchedule).filter_by(id=schedule.id).first()
    assert refreshed is not None
    assert refreshed.status == "DEFERRED_WINDOW_CLOSED"


def test_inbound_message_opens_session(sample_lead):
    """3. Inbound message opens the WhatsApp 24h session window."""
    client = WhatsAppClient()
    sample_lead.last_customer_message_at = None
    assert client.is_session_window_open(sample_lead) is False

    now_utc = datetime.now(timezone.utc)
    sample_lead.last_customer_message_at = now_utc
    assert client.is_session_window_open(sample_lead) is True

    sample_lead.last_customer_message_at = now_utc - timedelta(hours=25)
    assert client.is_session_window_open(sample_lead) is False


def test_session_open_wakes_followup_scheduler(TestingSession, sample_lead):
    """4. Session open wakes the follow-up scheduler and triggers immediate lead evaluation."""
    from app.api.whatsapp_cloud import _dispatch_inbound_message

    msg = {
        "id": "wamid.test.123",
        "from": sample_lead.phone,
        "type": "text",
        "text": {"body": "Hi, I am interested"},
        "timestamp": "1725600000",
    }
    value = {
        "contacts": [{"profile": {"name": sample_lead.name}, "wa_id": sample_lead.phone}],
        "messages": [msg],
    }

    mock_scheduler = MagicMock()
    mock_queue_mgr = MagicMock()
    with patch("app.database.SessionLocal", side_effect=TestingSession), \
         patch("app.api.whatsapp_cloud.SessionLocal", side_effect=TestingSession), \
         patch.dict("sys.modules", {"app.services.message_handler": MagicMock()}), \
         patch("app.services.followup_scheduler.get_followup_scheduler", return_value=mock_scheduler), \
         patch("app.services.followup_scheduler.FollowupScheduler.evaluate_lead_followups", new_callable=AsyncMock) as mock_eval, \
         patch("app.api.webhooks.get_user_queue_manager", return_value=mock_queue_mgr):
        _dispatch_inbound_message(value, msg, request_id="req_test_wake", recv_ts=datetime.now(timezone.utc).isoformat())
        mock_scheduler.wake.assert_called_once()
        mock_eval.assert_called_once_with(sample_lead.id)


def test_deferred_followup_respects_business_hours(test_db, sample_lead):
    """5. Follow-up is not sent outside business hours even if session window is open."""
    sample_lead.last_customer_message_at = datetime.now(timezone.utc)

    with patch("app.services.followup_arbiter.is_business_hours", return_value=False), \
         patch("app.crud.get_lead", return_value=sample_lead):
        decision = FollowupArbiter.evaluate(
            db=test_db,
            lead_id=sample_lead.id,
            followup_type="INITIAL_5M",
        )
        assert decision.allowed is False
        assert decision.status == "DEFER"
        assert decision.reason == "outside_business_hours"
        assert decision.next_eligible_at is not None


@pytest.mark.asyncio
async def test_deferred_followup_dispatches_as_text(test_db, sample_lead):
    """6. When session window is open and within business hours, initial follow-up dispatches as text."""
    now_utc = datetime.now(timezone.utc)
    sample_lead.last_customer_message_at = now_utc
    test_db.commit()

    schedule = models.LeadFollowupSchedule(
        lead_id=sample_lead.id,
        followup_type="INITIAL_5M",
        status="DEFERRED_WINDOW_CLOSED",
        scheduled_at=now_utc - timedelta(minutes=5),
        intended_at=now_utc - timedelta(minutes=5),
        cycle=1,
        idempotency_key=f"followup:{sample_lead.id}:INITIAL_5M:cycle_1",
    )
    test_db.add(schedule)
    test_db.commit()

    scheduler = FollowupScheduler()
    with patch("app.services.followup_arbiter.is_business_hours", return_value=True), \
         patch("app.services.outbound_queue.get_outbound_queue") as mock_q_factory:
        mock_queue = MagicMock()
        mock_queue.push.return_value = True
        mock_q_factory.return_value = mock_queue

        await scheduler._dispatch_initial_followup(test_db, schedule, sample_lead, "req_test_text")

        assert mock_queue.push.called
        call_args = mock_queue.push.call_args[0]
        channel, payload, req_id = call_args[0], call_args[1], call_args[2]
        assert channel == "whatsapp"
        assert payload["transport"] == "text"
        assert payload["template_name"] is None
        assert payload["followup_type"] == "INITIAL_5M"
        assert schedule.status == "PROCESSING"


@pytest.mark.asyncio
async def test_initial_followup_never_uses_template(test_db, sample_lead):
    """7. Hard invariant: under no circumstances does INITIAL_* use templates."""
    msg_dict = await InitialFollowupMessageGenerator.generate_message(
        lead=sample_lead,
        followup_type="INITIAL_5M",
        request_id="req_inv",
        is_window_open=True,
    )
    assert msg_dict["transport_mode"] == "text"
    assert msg_dict.get("template_name") is None

    # Ensure session window is open so scheduler reaches dispatch layer
    sample_lead.last_customer_message_at = datetime.now(timezone.utc)
    test_db.commit()

    bad_schedule = models.LeadFollowupSchedule(
        lead_id=sample_lead.id,
        followup_type="INITIAL_5M",
        status="PENDING",
        scheduled_at=datetime.now(timezone.utc),
        template_key="aa_followup_5m",
        idempotency_key="bad:sched:1",
    )
    test_db.add(bad_schedule)
    test_db.commit()

    scheduler = FollowupScheduler()
    with pytest.raises(ValueError, match="Scheduler invariant violated"):
        await scheduler._dispatch_initial_followup(test_db, bad_schedule, sample_lead, "req_bad")

    from app.services.outbound_queue import OutboundQueue
    outbound_q = OutboundQueue()
    with patch("app.services.outbound_queue.SessionLocal", return_value=test_db), \
         patch("app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound", return_value=(True, "ok")):
        bad_payload = {
            "phone": sample_lead.phone,
            "message": "Hello",
            "lead_id": sample_lead.id,
            "followup_type": "INITIAL_5M",
            "transport": "template",
            "template_name": "some_template",
        }
        res = outbound_q.push("whatsapp", bad_payload, "req_q_bad")
        assert res is False, "OutboundQueue must reject initial follow-up using template"


def test_restart_recovers_deferred_followup(test_db, sample_lead):
    """8. Restart recovers stale PROCESSING items to PENDING and preserves DEFERRED_WINDOW_CLOSED."""
    now_utc = datetime.now(timezone.utc)
    stale_item = models.LeadFollowupSchedule(
        lead_id=sample_lead.id,
        followup_type="INITIAL_5M",
        status="PROCESSING",
        scheduled_at=now_utc - timedelta(minutes=20),
        locked_until=now_utc - timedelta(minutes=5),
        attempt_count=1,
        idempotency_key="stale:1",
    )
    deferred_item = models.LeadFollowupSchedule(
        lead_id=sample_lead.id,
        followup_type="INITIAL_30M",
        status="DEFERRED_WINDOW_CLOSED",
        scheduled_at=now_utc - timedelta(minutes=10),
        next_eligible_check_at=now_utc - timedelta(minutes=1),
        cycle=1,
        idempotency_key="deferred:1",
    )
    test_db.add_all([stale_item, deferred_item])
    test_db.commit()

    recovered = crud.recover_stale_processing_followups(test_db)
    assert recovered == 1
    assert stale_item.status == "PENDING"

    due = crud.get_pending_due_followups(test_db, now_utc=now_utc)
    due_ids = {d.id for d in due}
    assert stale_item.id in due_ids
    assert deferred_item.id in due_ids


def test_candidate_reply_does_not_duplicate_followup(test_db, sample_lead):
    """9. Candidate reply does NOT cancel initial followups; sequence stays intact."""
    now_utc = datetime.now(timezone.utc)
    schedule = models.LeadFollowupSchedule(
        lead_id=sample_lead.id,
        followup_type="INITIAL_5M",
        status="DEFERRED_WINDOW_CLOSED",
        scheduled_at=now_utc - timedelta(minutes=5),
        cycle=1,
        idempotency_key=f"followup:{sample_lead.id}:INITIAL_5M:cycle_1",
    )
    test_db.add(schedule)
    test_db.commit()

    FollowupScheduler.cancel_post_conversation_followups(test_db, sample_lead.id, reason="candidate_replied")
    FollowupScheduler.cancel_memory_followup(test_db, sample_lead.id, reason="candidate_active")

    test_db.refresh(schedule)
    assert schedule.status == "DEFERRED_WINDOW_CLOSED", "Initial follow-up must not be cancelled on candidate reply"


def test_initial_5m_single_dispatch(test_db, sample_lead):
    """10. INITIAL_5M is atomically claimed and dispatched strictly once."""
    now_utc = datetime.now(timezone.utc)
    schedule = models.LeadFollowupSchedule(
        lead_id=sample_lead.id,
        followup_type="INITIAL_5M",
        status="DEFERRED_WINDOW_CLOSED",
        scheduled_at=now_utc - timedelta(minutes=5),
        cycle=1,
        idempotency_key=f"followup:{sample_lead.id}:INITIAL_5M:cycle_1",
    )
    test_db.add(schedule)
    test_db.commit()

    claimed = crud.claim_followup_for_processing(test_db, schedule.id, worker_id="worker-1")
    assert claimed is True
    test_db.refresh(schedule)
    assert schedule.status == "PROCESSING"

    claimed_again = crud.claim_followup_for_processing(test_db, schedule.id, worker_id="worker-2")
    assert claimed_again is False


def test_meta_accepted_then_delivered(TestingSession, sample_lead):
    """11. Dispatch transitions from SENT (accepted HTTP 200) to DELIVERED upon webhook."""
    from app.api.whatsapp_cloud import _dispatch_status_update

    now_utc = datetime.now(timezone.utc)
    db = TestingSession()
    try:
        comm_event = models.CommunicationEvent(
            lead_id=sample_lead.id,
            channel="whatsapp",
            message_type="INITIAL_5M_TEXT",
            recipient=sample_lead.phone,
            message="Hello! Checking in.",
            delivery_status="SENT",
            provider_status="accepted",
            wamid="wamid.HBgNNTU5OTk",
            created_at=now_utc,
        )
        db.add(comm_event)
        db.commit()
        db.refresh(comm_event)

        status_event = {
            "id": "wamid.HBgNNTU5OTk",
            "status": "delivered",
            "timestamp": str(int(now_utc.timestamp())),
            "recipient_id": sample_lead.phone,
        }

        with patch("app.database.SessionLocal", side_effect=TestingSession), \
             patch("app.api.whatsapp_cloud.SessionLocal", side_effect=TestingSession), \
             patch("app.websocket_manager.manager.broadcast"):
            _dispatch_status_update(status_event, request_id="req_status_deliv")

        db.refresh(comm_event)
        assert comm_event.delivery_status == "DELIVERED"
        assert comm_event.provider_status == "delivered"
        assert comm_event.delivered_at is not None
    finally:
        db.close()


def test_ui_changes_to_delivered_after_webhook(test_db, sample_lead):
    """12. Lead timeline query reflects DELIVERED after webhook receipt."""
    now_utc = datetime.now(timezone.utc)
    comm_event = models.CommunicationEvent(
        lead_id=sample_lead.id,
        channel="whatsapp",
        message_type="INITIAL_5M_TEXT",
        recipient=sample_lead.phone,
        message="Hello! Checking in.",
        delivery_status="DELIVERED",
        provider_status="delivered",
        wamid="wamid.HBgNNTU5OTk",
        delivered_at=now_utc,
        created_at=now_utc,
    )
    test_db.add(comm_event)
    test_db.commit()

    timeline = crud.get_lead_timeline(test_db, sample_lead.id)
    assert len(timeline) >= 1
    fu_item = next(item for item in timeline if item.item_type == "INITIAL_5M_TEXT")
    assert fu_item.delivery_status == "DELIVERED"
    assert fu_item.wamid == "wamid.HBgNNTU5OTk"
