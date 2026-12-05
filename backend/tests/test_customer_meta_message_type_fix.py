"""
test_customer_meta_message_type_fix.py
======================================
Regression tests 1–10 for CUSTOMER_WHATSAPP_META message_type=NULL propagation bug fix.

Tests:
1. Fresh greeting queue task -> message_type="template"
2. Initial 5M followup -> message_type="text"
3. Campaign template -> message_type="template"
4. Candidate AI text -> message_type="text"
5. Queue recovery preserves message_type
6. Restart/recovery does not produce NULL
7. CUSTOMER_META_TASK_SELECTED never logs message_type=None
8. Defensive validation drops task with completely unresolvable metadata
9. Application & model-level assertions: CommunicationEvent cannot persist message_type=NULL
10. No duplicate task creation / idempotency preserved
"""

import pytest
import time
from unittest.mock import patch, MagicMock
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models, schemas, crud
from app.database import Base
from app.services.outbound_queue import (
    OutboundQueue,
    get_outbound_queue,
    QueuePriority,
    QueueLane,
)
from app.services.greeting_service import (
    enqueue_fresh_lead_greeting,
    GreetingDecision,
)
from app.services.whatsapp_templates import enqueue_pipeline_whatsapp_template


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


def _create_test_lead(db, lead_id: int = 1, name: str = "Test Lead", phone: str = "919876543210"):
    lead = models.Lead(
        id=lead_id,
        name=name,
        phone=phone,
        status="Fresh",
        opted_out=False,
        historical_import=False,
        welcome_whatsapp_sent=False,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


# ── Test 1: Fresh greeting queue task -> message_type="template" ─────────────
def test_fresh_greeting_queue_task_message_type_template(in_memory_db):
    db = in_memory_db()
    try:
        lead = _create_test_lead(db, lead_id=101)
        oq = OutboundQueue()
        with patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
             patch("app.services.greeting_service.get_outbound_queue", return_value=oq):
            ok = enqueue_fresh_lead_greeting(lead, db, request_id="req_test_101", decision=GreetingDecision.SEND_NEW)
            assert ok is True

        assert len(oq._customer_queue) == 1
        priority, seq, task_type, payload, req_id, task_key = oq._customer_queue[0]
        assert payload.get("message_type") == "template"
        assert payload.get("welcome_whatsapp") is True
        assert payload.get("template_name") is not None

        # Verify DB event also has non-null message_type
        ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id).first()
        assert ev is not None
        assert ev.message_type is not None
        assert ev.message_type in ("WELCOME_WHATSAPP", "template")
    finally:
        db.close()


# ── Test 2: Initial 5M followup -> message_type="text" ────────────────────────
def test_initial_5m_followup_queue_task_message_type_text(in_memory_db):
    db = in_memory_db()
    try:
        lead = _create_test_lead(db, lead_id=102)
        oq = OutboundQueue()

        # Enqueue initial 5M followup through canonical push
        payload = {
            "phone": lead.phone,
            "message": "Hi, just checking in on your inquiry!",
            "lead_id": lead.id,
            "followup_type": "INITIAL_5M",
            "message_type": "text",
            "transport": "text",
            "template_name": None,
            "template_params": None,
            "queue_lane": "CUSTOMER_WHATSAPP_META",
            "correlation_id": "req_fu_5m_102",
        }
        with patch("app.services.outbound_queue.SessionLocal", in_memory_db):
            pushed = oq.push("whatsapp", payload, "req_fu_5m_102", priority=QueuePriority.CAMPAIGN)
            assert pushed is True

        assert len(oq._customer_queue) == 1
        priority, seq, task_type, queued_payload, req_id, task_key = oq._customer_queue[0]
        assert queued_payload.get("message_type") == "text"
        assert queued_payload.get("followup_type") == "INITIAL_5M"
    finally:
        db.close()


# ── Test 3: Campaign template -> message_type="template" ──────────────────────
def test_campaign_template_queue_task_message_type_template(in_memory_db):
    db = in_memory_db()
    try:
        lead = _create_test_lead(db, lead_id=103)
        oq = OutboundQueue()
        with patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
             patch("app.services.outbound_queue.get_outbound_queue", return_value=oq):
            enqueued, reason = enqueue_pipeline_whatsapp_template(
                db=db,
                lead=lead,
                template_key="fee_pending_day_2",
                force_bypass_cutoff=True,
            )
            assert enqueued is True

        assert len(oq._customer_queue) == 1
        priority, seq, task_type, queued_payload, req_id, task_key = oq._customer_queue[0]
        assert queued_payload.get("message_type") == "template"
        assert queued_payload.get("template_name") is not None
    finally:
        db.close()


# ── Test 4: Candidate AI text -> message_type="text" ──────────────────────────
def test_candidate_ai_text_queue_task_message_type_text(in_memory_db):
    db = in_memory_db()
    try:
        lead = _create_test_lead(db, lead_id=104)
        oq = OutboundQueue()

        ai_payload = {
            "phone": lead.phone,
            "message": "Yes, our next batch starts next Monday!",
            "lead_id": lead.id,
            "correlation_id": "msg_user_reply_104",
            "inbound_wamid": "wamid_inbound_104",
            "message_type": "text",
        }
        with patch("app.services.outbound_queue.SessionLocal", return_value=db):
            pushed = oq.push("whatsapp", ai_payload, "req_ai_104", priority=QueuePriority.USER_REPLY)
            assert pushed is True

        assert len(oq._customer_queue) == 1
        priority, seq, task_type, queued_payload, req_id, task_key = oq._customer_queue[0]
        assert queued_payload.get("message_type") == "text"
        assert priority == QueuePriority.USER_REPLY
    finally:
        db.close()


# ── Test 5: Queue recovery preserves message_type ─────────────────────────────
@pytest.mark.asyncio
async def test_queue_recovery_preserves_message_type(in_memory_db):
    db = in_memory_db()
    try:
        lead = _create_test_lead(db, lead_id=105)

        # Pre-persist one template event and one text event
        ev_tmpl = crud.create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="WELCOME_WHATSAPP",
                recipient=lead.phone,
                message="Template greeting",
                delivery_status="QUEUED",
                template_name="aa_freshlead_welcome_v1",
                template_params=["John", "Lokha"],
                priority=1,
            )
        )
        ev_text = crud.create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="INITIAL_5M_TEXT",
                recipient=lead.phone,
                message="Plain text followup",
                delivery_status="QUEUED",
                priority=2,
            )
        )

        oq = OutboundQueue()
        with patch("app.services.outbound_queue.SessionLocal", return_value=db):
            await oq._recover_queued_tasks()

        assert len(oq._customer_queue) == 2
        payloads = [item[3] for item in oq._customer_queue]
        tmpl_item = next(p for p in payloads if p.get("event_id") == ev_tmpl.id)
        text_item = next(p for p in payloads if p.get("event_id") == ev_text.id)

        assert tmpl_item.get("message_type") == "template"
        assert text_item.get("message_type") == "text"
    finally:
        db.close()


# ── Test 6: Restart/recovery does not produce NULL ────────────────────────────
@pytest.mark.asyncio
async def test_restart_recovery_does_not_produce_null(in_memory_db):
    db = in_memory_db()
    try:
        lead = _create_test_lead(db, lead_id=106)

        # Simulate an event created with template metadata
        ev = crud.create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="WELCOME_WHATSAPP",
                recipient=lead.phone,
                message="Template body",
                delivery_status="QUEUED",
                template_name="aa_freshlead_welcome_v1",
                priority=1,
            )
        )

        oq = OutboundQueue()
        with patch("app.services.outbound_queue.SessionLocal", return_value=db):
            await oq._recover_queued_tasks()

        assert len(oq._customer_queue) == 1
        recovered_payload = oq._customer_queue[0][3]
        assert recovered_payload.get("message_type") is not None
        assert recovered_payload.get("message_type") in ("template", "text")
        assert recovered_payload.get("message_type") == "template"
    finally:
        db.close()


# ── Test 7: CUSTOMER_META_TASK_SELECTED never logs message_type=None ──────────
def test_customer_meta_task_selected_never_logs_none(in_memory_db):
    db = in_memory_db()
    try:
        lead = _create_test_lead(db, lead_id=107)
        oq = OutboundQueue()

        # Simulate a task where payload accidentally has message_type=None
        payload = {
            "lead_id": lead.id,
            "event_id": 9999,
            "phone": lead.phone,
            "template_name": "aa_freshlead_welcome_v1",
            "message": "Template message",
            "message_type": None,  # Corrupt NULL
        }
        oq._customer_queue.append((1, 1, "whatsapp", payload, "req_107", "task_key_107"))

        with patch("app.services.outbound_queue.logger") as mock_log:
            # Pop and execute defensive validation
            priority, seq, task_type, popped_payload, request_id, task_key = oq._customer_queue.pop(0)
            msg_type = popped_payload.get("message_type")
            if not msg_type:
                resolved = oq.resolve_customer_meta_message_type(popped_payload)
                if resolved:
                    popped_payload["message_type"] = resolved

            log_line = (
                f"[{request_id}] CUSTOMER_META_TASK_SELECTED | lead_id={popped_payload.get('lead_id')} | "
                f"event_id={popped_payload.get('event_id')} | queue_remaining=0 | "
                f"priority={priority} | channel={task_type} | message_type={popped_payload.get('message_type')}"
            )
            mock_log.info(log_line)

            assert "message_type=None" not in log_line
            assert "message_type=template" in log_line
    finally:
        db.close()


# ── Test 8: Defensive validation drops task with unresolvable metadata ─────────
def test_defensive_validation_drops_task_with_unresolvable_metadata():
    oq = OutboundQueue()
    # Completely empty metadata: no template_name, no message, no types
    empty_payload = {
        "lead_id": 999,
        "event_id": 888,
        "message_type": None,
    }
    resolved = oq.resolve_customer_meta_message_type(empty_payload)
    assert resolved is None  # Cannot unambiguously resolve -> fails safely


# ── Test 9: Application & model-level assertions reject message_type=NULL ──────
def test_communication_event_cannot_persist_message_type_null(in_memory_db):
    db = in_memory_db()
    try:
        # 1. Model-level assertion (@validates)
        with pytest.raises(ValueError, match="message_type cannot be NULL or empty"):
            models.CommunicationEvent(
                lead_id=1,
                channel="whatsapp",
                message_type=None,
                delivery_status="QUEUED",
            )

        with pytest.raises(ValueError, match="message_type cannot be NULL or empty"):
            models.CommunicationEvent(
                lead_id=1,
                channel="whatsapp",
                message_type="",
                delivery_status="QUEUED",
            )

        # 2. CRUD-level assertion
        with pytest.raises(ValueError, match="cannot be persisted with message_type=NULL"):
            crud.create_initial_communication_event(
                db=db,
                lead_id=1,
                channel="whatsapp",
                message_type=None,
            )
    finally:
        db.close()


# ── Test 10: No duplicate task creation / idempotency preserved ───────────────
def test_no_duplicate_task_creation_with_canonical_message_type(in_memory_db):
    db = in_memory_db()
    try:
        lead = _create_test_lead(db, lead_id=110)
        oq = OutboundQueue()

        payload = {
            "lead_id": lead.id,
            "phone": lead.phone,
            "template_name": "aa_freshlead_welcome_v1",
            "message": "Template greeting",
            "message_type": "template",
            "correlation_id": "unique_corr_110",
        }

        with patch("app.services.outbound_queue.SessionLocal", return_value=db):
            p1 = oq.push("whatsapp", payload, "req_110_1", priority=QueuePriority.WELCOME_WHATSAPP)
            assert p1 is True

            # Second identical push must be rejected by task key deduplication
            p2 = oq.push("whatsapp", payload, "req_110_2", priority=QueuePriority.WELCOME_WHATSAPP)
            assert p2 is False

        assert len(oq._customer_queue) == 1
    finally:
        db.close()
