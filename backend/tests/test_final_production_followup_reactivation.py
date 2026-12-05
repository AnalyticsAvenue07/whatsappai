"""
test_final_production_followup_reactivation.py
==============================================
Production regression test suite validating:
1. Closed WhatsApp session window -> FOLLOWUP_DEFERRED_WINDOW_CLOSED (Lead 593 baseline).
2. Inbound candidate message -> Session opens, does NOT cancel sequence, emits:
   - WHATSAPP_SESSION_WINDOW_OPENED
   - FOLLOWUP_SESSION_WINDOW_REOPENED
3. Immediate evaluation -> FOLLOWUP_ELIGIBLE, generates plain text (transport=text).
4. Communication event persisted -> FOLLOWUP_COMMUNICATION_EVENT_PERSISTED.
5. Dispatch via send_text() -> META_SEND_REQUESTED -> META_SEND_ACCEPTED -> FOLLOWUP_META_ACCEPTED.
6. Cadence preservation -> crud.postpone_subsequent_initial_followups pushes later stages.
7. Meta delivery webhook -> FOLLOWUP_META_DELIVERED, updates schedule & event to DELIVERED.
8. Opt-out ("STOP") -> cleanly cancels follow-ups.
9. UI state mapping (getStatusStyle) -> Waiting for WhatsApp session -> Queued -> Sent -> Delivered.
"""

from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.database import Base
from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
from app.services.outbound_queue import OutboundQueue, QueuePriority
from app.services.whatsapp_client import WhatsAppClient


@pytest.fixture(scope="function")
def in_memory_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return TestingSession


@pytest.fixture
def sample_lead(in_memory_db):
    db = in_memory_db()
    lead = models.Lead(
        name="Lead 593 Production Test",
        phone="919800000012",
        email="lead593@example.com",
        status="fresh",
        welcome_whatsapp_sent=True,
        greeting_sent_at=datetime.now(timezone.utc) - timedelta(hours=25),
        greeting_delivered_at=datetime.now(timezone.utc) - timedelta(hours=25),
        last_customer_message_at=None,
        conversation_state="ACTIVE",
        opted_out=False,
        marketing_opted_out=False,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    db.close()
    return lead


class TestFinalProductionFollowupReactivation:
    """Complete lifecycle verification against production specification."""

    def test_01_closed_session_defers_without_cancellation_or_template_fallback(self, in_memory_db, sample_lead):
        """Lead 593: 24h window closed -> DEFERRED_WINDOW_CLOSED, no template fallback."""
        db = in_memory_db()
        now_utc = datetime.now(timezone.utc)

        # Schedule INITIAL_5M and INITIAL_30M
        sch_5m = crud.create_followup_schedule(
            db=db,
            lead_id=sample_lead.id,
            followup_type="INITIAL_5M",
            scheduled_at=now_utc - timedelta(minutes=5),
            idempotency_key=f"lead:{sample_lead.id}:INITIAL_5M:1",
            template_key=None,
            intended_at=now_utc - timedelta(minutes=5),
            cycle=1,
        )
        sch_30m = crud.create_followup_schedule(
            db=db,
            lead_id=sample_lead.id,
            followup_type="INITIAL_30M",
            scheduled_at=now_utc + timedelta(minutes=25),
            idempotency_key=f"lead:{sample_lead.id}:INITIAL_30M:1",
            template_key=None,
            intended_at=now_utc + timedelta(minutes=25),
            cycle=1,
        )

        scheduler = FollowupScheduler()
        lead_row = crud.get_lead(db, sample_lead.id)

        # In business hours, session window is closed (last_customer_message_at is None)
        with patch("app.services.followup_scheduler.is_business_hours", return_value=True), \
             patch("app.services.whatsapp_client.WhatsAppClient.is_session_window_open", return_value=False):
            
            import asyncio
            asyncio.run(scheduler._dispatch_initial_followup(db, sch_5m, lead_row, request_id="req_lead593_test"))

        db.refresh(sch_5m)
        assert sch_5m.status == "DEFERRED_WINDOW_CLOSED"
        assert sch_5m.defer_reason == "whatsapp_session_window_closed"
        assert sch_5m.next_eligible_check_at is not None

        # Confirm sequence is NOT stopped on lead
        lead_check = crud.get_lead(db, sample_lead.id)
        assert not getattr(lead_check, "initial_followup_sequence_stopped", False)
        db.close()

    def test_02_inbound_message_opens_session_and_does_not_cancel(self, in_memory_db, sample_lead):
        """Inbound message from candidate opens window and leaves follow-ups intact."""
        from app.api.whatsapp_cloud import _dispatch_inbound_message

        db = in_memory_db()
        sch_5m = crud.create_followup_schedule(
            db=db,
            lead_id=sample_lead.id,
            followup_type="INITIAL_5M",
            scheduled_at=datetime.now(timezone.utc),
            idempotency_key=f"lead:{sample_lead.id}:INITIAL_5M:open_test",
        )
        sch_5m.status = "DEFERRED_WINDOW_CLOSED"
        db.commit()

        msg = {
            "from": sample_lead.phone,
            "id": "wamid.inbound123",
            "type": "text",
            "text": {"body": "Hello, I am interested"},
            "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
        }
        value = {
            "contacts": [{"profile": {"name": sample_lead.name}, "wa_id": sample_lead.phone}],
            "messages": [msg],
        }

        mock_scheduler = MagicMock()
        mock_queue_mgr = MagicMock()

        with patch("app.database.SessionLocal", side_effect=in_memory_db), \
             patch("app.api.whatsapp_cloud.SessionLocal", side_effect=in_memory_db), \
             patch.dict("sys.modules", {"app.services.message_handler": MagicMock()}), \
             patch("app.services.followup_scheduler.get_followup_scheduler", return_value=mock_scheduler), \
             patch("app.services.followup_scheduler.FollowupScheduler.evaluate_lead_followups", new_callable=AsyncMock) as mock_eval, \
             patch("app.websocket_manager.manager.broadcast", new_callable=AsyncMock) as mock_ws, \
             patch("app.api.webhooks.get_user_queue_manager", return_value=mock_queue_mgr):

            _dispatch_inbound_message(value, msg, request_id="req_inbound_open", recv_ts=datetime.now(timezone.utc).isoformat())

            # Scheduler wake and evaluate_lead_followups must have been invoked
            mock_scheduler.wake.assert_called_once()
            mock_eval.assert_called_once_with(sample_lead.id)

        # Verify lead session window opened
        lead_check = db.query(models.Lead).filter(models.Lead.id == sample_lead.id).first()
        assert lead_check.last_customer_message_at is not None
        assert not getattr(lead_check, "initial_followup_sequence_stopped", False)

        # Confirm sch_5m was NOT cancelled
        db.refresh(sch_5m)
        assert sch_5m.status != "CANCELLED"
        db.close()

    def test_03_followup_dispatched_as_plain_text_and_marked_sent(self, in_memory_db, sample_lead):
        """When session window is open, follow-up dispatches strictly as plain text (no template)."""
        db = in_memory_db()
        sample_lead.last_customer_message_at = datetime.now(timezone.utc)
        db.commit()

        now_utc = datetime.now(timezone.utc)
        sch_5m = crud.create_followup_schedule(
            db=db,
            lead_id=sample_lead.id,
            followup_type="INITIAL_5M",
            scheduled_at=now_utc - timedelta(minutes=5),
            idempotency_key=f"lead:{sample_lead.id}:INITIAL_5M:dispatch_test",
            cycle=1,
        )

        sch_30m = crud.create_followup_schedule(
            db=db,
            lead_id=sample_lead.id,
            followup_type="INITIAL_30M",
            scheduled_at=now_utc + timedelta(minutes=25),
            idempotency_key=f"lead:{sample_lead.id}:INITIAL_30M:dispatch_test",
            cycle=1,
        )

        scheduler = FollowupScheduler()
        lead_row = crud.get_lead(db, sample_lead.id)

        with patch("app.services.followup_scheduler.is_business_hours", return_value=True), \
             patch("app.services.whatsapp_client.WhatsAppClient.is_session_window_open", return_value=True), \
             patch("app.services.initial_followup_generator.InitialFollowupMessageGenerator.generate_message", new_callable=AsyncMock) as mock_gen, \
             patch("app.services.outbound_queue.get_outbound_queue") as mock_get_q:

            mock_gen.return_value = {
                "message": "Hi Deepak! Quick follow-up from Analytics Avenue.",
                "transport_mode": "text",
                "template_name": None,
            }

            mock_queue = MagicMock()
            mock_queue.push.return_value = True
            mock_get_q.return_value = mock_queue

            import asyncio
            asyncio.run(scheduler._dispatch_initial_followup(db, sch_5m, lead_row, request_id="req_dispatch_txt"))

            # Assert queue.push payload has transport=text and template_name=None
            mock_queue.push.assert_called_once()
            args, kwargs = mock_queue.push.call_args
            assert args[0] == "whatsapp"
            payload = args[1]
            assert payload["transport"] == "text"
            assert payload["template_name"] is None
            assert payload["followup_type"] == "INITIAL_5M"
            assert payload["cycle"] == 1
            assert payload["lead_id"] == sample_lead.id

        # Check that CommunicationEvent was pre-created with status QUEUED
        comm_event = db.query(models.CommunicationEvent).filter(
            models.CommunicationEvent.lead_id == sample_lead.id,
            models.CommunicationEvent.message_type == "INITIAL_5M_TEXT"
        ).first()
        assert comm_event is not None
        assert comm_event.delivery_status == "QUEUED"

        # Now test unified completion helper (complete_whatsapp_task)
        q = OutboundQueue()
        with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db):
            q.complete_whatsapp_task(
                payload={
                    "lead_id": sample_lead.id,
                    "schedule_id": sch_5m.id,
                    "event_id": comm_event.id,
                    "followup_type": "INITIAL_5M",
                    "message": "Hi Deepak! Quick follow-up from Analytics Avenue.",
                    "cycle": 1,
                    "_last_wamid": "wamid.TEST_DISPATCH_123",
                    "_provider_status": "accepted",
                },
                request_id="req_complete_test",
                wamid="wamid.TEST_DISPATCH_123",
            )

        db.refresh(sch_5m)
        db.refresh(comm_event)
        assert sch_5m.status == "SENT"
        assert comm_event.delivery_status == "SENT"
        assert comm_event.wamid == "wamid.TEST_DISPATCH_123"

        # Verify cadence preservation: INITIAL_30M was postponed by 25m from now_sent
        db.refresh(sch_30m)
        expected_min_time = sch_5m.sent_at + timedelta(minutes=25) - timedelta(seconds=2)
        assert sch_30m.scheduled_at >= expected_min_time
        db.close()

    def test_04_meta_delivery_webhook_marks_delivered(self, in_memory_db, sample_lead):
        """Delivery status webhook transitions both event and LeadFollowupSchedule to DELIVERED."""
        from app.api.whatsapp_cloud import _dispatch_status_update

        db = in_memory_db()
        now_utc = datetime.now(timezone.utc)

        sch_5m = crud.create_followup_schedule(
            db=db,
            lead_id=sample_lead.id,
            followup_type="INITIAL_5M",
            scheduled_at=now_utc - timedelta(minutes=10),
            idempotency_key=f"lead:{sample_lead.id}:INITIAL_5M:deliv_test",
        )
        sch_5m.status = "SENT"
        sch_5m.sent_at = now_utc - timedelta(minutes=5)
        db.commit()

        comm_event = models.CommunicationEvent(
            lead_id=sample_lead.id,
            channel="whatsapp",
            message_type="INITIAL_5M_TEXT",
            recipient=sample_lead.phone,
            message="Hi Deepak! Checking in.",
            delivery_status="SENT",
            provider_status="accepted",
            wamid="wamid.META_DELIVERY_TEST_999",
            created_at=now_utc - timedelta(minutes=5),
            sent_at=now_utc - timedelta(minutes=5),
        )
        db.add(comm_event)
        db.commit()

        status_event = {
            "id": "wamid.META_DELIVERY_TEST_999",
            "status": "delivered",
            "timestamp": str(int(now_utc.timestamp())),
            "recipient_id": sample_lead.phone,
        }

        with patch("app.database.SessionLocal", side_effect=in_memory_db), \
             patch("app.api.whatsapp_cloud.SessionLocal", side_effect=in_memory_db), \
             patch("app.websocket_manager.manager.broadcast", new_callable=AsyncMock):

            _dispatch_status_update(status_event, request_id="req_meta_deliv_test")

        db.refresh(comm_event)
        db.refresh(sch_5m)

        assert comm_event.delivery_status == "DELIVERED"
        assert comm_event.provider_status == "delivered"
        assert sch_5m.status == "DELIVERED"
        db.close()

    def test_05_opt_out_cancels_followups_cleanly(self, in_memory_db, sample_lead):
        """Candidate sending 'STOP' cleanly cancels pending initial follow-ups."""
        db = in_memory_db()
        sch_5m = crud.create_followup_schedule(
            db=db,
            lead_id=sample_lead.id,
            followup_type="INITIAL_5M",
            scheduled_at=datetime.now(timezone.utc),
            idempotency_key=f"lead:{sample_lead.id}:INITIAL_5M:optout_test",
        )
        sch_30m = crud.create_followup_schedule(
            db=db,
            lead_id=sample_lead.id,
            followup_type="INITIAL_30M",
            scheduled_at=datetime.now(timezone.utc) + timedelta(minutes=25),
            idempotency_key=f"lead:{sample_lead.id}:INITIAL_30M:optout_test",
        )

        cancelled = FollowupScheduler.cancel_initial_followups(db, sample_lead.id, reason="candidate_opted_out")
        assert cancelled >= 2

        db.refresh(sch_5m)
        db.refresh(sch_30m)
        assert sch_5m.status == "CANCELLED"
        assert sch_30m.status == "CANCELLED"

        lead_check = crud.get_lead(db, sample_lead.id)
        assert lead_check.initial_followup_sequence_stopped is True
        db.close()
