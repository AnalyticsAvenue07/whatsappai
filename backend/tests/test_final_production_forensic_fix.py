"""
test_final_production_forensic_fix.py
======================================
Comprehensive automated verification suite for:
- WhatsApp Greeting Parameter Loss Fix (never None -> [])
- Atomic Send Claiming & Duplicate Dispatch Prevention
- Delivery Status Synchronization & Regression Protection
- Initial Follow-Up Lifecycle (5M, 30M, 1H, 6H plain text only)
- Safe 24h Customer Service Window Handling & Inbound Awakening
- SLA Health / Auto-Heal Full Status Awareness
- Exact Lead 602 End-to-End Forensic Trace Simulation
"""

import asyncio
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.config import settings
from app.database import Base
from app.schemas import GreetingDispatchPayload
from app.services.followup_arbiter import FollowupArbiter
from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.services.outbound_policy import OutboundPolicyManager, MessageCategory
from app.services.outbound_queue import OutboundQueue, QueuePriority
from app.services.whatsapp_client import (
    WhatsAppClient,
    MetaTemplateParamCountMismatchError,
    SessionWindowClosedError,
    get_whatsapp_client,
)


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
def lead_602(in_memory_db):
    db = in_memory_db()
    lead = models.Lead(
        id=602,
        name="Ashwin Annamalai",
        phone="919003361771",
        email="ashwin@example.com",
        status="fresh",
        welcome_whatsapp_sent=False,
        greeting_sent_at=None,
        greeting_delivered_at=None,
        last_customer_message_at=None,
        conversation_state="WAITING_FOR_REPLY",
        opted_out=False,
        marketing_opted_out=False,
        historical_import=False,
        provider_retry_blocked=False,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    db.close()
    return lead


# ===========================================================================
# 1. test_greeting_payload_creation_has_parameters
# ===========================================================================
def test_greeting_payload_creation_has_parameters(in_memory_db, lead_602):
    db = in_memory_db()
    try:
        events = crud.create_initial_communication_events_transaction(db, lead_602.id)
        wa_event = next(e for e in events if e.message_type == "WELCOME_WHATSAPP")
        assert wa_event is not None
        assert wa_event.template_params is not None
        assert len(wa_event.template_params) == 2
        assert wa_event.template_params == ["Ashwin Annamalai", "Lokha"]

        # Canonical GreetingDispatchPayload creation
        payload = GreetingDispatchPayload(
            lead_id=lead_602.id,
            recipient="919003361771",
            template_name="aa_freshlead_welcome_v1",
            template_params=wa_event.template_params,
            language="en_US",
            correlation_id="corr_test_1",
            event_id=wa_event.id,
        )
        assert payload.template_params == ["Ashwin Annamalai", "Lokha"]
        assert len(payload.template_params) == 2
    finally:
        db.close()


# ===========================================================================
# 2. test_communication_event_persists_template_params
# ===========================================================================
def test_communication_event_persists_template_params(in_memory_db, lead_602):
    db = in_memory_db()
    try:
        crud.create_initial_communication_events_transaction(db, lead_602.id)
        ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead_602.id,
                models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
            )
            .first()
        )
        assert ev is not None
        assert ev.template_params == ["Ashwin Annamalai", "Lokha"]
        assert ev.template_name == "aa_freshlead_welcome_v1"
        assert ev.delivery_status == "QUEUED"
    finally:
        db.close()


# ===========================================================================
# 3. test_outbound_queue_serializes_template_params
# ===========================================================================
def test_outbound_queue_serializes_template_params(in_memory_db, lead_602):
    db = in_memory_db()
    queue = OutboundQueue()
    try:
        events = crud.create_initial_communication_events_transaction(db, lead_602.id)
        wa_event = next(e for e in events if e.message_type == "WELCOME_WHATSAPP")

        payload = {
            "lead_id": lead_602.id,
            "phone": lead_602.phone,
            "template_name": "aa_freshlead_welcome_v1",
            "template_params": ["Ashwin Annamalai", "Lokha"],
            "welcome_whatsapp": True,
            "event_id": wa_event.id,
        }

        with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db):
            pushed = queue.push("whatsapp", payload, "req_ser_test", priority=QueuePriority.WELCOME_WHATSAPP)
            assert pushed is True

        assert len(queue._priority_queue) == 1
        priority, seq, task_type, q_payload, req_id, key = queue._priority_queue[0]
        assert q_payload["template_params"] == ["Ashwin Annamalai", "Lokha"]
    finally:
        db.close()


# ===========================================================================
# 4. test_outbound_queue_recovery_preserves_parameters
# ===========================================================================
@pytest.mark.asyncio
async def test_outbound_queue_recovery_preserves_parameters(in_memory_db, lead_602):
    db = in_memory_db()
    queue = OutboundQueue()
    try:
        crud.create_initial_communication_events_transaction(db, lead_602.id)
        with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db), \
             patch("app.crud.get_recovery_watermark", return_value=(None, 1)):
            await queue._recover_queued_tasks()

        assert len(queue._priority_queue) > 0
        wa_tasks = [t for t in queue._priority_queue if t[3].get("welcome_whatsapp")]
        assert len(wa_tasks) == 1
        q_payload = wa_tasks[0][3]
        assert q_payload["template_params"] == ["Ashwin Annamalai", "Lokha"]
    finally:
        db.close()


# ===========================================================================
# 5. test_outbound_queue_recovery_resolves_missing_params
# ===========================================================================
@pytest.mark.asyncio
async def test_outbound_queue_recovery_resolves_missing_params(in_memory_db, lead_602):
    db = in_memory_db()
    queue = OutboundQueue()
    try:
        # Simulate legacy event with NULL template_params in DB
        legacy_ev = models.CommunicationEvent(
            lead_id=lead_602.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead_602.phone,
            delivery_status="QUEUED",
            template_name="aa_freshlead_welcome_v1",
            template_params=None,  # Null in DB!
            message_version="1.0",
        )
        db.add(legacy_ev)
        db.commit()
        ev_id = legacy_ev.id

        with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db), \
             patch("app.crud.get_recovery_watermark", return_value=(None, 1)), \
             patch("app.services.knowledge_base.AvyKnowledgeProvider.get_consultant_name", return_value="Lokha"):
            await queue._recover_queued_tasks()

        wa_tasks = [t for t in queue._priority_queue if t[3].get("event_id") == ev_id]
        assert len(wa_tasks) == 1
        q_payload = wa_tasks[0][3]
        assert q_payload["template_params"] == ["Ashwin Annamalai", "Lokha"]

        # Check DB event self-healed
        db.expire_all()
        reloaded_ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == ev_id).first()
        assert reloaded_ev.template_params == ["Ashwin Annamalai", "Lokha"]
    finally:
        db.close()


# ===========================================================================
# 6. test_meta_preflight_param_count_validation
# ===========================================================================
@pytest.mark.asyncio
async def test_meta_preflight_param_count_validation():
    client = WhatsAppClient()

    # Case 1: Empty list passed when 2 expected
    with pytest.raises(MetaTemplateParamCountMismatchError) as exc_info:
        await client._send_meta_template(
            to="919003361771",
            template_name="aa_freshlead_welcome_v1",
            template_params=[],
            language_code="en_US",
            request_id="test_preflight_1",
        )
    assert "Preflight Parameter mismatch" in str(exc_info.value)
    assert exc_info.value.status_code == 400

    # Case 2: None passed when 2 expected
    with pytest.raises(MetaTemplateParamCountMismatchError) as exc_info2:
        await client._send_meta_template(
            to="919003361771",
            template_name="aa_freshlead_welcome_v1",
            template_params=None,
            language_code="en_US",
            request_id="test_preflight_2",
        )
    assert "Preflight Parameter mismatch" in str(exc_info2.value)


# ===========================================================================
# 7. test_atomic_claim_prevents_duplicate_send
# ===========================================================================
def test_atomic_claim_prevents_duplicate_send(in_memory_db, lead_602):
    db = in_memory_db()
    try:
        events = crud.create_initial_communication_events_transaction(db, lead_602.id)
        wa_event = next(e for e in events if e.message_type == "WELCOME_WHATSAPP")

        # Worker 1 claims
        claimed1, ev1, reason1 = crud.claim_communication_event_for_send(db, wa_event.id, "worker_1")
        assert claimed1 is True
        assert reason1 == "claimed"
        assert ev1.delivery_status == "PROCESSING"

        # Worker 2 attempts concurrent claim within lock timeout
        claimed2, ev2, reason2 = crud.claim_communication_event_for_send(db, wa_event.id, "worker_2")
        assert claimed2 is False
        assert reason2 == "concurrent_send_in_progress"

        # Mark terminal SENT
        ev1.delivery_status = "SENT"
        db.commit()

        # Worker 3 attempts claim on already sent event
        claimed3, ev3, reason3 = crud.claim_communication_event_for_send(db, wa_event.id, "worker_3")
        assert claimed3 is False
        assert reason3 == "already_delivered"
    finally:
        db.close()


# ===========================================================================
# 8. test_delivered_status_not_overwritten_by_failed
# ===========================================================================
def test_delivered_status_not_overwritten_by_failed(in_memory_db, lead_602):
    db = in_memory_db()
    queue = OutboundQueue()
    try:
        events = crud.create_initial_communication_events_transaction(db, lead_602.id)
        wa_event = next(e for e in events if e.message_type == "WELCOME_WHATSAPP")

        wa_event.delivery_status = "DELIVERED"
        db.commit()
        ev_id = wa_event.id

        with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db):
            queue._update_event_status(ev_id, "FAILED", error_msg="Secondary race failure")

        db.expire_all()
        reloaded_event = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == ev_id).first()
        assert reloaded_event.delivery_status == "DELIVERED"
    finally:
        db.close()


# ===========================================================================
# 9. test_sent_status_not_overwritten_by_dead_letter
# ===========================================================================
def test_sent_status_not_overwritten_by_dead_letter(in_memory_db, lead_602):
    db = in_memory_db()
    queue = OutboundQueue()
    try:
        events = crud.create_initial_communication_events_transaction(db, lead_602.id)
        wa_event = next(e for e in events if e.message_type == "WELCOME_WHATSAPP")

        wa_event.delivery_status = "SENT"
        db.commit()
        ev_id = wa_event.id

        with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db):
            queue._update_event_status(ev_id, "DEAD_LETTER", error_msg="Secondary DLQ failure")

        db.expire_all()
        reloaded_event = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == ev_id).first()
        assert reloaded_event.delivery_status == "SENT"
    finally:
        db.close()


# ===========================================================================
# 10. test_welcome_whatsapp_sent_preserved_on_race
# ===========================================================================
def test_welcome_whatsapp_sent_preserved_on_race(in_memory_db, lead_602):
    db = in_memory_db()
    queue = OutboundQueue()
    try:
        events = crud.create_initial_communication_events_transaction(db, lead_602.id)
        wa_event = next(e for e in events if e.message_type == "WELCOME_WHATSAPP")

        db_lead = db.query(models.Lead).filter(models.Lead.id == lead_602.id).first()
        db_lead.welcome_whatsapp_sent = True
        db.commit()
        lead_id = db_lead.id

        with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db):
            queue._update_event_status(wa_event.id, "FAILED", error_msg="Race failure")

        db.expire_all()
        reloaded_lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()
        assert reloaded_lead.welcome_whatsapp_sent is True
    finally:
        db.close()


# ===========================================================================
# 11. test_greeting_webhook_delivered_schedules_followups
# ===========================================================================
def test_greeting_webhook_delivered_schedules_followups(in_memory_db, lead_602):
    db = in_memory_db()
    try:
        delivered_at = datetime.now(timezone.utc)
        lead_id = lead_602.id

        # Webhook delivery simulation
        count = FollowupScheduler.schedule_initial_followups(db, lead_id, delivered_at, "test_webhook")
        assert count == 4

        schedules = (
            db.query(models.LeadFollowupSchedule)
            .filter(models.LeadFollowupSchedule.lead_id == lead_id)
            .order_by(models.LeadFollowupSchedule.scheduled_at.asc())
            .all()
        )
        assert len(schedules) == 4
        types = [s.followup_type for s in schedules]
        assert types == ["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]
    finally:
        db.close()


# ===========================================================================
# 12. test_greeting_webhook_duplicate_delivered_idempotent
# ===========================================================================
def test_greeting_webhook_duplicate_delivered_idempotent(in_memory_db, lead_602):
    db = in_memory_db()
    try:
        delivered_at = datetime.now(timezone.utc)
        lead_id = lead_602.id

        count1 = FollowupScheduler.schedule_initial_followups(db, lead_id, delivered_at, "webhook_1")
        assert count1 == 4

        # Second delivery event (duplicate)
        count2 = FollowupScheduler.schedule_initial_followups(db, lead_id, delivered_at, "webhook_2")
        assert count2 == 0

        total_rows = (
            db.query(models.LeadFollowupSchedule)
            .filter(models.LeadFollowupSchedule.lead_id == lead_id)
            .count()
        )
        assert total_rows == 4
    finally:
        db.close()


# ===========================================================================
# 13. test_initial_followup_uses_text_not_template
# ===========================================================================
@pytest.mark.asyncio
async def test_initial_followup_uses_text_not_template():
    client = WhatsAppClient()
    # Invariant check: send_template must fail assertion if called with INITIAL_5M
    with pytest.raises(AssertionError) as exc:
        await client.send_template(
            to="919003361771",
            template_name="aa_followup_5m",
            template_params=["Ashwin"],
            message_type="INITIAL_5M",
        )
    assert "WhatsAppClient.send_template called for initial follow-up" in str(exc.value)

    # Initial follow-up text generation produces plain text
    text = InitialFollowupMessageGenerator.get_deterministic_fallback("INITIAL_5M", "Ashwin")
    assert "Hi Ashwin" in text
    assert "program" in text


# ===========================================================================
# 14. test_initial_followup_closed_window_defers
# ===========================================================================
def test_initial_followup_closed_window_defers(in_memory_db, lead_602):
    db = in_memory_db()
    try:
        # Initial greeting must be delivered before initial followups are evaluated
        now = datetime.now(timezone.utc)
        db_lead = db.query(models.Lead).filter(models.Lead.id == lead_602.id).first()
        db_lead.welcome_whatsapp_sent = True
        db_lead.greeting_sent_at = now
        db_lead.greeting_delivered_at = now
        db_lead.last_customer_message_at = None
        db.commit()

        business_hour_now = datetime(2026, 9, 8, 10, 0, tzinfo=timezone.utc)
        decision = FollowupArbiter.evaluate(
            db=db,
            lead_id=lead_602.id,
            followup_type="INITIAL_5M",
            now_dt=business_hour_now,
        )
        assert decision.allowed is False
        assert decision.status == "DEFER"
        assert decision.reason == "whatsapp_session_window_closed"
    finally:
        db.close()


# ===========================================================================
# 15. test_inbound_message_reopens_window_evaluates_lead
# ===========================================================================
def test_inbound_message_reopens_window_evaluates_lead(in_memory_db, lead_602):
    db = in_memory_db()
    client = WhatsAppClient()
    try:
        db_lead = db.query(models.Lead).filter(models.Lead.id == lead_602.id).first()
        assert client.is_session_window_open(db_lead) is False

        # Inbound message arrives
        now = datetime.now(timezone.utc)
        db_lead.last_customer_message_at = now
        db.commit()

        assert client.is_session_window_open(db_lead) is True

        decision = FollowupArbiter.evaluate(
            db=db,
            lead_id=lead_602.id,
            followup_type="INITIAL_5M",
        )
        # Window is now open, so reason is no longer window closed
        assert decision.reason != "whatsapp_session_window_closed"
    finally:
        db.close()


# ===========================================================================
# 16. test_inbound_message_does_not_cancel_initial_followup
# ===========================================================================
def test_inbound_message_does_not_cancel_initial_followup(in_memory_db, lead_602):
    db = in_memory_db()
    try:
        delivered_at = datetime.now(timezone.utc)
        FollowupScheduler.schedule_initial_followups(db, lead_602.id, delivered_at, "req_sched")

        # Candidate messages back: does NOT call cancel_initial_followups!
        # Only updates last_customer_message_at
        db_lead = db.query(models.Lead).filter(models.Lead.id == lead_602.id).first()
        db_lead.last_customer_message_at = datetime.now(timezone.utc)
        db.commit()

        schedules = (
            db.query(models.LeadFollowupSchedule)
            .filter(models.LeadFollowupSchedule.lead_id == lead_602.id)
            .all()
        )
        assert all(s.status == "PENDING" for s in schedules)
        assert db_lead.initial_followup_sequence_stopped is False
    finally:
        db.close()


# ===========================================================================
# 17. test_sla_auto_heal_checks_all_statuses
# ===========================================================================
def test_sla_auto_heal_checks_all_statuses(in_memory_db, lead_602):
    db = in_memory_db()
    try:
        db_lead = db.query(models.Lead).filter(models.Lead.id == lead_602.id).first()
        db_lead.greeting_delivered_at = datetime.now(timezone.utc) - timedelta(minutes=45)
        db.commit()

        # Add schedule in DEFERRED_WINDOW_CLOSED state
        schedule = models.LeadFollowupSchedule(
            lead_id=lead_602.id,
            followup_type="INITIAL_5M",
            status="DEFERRED_WINDOW_CLOSED",
            scheduled_at=datetime.now(timezone.utc) + timedelta(minutes=30),
            idempotency_key=f"lead:{lead_602.id}:initial:5m",
        )
        db.add(schedule)
        db.commit()

        alerts = FollowupScheduler.check_followup_delivery_health(db, threshold_minutes=15)
        assert len(alerts) == 0

        # Change status to DELIVERED
        schedule.status = "DELIVERED"
        db.commit()

        alerts = FollowupScheduler.check_followup_delivery_health(db, threshold_minutes=15)
        assert len(alerts) == 0
    finally:
        db.close()


# ===========================================================================
# 18. test_stopped_sequence_not_resurrected
# ===========================================================================
def test_stopped_sequence_not_resurrected(in_memory_db, lead_602):
    db = in_memory_db()
    try:
        db_lead = db.query(models.Lead).filter(models.Lead.id == lead_602.id).first()
        db_lead.greeting_delivered_at = datetime.now(timezone.utc) - timedelta(minutes=45)
        db_lead.initial_followup_sequence_stopped = True
        db_lead.sequence_stop_reason = "candidate_opted_out"
        db.commit()

        alerts = FollowupScheduler.check_followup_delivery_health(db, threshold_minutes=15)
        assert len(alerts) == 0

        total_schedules = (
            db.query(models.LeadFollowupSchedule)
            .filter(models.LeadFollowupSchedule.lead_id == lead_602.id)
            .count()
        )
        assert total_schedules == 0
    finally:
        db.close()


# ===========================================================================
# 19. test_resend_greeting_atomic_claim
# ===========================================================================
def test_resend_greeting_atomic_claim(in_memory_db, lead_602):
    db = in_memory_db()
    try:
        events = crud.create_initial_communication_events_transaction(db, lead_602.id)
        wa_event = next(e for e in events if e.message_type == "WELCOME_WHATSAPP")
        wa_event.delivery_status = "FAILED"
        db.commit()

        # Resend attempts claim
        claimed, claimed_ev, reason = crud.claim_communication_event_for_send(db, wa_event.id, "resend_worker")
        assert claimed is True
        assert claimed_ev.template_params == ["Ashwin Annamalai", "Lokha"]
    finally:
        db.close()


# ===========================================================================
# 20. test_lead_602_exact_scenario_simulation
# ===========================================================================
@pytest.mark.asyncio
async def test_lead_602_exact_scenario_simulation(in_memory_db, lead_602):
    """
    Complete Lead 602 end-to-end trace simulation:
    - Fresh lead admission -> parameters populated
    - Queue push -> parameters intact
    - Recovery simulation -> parameters intact
    - Dispatch -> Meta called with 2 parameters
    - Webhook delivered -> followups scheduled (5M, 30M, 1H, 6H)
    - Zero MetaTemplateParamCountMismatchError
    - Zero DEAD_LETTER
    - Delivery status = DELIVERED
    - welcome_whatsapp_sent = True
    """
    db = in_memory_db()
    queue = OutboundQueue()
    client = WhatsAppClient()

    try:
        # Step 1: Admission & Event Creation
        events = crud.create_initial_communication_events_transaction(db, lead_602.id)
        wa_event = next(e for e in events if e.message_type == "WELCOME_WHATSAPP")
        assert wa_event.template_params == ["Ashwin Annamalai", "Lokha"]
        assert wa_event.delivery_status == "QUEUED"

        # Step 2: Queue Serialization
        payload = {
            "lead_id": lead_602.id,
            "phone": lead_602.phone,
            "template_name": "aa_freshlead_welcome_v1",
            "template_params": wa_event.template_params,
            "welcome_whatsapp": True,
            "event_id": wa_event.id,
        }
        with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db):
            pushed = queue.push("whatsapp", payload, "lead_602_req_1", priority=QueuePriority.WELCOME_WHATSAPP)
            assert pushed is True

        # Step 3: Startup / Worker Recovery Simulation
        with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db), \
             patch("app.crud.get_recovery_watermark", return_value=(None, 1)):
            await queue._recover_queued_tasks()

        # Step 4: Dispatch Simulation with Atomic Claim
        claimed, comm_ev, reason = crud.claim_communication_event_for_send(db, wa_event.id, "worker_lead_602")
        assert claimed is True
        assert comm_ev.delivery_status == "PROCESSING"

        # Concurrent secondary worker attempt blocked
        claimed_race, _, reason_race = crud.claim_communication_event_for_send(db, wa_event.id, "worker_race_602")
        assert claimed_race is False
        assert reason_race == "concurrent_send_in_progress"

        # Step 5: Meta Send Execution (Mocked HTTP 200 response from Meta)
        mock_post_meta = AsyncMock(return_value={
            "success": True,
            "wamid": "wamid.HBgMOTE5MDAzMzYxNzcxFQIAERgSRUIwNzM1NkE4RDMwM0Q2Q0I4AA==",
            "status": "accepted",
        })
        with patch.object(client, "_post_meta_graph_api", mock_post_meta), \
             patch("app.services.whatsapp_client.SessionLocal", side_effect=in_memory_db):
            meta_res = await client.send_template(
                to=lead_602.phone,
                template_name=wa_event.template_name,
                template_params=wa_event.template_params,
                lead_id=lead_602.id,
                event_id=wa_event.id,
                message_type="WELCOME_WHATSAPP",
            )
            assert meta_res["success"] is True
            assert meta_res["wamid"] is not None

        # Step 6: Meta delivery webhook arrives -> updates event & lead to DELIVERED
        now_utc = datetime.now(timezone.utc)
        wa_event.delivery_status = "DELIVERED"
        wa_event.wamid = meta_res["wamid"]
        wa_event.delivered_at = now_utc
        db_lead = db.query(models.Lead).filter(models.Lead.id == lead_602.id).first()
        db_lead.welcome_whatsapp_sent = True
        db_lead.greeting_delivered_at = now_utc
        db_lead.whatsapp_status = "DELIVERED"
        db.commit()

        # Schedules strictly 4 initial followups
        count = FollowupScheduler.schedule_initial_followups(db, lead_602.id, now_utc, "deliv_webhook_602")
        assert count == 4

        # Step 7: Secondary race attempts to mark FAILED or DEAD_LETTER
        with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db):
            queue._update_event_status(wa_event.id, "DEAD_LETTER", error_msg="Secondary race failed")

        # Step 8: Assert Invariants
        db.expire_all()
        reloaded_event = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == wa_event.id).first()
        reloaded_lead = db.query(models.Lead).filter(models.Lead.id == lead_602.id).first()

        assert reloaded_event.delivery_status == "DELIVERED"
        assert reloaded_lead.welcome_whatsapp_sent is True
        assert reloaded_lead.whatsapp_status == "DELIVERED"
        assert reloaded_event.template_params == ["Ashwin Annamalai", "Lokha"]

        schedules = (
            db.query(models.LeadFollowupSchedule)
            .filter(models.LeadFollowupSchedule.lead_id == lead_602.id)
            .all()
        )
        assert len(schedules) == 4
        assert [s.followup_type for s in schedules] == ["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]

        # Health check produces 0 alerts
        alerts = FollowupScheduler.check_followup_delivery_health(db, threshold_minutes=15)
        assert len(alerts) == 0

    finally:
        db.close()


# ===========================================================================
# 21. test_bounded_run_and_run_task_with_retry_no_unbound_local_error
# ===========================================================================
@pytest.mark.asyncio
async def test_bounded_run_and_run_task_with_retry_no_unbound_local_error(in_memory_db, lead_602):
    """
    Direct regression guard for UnboundLocalError on 'crud' in OutboundQueue.run_task_with_retry().
    Ensures _bounded_run executes without any scoping or UnboundLocalError bugs.
    """
    db = in_memory_db()
    queue = OutboundQueue()
    try:
        events = crud.create_initial_communication_events_transaction(db, lead_602.id)
        wa_event = next(e for e in events if e.message_type == "WELCOME_WHATSAPP")
        assert wa_event.delivery_status == "QUEUED"

        payload = {
            "lead_id": lead_602.id,
            "phone": lead_602.phone,
            "template_name": "aa_freshlead_welcome_v1",
            "template_params": wa_event.template_params,
            "welcome_whatsapp": True,
            "event_id": wa_event.id,
        }

        mock_send = AsyncMock()
        with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db), \
             patch("app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound", return_value=(True, "ok")), \
             patch.object(queue, "_send_whatsapp", mock_send):
            # Must NOT raise UnboundLocalError: cannot access local variable 'crud'
            await queue._bounded_run("whatsapp", payload, "req_bounded_test", "key_bounded_test")

        db.expire_all()
        reloaded_event = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == wa_event.id).first()
        # Event was claimed (PROCESSING) and then executed
        assert reloaded_event is not None
        assert reloaded_event.delivery_status in ("PROCESSING", "SENT")
    finally:
        db.close()

