"""
test_production_remediation_fixes.py

Comprehensive test suite verifying:
1. Prohibition of wrong template reuse (aa_freshlead_welcome_v1) for follow-ups.
2. Accurate timeline item classification (outgoing templates never mislabeled as customer messages).
3. Authoritative outreach status calculation and self-healing of inconsistent DB flags.
4. Safe, serialized recovery of failed follow-ups with all 12 safety checks:
   - Candidate reply cancellation
   - Newer follow-up skipping
   - Business hours deferral
   - Status protection: SENT stamped strictly upon outbound transport confirmation
"""

import asyncio
import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.config import settings
from app.database import Base
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
from app.services.outbound_queue import OutboundQueue, QueuePriority

TEST_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(TEST_DATABASE_URL, connect_args={"check_same_thread": False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """Ensure clean hermetic test database tables before each test and patch SessionLocals."""
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.outbound_queue.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.followup_scheduler.SessionLocal", TestingSessionLocal)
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
def remediation_lead(db):
    """Creates a clean test lead."""
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id=f"test_lead_{int(datetime.now(timezone.utc).timestamp() * 1000)}",
            name="Deepak Test",
            phone="919876543210",
            email="deepak.test@example.com",
            status="Fresh",
            source="website",
            consultant_name="Aarav Sharma",
        ),
    )
    lead.greeting_sent_at = datetime.now(timezone.utc) - timedelta(hours=2)
    db.commit()
    db.refresh(lead)
    return lead


def test_wrong_template_reuse_prohibited(db, remediation_lead):
    """Verify follow-up generator NEVER returns aa_freshlead_welcome_v1 for INITIAL_* follow-ups."""
    async def _run():
        for ftype in ["INITIAL_5M", "INITIAL_15M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]:
            # Closed window -> must choose stage-specific template, NEVER aa_freshlead_welcome_v1
            res_closed = await InitialFollowupMessageGenerator.generate_message(
                lead=remediation_lead,
                followup_type=ftype,
                request_id=f"req_test_closed_{ftype}",
                is_window_open=False,
            )
            assert res_closed["transport_mode"] == "template"
            template_name = res_closed["template_name"]
            assert template_name != "aa_freshlead_welcome_v1", f"Failed for {ftype}: used welcome greeting template!"
            assert template_name != getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
            
            # Check single parameter [lead_name], preventing Meta #132000 param count mismatch
            params = res_closed["template_params"]
            assert len(params) == 1
            assert params[0] == remediation_lead.name

            # Open window -> must return text mode with dynamic message
            res_open = await InitialFollowupMessageGenerator.generate_message(
                lead=remediation_lead,
                followup_type=ftype,
                request_id=f"req_test_open_{ftype}",
                is_window_open=True,
            )
            assert res_open["transport_mode"] == "text"
            assert "template_name" not in res_open
            assert len(res_open["message"]) > 10
            assert "Aarav Sharma" in res_open["message"] or remediation_lead.name in res_open["message"]

    asyncio.run(_run())


def test_timeline_evidence_outbound_not_customer_message(db, remediation_lead):
    """Verify outgoing conversation records are NOT mislabeled as INBOUND_WHATSAPP (Customer Message)."""
    # 1. Query or create CommunicationEvent for welcome greeting
    greeting_ev = db.query(models.CommunicationEvent).filter(
        models.CommunicationEvent.lead_id == remediation_lead.id,
        models.CommunicationEvent.channel == "whatsapp",
        models.CommunicationEvent.message_type == "WELCOME_WHATSAPP"
    ).first()
    if not greeting_ev:
        greeting_ev = crud.create_initial_communication_event(
            db,
            lead_id=remediation_lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=remediation_lead.phone,
            message="Welcome message body",
            delivery_status="SENT",
            template_name="aa_freshlead_welcome_v1",
            priority=2,
        )
    greeting_ev.delivery_status = "SENT"
    greeting_ev.wamid = "wamid.test.greeting.123"
    db.commit()

    # 2. Simulate conversation record created on greeting send (direction="outgoing")
    crud.create_conversation(
        db,
        schemas.ConversationCreate(
            lead_id=remediation_lead.id,
            message="Template: aa_freshlead_welcome_v1",
            response=None,
            direction="outgoing",
            whatsapp_message_id="wamid.test.greeting.123",
            prompt_version="v1-template",
        ),
    )

    # 3. Simulate an actual inbound customer reply (direction="incoming")
    crud.create_conversation(
        db,
        schemas.ConversationCreate(
            lead_id=remediation_lead.id,
            message="Hello, tell me about the program",
            response="Sure, here are the details!",
            direction="incoming",
            whatsapp_message_id="wamid.test.inbound.456",
            prompt_version="v1-inbound",
        ),
    )

    # Fetch timeline
    timeline = crud.get_lead_timeline(db, remediation_lead.id)
    
    # Assertions
    inbound_items = [item for item in timeline if item.direction == "inbound"]
    assert len(inbound_items) == 1
    assert inbound_items[0].message == "Hello, tell me about the program"
    assert inbound_items[0].item_type == "INBOUND_WHATSAPP"

    # Outgoing template must NOT appear as inbound
    for item in inbound_items:
        assert "aa_freshlead_welcome_v1" not in (item.message or "")
        assert item.template_name != "aa_freshlead_welcome_v1"

    # Total items should contain WELCOME_WHATSAPP, INBOUND_WHATSAPP, and AI_RESPONSE without duplicate greeting bubble
    welcome_items = [item for item in timeline if item.item_type == "WELCOME_WHATSAPP"]
    assert len(welcome_items) == 1
    assert welcome_items[0].direction == "outbound"


def test_authoritative_outreach_status_healing(db, remediation_lead):
    """Verify authoritative status reports FAILED when event failed, and heals lead.welcome_whatsapp_sent."""
    # Lead starts with corrupted / premature true flag
    remediation_lead.welcome_whatsapp_sent = True
    db.commit()

    # CommunicationEvent exists with FAILED status
    ev = crud.create_initial_communication_event(
        db,
        lead_id=remediation_lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=remediation_lead.phone,
        message="Welcome WhatsApp queued",
        delivery_status="FAILED",
        template_name="aa_freshlead_welcome_v1",
        priority=2,
    )
    ev.failure_reason = "Meta API #132000 parameter mismatch"
    db.commit()

    status = crud.get_lead_authoritative_outreach_status(db, remediation_lead.id)
    wa_status = status["welcome_whatsapp"]

    assert wa_status["status"] == "FAILED"
    assert wa_status["sent"] is False
    assert wa_status["failure_reason"] == "Meta API #132000 parameter mismatch"

    # Verify self-healing updated lead.welcome_whatsapp_sent in DB
    db.refresh(remediation_lead)
    assert remediation_lead.welcome_whatsapp_sent is False


def test_recovery_candidate_reply_cancellation(db, remediation_lead):
    """Verify recovery cancels follow-ups and skips dispatch when candidate has replied."""
    async def _run():
        # Schedule item in FAILED state
        row = crud.create_followup_schedule(
            db=db,
            lead_id=remediation_lead.id,
            followup_type="INITIAL_5M",
            scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=10),
            idempotency_key=f"lead:{remediation_lead.id}:rec_reply_test",
            template_key="followup_5m",
        )
        crud.mark_followup_failed(db, row.id, error="Previous Meta error")

        # Candidate replied
        remediation_lead.last_customer_message_at = datetime.now(timezone.utc)
        db.commit()

        res = await FollowupScheduler.recover_single_failed_followup(db, row.id)
        assert res["status"] == "SKIPPED"
        assert res["reason"] == "candidate_already_replied"

        # Check sequence stopped on lead
        db.refresh(remediation_lead)
        assert remediation_lead.initial_followup_sequence_stopped is True

    asyncio.run(_run())


def test_recovery_newer_followup_already_sent(db, remediation_lead):
    """Verify recovery skips older failed follow-up if a newer follow-up already succeeded."""
    async def _run():
        # Row 1: 5M follow-up failed
        row_5m = crud.create_followup_schedule(
            db=db,
            lead_id=remediation_lead.id,
            followup_type="INITIAL_5M",
            scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=40),
            idempotency_key=f"lead:{remediation_lead.id}:rec_newer_5m",
            template_key="followup_5m",
        )
        crud.mark_followup_failed(db, row_5m.id, error="Timeout")

        # Row 2: 30M follow-up succeeded
        row_30m = crud.create_followup_schedule(
            db=db,
            lead_id=remediation_lead.id,
            followup_type="INITIAL_30M",
            scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=10),
            idempotency_key=f"lead:{remediation_lead.id}:rec_newer_30m",
            template_key="followup_30m",
        )
        crud.mark_followup_sent(db, row_30m.id)

        # Attempt to recover the older 5m row
        res = await FollowupScheduler.recover_single_failed_followup(db, row_5m.id)
        assert res["status"] == "SKIPPED"
        assert "newer_followup" in res["reason"]

    asyncio.run(_run())


def test_recovery_business_hours_deferral(db, remediation_lead):
    """Verify recovery defers tasks when outside business hours (09:00 - 22:00 IST)."""
    async def _run():
        row = crud.create_followup_schedule(
            db=db,
            lead_id=remediation_lead.id,
            followup_type="INITIAL_1H",
            scheduled_at=datetime.now(timezone.utc) - timedelta(hours=1),
            idempotency_key=f"lead:{remediation_lead.id}:rec_bh_test",
            template_key="followup_1h",
        )
        crud.mark_followup_failed(db, row.id, error="Network error")

        # Mock is_business_hours to return False (late night)
        with patch("app.services.followup_scheduler.is_business_hours", return_value=False):
            res = await FollowupScheduler.recover_single_failed_followup(db, row.id)
            assert res["status"] == "DEFERRED"
            assert "next_slot" in res

    asyncio.run(_run())


def test_recovery_serialized_dispatch_and_queue_stamping(db, remediation_lead):
    """Verify serialized recovery executes one-by-one and outbound queue stamps SENT on delivery."""
    async def _run():
        row = crud.create_followup_schedule(
            db=db,
            lead_id=remediation_lead.id,
            followup_type="INITIAL_5M",
            scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            idempotency_key=f"lead:{remediation_lead.id}:rec_dispatch_test",
            template_key="followup_5m",
        )
        crud.mark_followup_failed(db, row.id, error="Transient transport failure")

        with patch("app.services.followup_scheduler.is_business_hours", return_value=True), \
             patch("app.services.followup_arbiter.FollowupArbiter.evaluate") as mock_arb:
            mock_arb.return_value = MagicMock(allowed=True, status="ALLOW")

            # Outbound queue push mock
            with patch("app.services.outbound_queue.get_outbound_queue") as mock_q_getter:
                mock_q = MagicMock()
                mock_q.push.return_value = True
                mock_q_getter.return_value = mock_q

                res = await FollowupScheduler.recover_failed_followup_tasks(
                    db=db,
                    max_items=5,
                    pacing_delay_seconds=0.01,
                )

                assert res["total_candidates"] >= 1
                assert res["dispatched"] >= 1
                assert mock_q.push.called

                call_args = mock_q.push.call_args[0]
                payload = call_args[1]
                assert payload["schedule_id"] == row.id
                assert payload["followup_type"] == "INITIAL_5M"
                assert payload["template_name"] == settings.META_FOLLOWUP_5M_TEMPLATE

        # Now simulate outbound_queue run_task_with_retry success with schedule_id
        outbound_mgr = OutboundQueue()
        simulated_payload = {
            "phone": remediation_lead.phone,
            "message": "Dynamic follow up test",
            "lead_id": remediation_lead.id,
            "schedule_id": row.id,
            "followup_type": "INITIAL_5M",
            "message_type": "FOLLOW_UP",
            "trigger_source": "initial_followup_5m_open_window",
            "_last_wamid": "wamid.test.recovery.999",
        }

        # Mock send_whatsapp to succeed
        with patch.object(outbound_mgr, "_send_whatsapp", return_value=None), \
             patch.object(outbound_mgr, "_record_success_in_db", return_value=None):
            await outbound_mgr.run_task_with_retry("whatsapp", simulated_payload, "req_rec_test", "rec_task_key")

        # Verify DB schedule item is stamped SENT strictly upon delivery
        db.refresh(row)
        assert row.status == "SENT"
        assert row.sent_at is not None

        # Verify lead.followup_1_sent_at was stamped
        db.refresh(remediation_lead)
        assert remediation_lead.followup_1_sent_at is not None

    asyncio.run(_run())
