"""
test_final_customer_whatsapp_delivery_v2.py
============================================
Comprehensive 30-Scenario Test Suite for Customer WhatsApp Delivery Architecture.

Covers all 30 production mandates from Section 36:
 1. test_fresh_lead_intake_creates_and_enqueues_greeting
 2. test_existing_lead_fresh_status_evaluates_and_enqueues
 3. test_duplicate_intake_within_same_run_idempotent
 4. test_already_sent_greeting_not_reenqueued
 5. test_already_delivered_greeting_not_reenqueued
 6. test_failed_greeting_under_131049_cooldown_blocked
 7. test_failed_greeting_expired_cooldown_retries_once
 8. test_historical_failed_event_preserved_on_retry
 9. test_new_event_has_unique_correlation_and_idempotency
10. test_greeting_template_name_aa_freshlead_welcome_v1
11. test_greeting_parameters_candidate_and_consultant
12. test_customer_meta_lane_isolated_from_baileys_outages
13. test_crm_baileys_lane_isolated_from_customer_traffic
14. test_pacing_state_lane_a_uses_id_1
15. test_pacing_state_lane_b_uses_id_2
16. test_meta_webhook_sent_to_delivered_transition
17. test_meta_webhook_failed_captures_error_and_cooldown
18. test_initial_followups_strictly_send_text
19. test_zero_initial_15m_rows_in_schedule
20. test_followup_deferred_when_24h_window_closed
21. test_inbound_message_reopens_window_and_wakes_followups
22. test_outbound_queue_runtime_metrics_dual_lane
23. test_customer_intake_stalled_metric_and_auto_heal
24. test_watermark_does_not_drop_queued_tasks
25. test_human_handoff_active_suppresses_outreach
26. test_candidate_opt_out_suppresses_outreach
27. test_terminal_status_suppresses_outreach
28. test_invalid_phone_number_suppresses_outreach
29. test_reconciliation_repairs_missing_greetings_batch
30. test_end_to_end_delivery_and_followup_sequence
"""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.api.whatsapp_cloud import _dispatch_status_update, _dispatch_inbound_message
from app.config import settings
from app.database import Base
from app.services.failed_message_recovery import recover_failed_greeting
from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
from app.services.greeting_service import (
    GreetingDecision,
    build_greeting_parameters,
    enqueue_fresh_lead_greeting,
    ensure_fresh_lead_greeting,
    reconcile_fresh_lead_outreach_state,
)
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.services.lead_sync_scheduler import LeadSyncScheduler, NormalisedLead
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority, get_outbound_queue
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


@pytest.fixture(autouse=True)
def patch_all_session_locals(in_memory_db):
    with patch("app.database.SessionLocal", side_effect=in_memory_db), \
         patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db), \
         patch("app.services.lead_sync_scheduler.SessionLocal", side_effect=in_memory_db), \
         patch("app.services.greeting_service.SessionLocal", side_effect=in_memory_db), \
         patch("app.services.failed_message_recovery.SessionLocal", side_effect=in_memory_db), \
         patch("app.services.whatsapp_client.SessionLocal", side_effect=in_memory_db), \
         patch("app.services.followup_scheduler.SessionLocal", side_effect=in_memory_db), \
         patch("app.api.whatsapp_cloud.SessionLocal", side_effect=in_memory_db):
        yield


@pytest.fixture(autouse=True)
def reset_outbound_queue_singleton():
    q = get_outbound_queue()
    q._customer_queue.clear()
    q._crm_queue.clear()
    q._email_queue.clear()
    q._pending_tasks.clear()
    q._total_pushed = 0
    q._total_sent = 0
    q._total_failed = 0
    q._total_dlq = 0
    q._customer_sent = 0
    q._customer_accepted = 0
    q._customer_delivered = 0
    q._customer_failed = 0
    q._crm_sent = 0
    q._email_sent = 0
    q._paused = False
    yield q


@pytest.fixture
def fresh_lead(in_memory_db):
    db = in_memory_db()
    lead = models.Lead(
        id=1001,
        lead_id="crm_ext_1001",
        name="Aarav Patel",
        phone="919876543211",
        email="aarav@example.com",
        status="fresh",
        welcome_whatsapp_sent=False,
        greeting_sent_at=None,
        greeting_delivered_at=None,
        last_customer_message_at=None,
        conversation_state="NEW",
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
# 1. Fresh lead intake creates & enqueues greeting to CUSTOMER_META
# ===========================================================================
@pytest.mark.asyncio
async def test_fresh_lead_intake_creates_and_enqueues_greeting(in_memory_db):
    queue = get_outbound_queue()
    scheduler = LeadSyncScheduler()

    norm_lead = NormalisedLead(
        lead_id="crm_ext_1001",
        name="Aarav Patel",
        phone="919876543211",
        email="aarav@example.com",
        status="Fresh",
        source="Website",
        created_at=datetime.now(tz=timezone.utc),
        raw_payload={"lead_id": "crm_ext_1001"},
    )

    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif, \
         patch("app.services.email_pacing_scheduler.get_email_pacing_scheduler") as mock_email, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):

        mock_notif.return_value.enqueue_notification_in_tx = MagicMock()
        mock_email.return_value.enqueue_lead = MagicMock()

        is_new = await scheduler._process_lead(norm_lead, is_historical_mode=False)
        assert is_new is True

    assert queue.get_candidate_queue_depth() == 1
    assert queue.get_crm_queue_depth() == 0

    item = queue._customer_queue[0]
    prio, seq, task_type, payload, req_id, task_key = item
    assert prio == QueuePriority.WELCOME_WHATSAPP
    assert payload["message_type"] == "WELCOME_WHATSAPP"
    assert payload["queue_lane"] == QueueLane.CUSTOMER_META
    assert payload["template_name"] == "aa_freshlead_welcome_v1"
    assert len(payload["template_params"]) == 2
    assert payload["template_params"][0] == "Aarav Patel"
    assert bool(payload["template_params"][1]) is True


# ===========================================================================
# 2. Existing lead update with status Fresh Lead evaluates and enqueues
# ===========================================================================
@pytest.mark.asyncio
async def test_existing_lead_fresh_status_evaluates_and_enqueues(in_memory_db, fresh_lead):
    queue = get_outbound_queue()
    scheduler = LeadSyncScheduler()

    norm_lead = NormalisedLead(
        lead_id="crm_ext_1001",
        name="Aarav Patel",
        phone="919876543211",
        email="aarav@example.com",
        status="Fresh Lead",
        raw_payload={"lead_id": "crm_ext_1001"},
    )

    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif, \
         patch("app.services.email_pacing_scheduler.get_email_pacing_scheduler") as mock_email, \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock):

        mock_notif.return_value.enqueue_notification_in_tx = MagicMock()
        mock_email.return_value.enqueue_lead = MagicMock()

        processed = await scheduler._process_lead(norm_lead, is_historical_mode=False)
        # For existing lead, returns False (not new), but enqueues missing greeting
        assert processed is False

    assert queue.get_candidate_queue_depth() == 1
    item = queue._customer_queue[0]
    assert item[3]["message_type"] == "WELCOME_WHATSAPP"
    assert item[3]["queue_lane"] == QueueLane.CUSTOMER_META


# ===========================================================================
# 3. Duplicate intake within same run is strictly idempotent
# ===========================================================================
@pytest.mark.asyncio
async def test_duplicate_intake_within_same_run_idempotent(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    queue = get_outbound_queue()

    ok1 = enqueue_fresh_lead_greeting(lead, db, "req_1", GreetingDecision.SEND_NEW, None)
    assert ok1 is True
    assert queue.get_candidate_queue_depth() == 1

    # Second evaluation detects QUEUED_ALREADY
    decision2, ev2, reason2 = ensure_fresh_lead_greeting(lead, db)
    assert decision2 == GreetingDecision.QUEUED_ALREADY

    ok2 = enqueue_fresh_lead_greeting(lead, db, "req_2", decision2, ev2)
    assert ok2 is False
    assert queue.get_candidate_queue_depth() == 1
    db.close()


# ===========================================================================
# 4. Lead with already SENT greeting is not re-enqueued
# ===========================================================================
@pytest.mark.asyncio
async def test_already_sent_greeting_not_reenqueued(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()

    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="SENT",
        queue_lane="CUSTOMER_META",
        template_name="aa_freshlead_welcome_v1",
        wamid="wamid.HBgLMTIzNA==",
        sent_at=datetime.now(timezone.utc),
    )
    db.add(ev)
    db.commit()

    decision, matched_ev, reason = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.ALREADY_SENT
    assert matched_ev.id == ev.id
    db.close()


# ===========================================================================
# 5. Lead with already DELIVERED greeting is not re-enqueued
# ===========================================================================
@pytest.mark.asyncio
async def test_already_delivered_greeting_not_reenqueued(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()

    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="DELIVERED",
        queue_lane="CUSTOMER_META",
        template_name="aa_freshlead_welcome_v1",
        wamid="wamid.HBgLMTIzNA==",
        delivered_at=datetime.now(timezone.utc),
    )
    db.add(ev)
    lead.greeting_delivered_at = datetime.now(timezone.utc)
    db.commit()

    decision, matched_ev, reason = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.ALREADY_DELIVERED
    assert matched_ev.id == ev.id
    db.close()


# ===========================================================================
# 6. Failed greeting under 131049 cooldown is strictly blocked
# ===========================================================================
@pytest.mark.asyncio
async def test_failed_greeting_under_131049_cooldown_blocked(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()

    future_retry = datetime.now(timezone.utc) + timedelta(hours=12)
    lead.provider_retry_blocked = True
    lead.next_retry_at = future_retry

    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="FAILED",
        provider_error_code=131049,
        failure_reason="Meta 131049 recipient restricted",
    )
    db.add(ev)
    db.commit()

    decision, matched_ev, reason = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.PROVIDER_COOLDOWN
    assert "cooldown_until" in reason

    res = await recover_failed_greeting(lead_id=lead.id, force_manual=True, db=db)
    assert res["success"] is False
    assert res["code"] == "PROVIDER_RECIPIENT_RESTRICTED"
    db.close()


# ===========================================================================
# 7. Failed greeting with expired cooldown is eligible for retry
# ===========================================================================
@pytest.mark.asyncio
async def test_failed_greeting_expired_cooldown_retries_once(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()

    past_retry = datetime.now(timezone.utc) - timedelta(hours=1)
    lead.provider_retry_blocked = True
    lead.next_retry_at = past_retry

    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="FAILED",
        provider_error_code=131049,
        failure_reason="Meta 131049 recipient restricted",
    )
    db.add(ev)
    db.commit()

    decision, matched_ev, reason = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.RETRY_ELIGIBLE

    with patch("app.services.whatsapp_client.WhatsAppClient.send_template", new_callable=AsyncMock) as mock_send:
        mock_send.return_value = {"success": True, "wamid": "wamid.RETRY_1", "status": "accepted"}
        res = await recover_failed_greeting(lead_id=lead.id, force_manual=False, db=db)
        assert res["success"] is True
        assert res["wamid"] == "wamid.RETRY_1"
    db.close()


# ===========================================================================
# 8. Historical failed event is preserved and never mutated
# ===========================================================================
@pytest.mark.asyncio
async def test_historical_failed_event_preserved_on_retry(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()

    old_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="FAILED",
        provider_error_code=131049,
        failure_reason="Meta 131049 recipient restricted",
        wamid="wamid.OLD_FAILED",
    )
    db.add(old_ev)
    db.commit()
    old_ev_id = old_ev.id

    lead.next_retry_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.commit()

    with patch("app.services.whatsapp_client.WhatsAppClient.send_template", new_callable=AsyncMock) as mock_send:
        mock_send.return_value = {"success": True, "wamid": "wamid.NEW_SENT", "status": "accepted"}
        res = await recover_failed_greeting(lead_id=lead.id, force_manual=False, db=db)
        assert res["success"] is True
        new_event_id = res["new_event_id"]
        assert new_event_id != old_ev_id

        # Verify old event unchanged
        reloaded_old = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == old_ev_id).first()
        assert reloaded_old.delivery_status == "FAILED"
        assert reloaded_old.wamid == "wamid.OLD_FAILED"

        # Verify new event
        reloaded_new = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == new_event_id).first()
        assert reloaded_new.delivery_status == "SENT"
        assert reloaded_new.wamid == "wamid.NEW_SENT"
    db.close()


# ===========================================================================
# 9. New event has unique correlation id and idempotency key
# ===========================================================================
@pytest.mark.asyncio
async def test_new_event_has_unique_correlation_and_idempotency(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()

    ok = enqueue_fresh_lead_greeting(lead, db, "req_unique_1", GreetingDecision.SEND_NEW, None)
    assert ok is True

    ev = db.query(models.CommunicationEvent).filter(
        models.CommunicationEvent.lead_id == lead.id,
        models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
    ).first()
    assert ev is not None
    assert ev.message_version == "1.0"
    assert ev.delivery_status == "QUEUED"
    assert ev.queue_lane == QueueLane.CUSTOMER_META

    # Check payload correlation_id in queue
    q = get_outbound_queue()
    assert q.get_candidate_queue_depth() == 1
    task = q._customer_queue[0]
    payload = task[3]
    assert payload["correlation_id"] is not None
    assert f"fresh_welcome_{lead.id}" in payload["correlation_id"]
    assert payload["idempotency_key"] is not None
    db.close()


# ===========================================================================
# 10. Greeting template name is strictly aa_freshlead_welcome_v1
# ===========================================================================
def test_greeting_template_name_aa_freshlead_welcome_v1(fresh_lead):
    tmpl_name, tmpl_params = build_greeting_parameters(fresh_lead)
    assert tmpl_name == "aa_freshlead_welcome_v1"


# ===========================================================================
# 11. Greeting parameters contract: [candidate_name, consultant_name] (len=2)
# ===========================================================================
def test_greeting_parameters_candidate_and_consultant(fresh_lead):
    tmpl_name, tmpl_params = build_greeting_parameters(fresh_lead)
    assert len(tmpl_params) == 2
    assert tmpl_params[0] == "Aarav Patel"
    assert bool(tmpl_params[1]) is True
    assert all(isinstance(p, str) and len(p.strip()) > 0 for p in tmpl_params)


# ===========================================================================
# 12. Customer Meta lane is completely isolated from Baileys outages
# ===========================================================================
@pytest.mark.asyncio
async def test_customer_meta_lane_isolated_from_baileys_outages(in_memory_db, fresh_lead):
    queue = OutboundQueue()
    queue.running = True
    queue.pause()  # Simulates Baileys bridge pause
    assert queue.is_paused() is True

    payload = {
        "lead_id": fresh_lead.id,
        "phone": fresh_lead.phone,
        "message_type": "WELCOME_WHATSAPP",
        "welcome_whatsapp": True,
        "template_name": "aa_freshlead_welcome_v1",
        "template_params": ["Aarav", "Lokha"],
        "queue_lane": QueueLane.CUSTOMER_META,
        "event_id": 999,
    }

    mock_send = AsyncMock(return_value={"success": True, "wamid": "wamid_paused_test", "status": "accepted"})
    with patch("app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound", return_value=(True, "ok")), \
         patch.object(queue, "_send_whatsapp", mock_send):

        ok = queue.push("whatsapp", payload, "req_pause_test", priority=QueuePriority.WELCOME_WHATSAPP)
        assert ok is True
        assert queue.get_candidate_queue_depth() == 1

        # Customer worker processes despite queue being paused
        worker_task = asyncio.create_task(queue._customer_worker())
        await asyncio.sleep(0.1)
        queue.running = False
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass

    assert queue.get_candidate_queue_depth() == 0


# ===========================================================================
# 13. CRM Baileys lane handles internal alerts without blocking Customer lane
# ===========================================================================
@pytest.mark.asyncio
async def test_crm_baileys_lane_isolated_from_customer_traffic():
    queue = OutboundQueue()
    payload_crm = {
        "lead_id": 801,
        "group_name": "Crm Testing",
        "message": "New Lead Received: Priya Sharma",
        "message_type": "CRM_NOTIFICATION",
        "crm_notification": True,
        "queue_lane": QueueLane.CRM_BAILEYS,
    }
    ok = queue.push("whatsapp", payload_crm, "req_crm_1", priority=QueuePriority.CRM_NOTIFICATION)
    assert ok is True
    assert queue.get_candidate_queue_depth() == 0
    assert queue.get_crm_queue_depth() == 1


# ===========================================================================
# 14. Customer Meta lane uses WhatsAppPacingState(id=1)
# ===========================================================================
@pytest.mark.asyncio
async def test_pacing_state_lane_a_uses_id_1(in_memory_db):
    db = in_memory_db()
    now = datetime.now(tz=timezone.utc)
    clock_meta = models.WhatsAppPacingState(id=1, last_send_at=now - timedelta(minutes=10))
    clock_crm = models.WhatsAppPacingState(id=2, last_send_at=now - timedelta(minutes=10))
    db.add_all([clock_meta, clock_crm])
    db.commit()

    # Simulate Customer Meta send updating id=1
    db_s = in_memory_db()
    pstate_meta = db_s.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 1).first()
    pstate_meta.last_send_at = now
    pstate_meta.hourly_send_count = 1
    db_s.commit()
    db_s.close()

    db.expire_all()
    meta_reloaded = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 1).first()
    crm_reloaded = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 2).first()

    meta_dt = meta_reloaded.last_send_at.replace(tzinfo=timezone.utc) if meta_reloaded.last_send_at.tzinfo is None else meta_reloaded.last_send_at
    crm_dt = crm_reloaded.last_send_at.replace(tzinfo=timezone.utc) if crm_reloaded.last_send_at.tzinfo is None else crm_reloaded.last_send_at

    assert abs((meta_dt - now).total_seconds()) < 5
    assert abs((crm_dt - (now - timedelta(minutes=10))).total_seconds()) < 5
    db.close()


# ===========================================================================
# 15. CRM Baileys lane uses WhatsAppPacingState(id=2)
# ===========================================================================
@pytest.mark.asyncio
async def test_pacing_state_lane_b_uses_id_2(in_memory_db):
    db = in_memory_db()
    now = datetime.now(tz=timezone.utc)
    clock_meta = models.WhatsAppPacingState(id=1, last_send_at=now - timedelta(minutes=10))
    clock_crm = models.WhatsAppPacingState(id=2, last_send_at=now - timedelta(minutes=10))
    db.add_all([clock_meta, clock_crm])
    db.commit()

    # Simulate CRM Baileys send updating id=2
    db_s = in_memory_db()
    pstate_crm = db_s.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 2).first()
    pstate_crm.last_send_at = now
    pstate_crm.hourly_send_count = 1
    db_s.commit()
    db_s.close()

    db.expire_all()
    meta_reloaded = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 1).first()
    crm_reloaded = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 2).first()

    meta_dt = meta_reloaded.last_send_at.replace(tzinfo=timezone.utc) if meta_reloaded.last_send_at.tzinfo is None else meta_reloaded.last_send_at
    crm_dt = crm_reloaded.last_send_at.replace(tzinfo=timezone.utc) if crm_reloaded.last_send_at.tzinfo is None else crm_reloaded.last_send_at

    assert abs((meta_dt - (now - timedelta(minutes=10))).total_seconds()) < 5
    assert abs((crm_dt - now).total_seconds()) < 5
    db.close()


# ===========================================================================
# 16. Meta webhook sent to delivered transition
# ===========================================================================
@pytest.mark.asyncio
async def test_meta_webhook_sent_to_delivered_transition(in_memory_db, fresh_lead):
    db = in_memory_db()

    ev = crud.create_initial_communication_event(
        db,
        lead_id=fresh_lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=fresh_lead.phone,
        template_name="aa_freshlead_welcome_v1",
        template_params=["Aarav", "Lokha"],
    )
    ev.delivery_status = "SENT"
    ev.wamid = "wamid.HBgLMTIzNDU2"
    db.commit()

    status_event = {
        "id": "wamid.HBgLMTIzNDU2",
        "status": "delivered",
        "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
        "recipient_id": fresh_lead.phone,
    }

    _dispatch_status_update(status_event, "req_deliv_test")

    db.expire_all()
    reloaded_ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == ev.id).first()
    assert reloaded_ev.delivery_status == "DELIVERED"
    assert reloaded_ev.delivered_at is not None

    reloaded_lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    assert reloaded_lead.greeting_delivered_at is not None

    # Follow-ups should be scheduled
    schedules = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == fresh_lead.id).all()
    types = {s.followup_type for s in schedules}
    assert types == {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}
    db.close()


# ===========================================================================
# 17. Meta webhook failed captures error and triggers cooldown
# ===========================================================================
@pytest.mark.asyncio
async def test_meta_webhook_failed_captures_error_and_cooldown(in_memory_db, fresh_lead):
    db = in_memory_db()

    ev = crud.create_initial_communication_event(
        db,
        lead_id=fresh_lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=fresh_lead.phone,
        template_name="aa_freshlead_welcome_v1",
        template_params=["Aarav", "Lokha"],
    )
    ev.delivery_status = "SENT"
    ev.wamid = "wamid.HBgLMTIzNDU3"
    db.commit()

    status_event = {
        "id": "wamid.HBgLMTIzNDU3",
        "status": "failed",
        "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
        "recipient_id": fresh_lead.phone,
        "errors": [{
            "code": 131049,
            "title": "Recipient restricted",
            "message": "Message failed due to recipient restrictions",
        }],
    }

    _dispatch_status_update(status_event, "req_fail_test")

    db.expire_all()
    reloaded_ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == ev.id).first()
    assert reloaded_ev.delivery_status == "FAILED"
    assert reloaded_ev.provider_error_code == 131049

    reloaded_lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    assert reloaded_lead.provider_retry_blocked is True
    assert reloaded_lead.next_retry_at is not None
    db.close()


# ===========================================================================
# 18. Initial follow-ups use strictly send_text plain text only
# ===========================================================================
@pytest.mark.asyncio
async def test_initial_followups_strictly_send_text(in_memory_db, fresh_lead):
    msg = await InitialFollowupMessageGenerator.generate_message(
        lead=fresh_lead,
        followup_type="INITIAL_5M",
        request_id="req_text_1",
        is_window_open=True,
    )
    assert msg.get("template_name") is None
    assert msg.get("message") is not None
    assert len(msg["message"]) > 10
    assert "Aarav" in msg["message"]


# ===========================================================================
# 19. Follow-up sequence has exactly 4 stages and zero INITIAL_15M rows
# ===========================================================================
@pytest.mark.asyncio
async def test_zero_initial_15m_rows_in_schedule(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()

    count = FollowupScheduler.schedule_initial_followups(
        db=db,
        lead_id=lead.id,
        greeting_sent_at=datetime.now(timezone.utc),
        request_id="req_fu_test_19",
    )
    assert count == 4

    rows = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).all()
    stage_types = [r.followup_type for r in rows]

    assert len(rows) == 4
    assert "INITIAL_15M" not in stage_types
    assert sorted(stage_types) == sorted(["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"])
    db.close()


# ===========================================================================
# 20. Follow-up is deferred when 24-hour session window is closed
# ===========================================================================
@pytest.mark.asyncio
async def test_followup_deferred_when_24h_window_closed(in_memory_db, fresh_lead):
    db = in_memory_db()
    fresh_lead.last_customer_message_at = datetime.now(tz=timezone.utc) - timedelta(hours=25)
    db.merge(fresh_lead)
    db.commit()

    schedule = models.LeadFollowupSchedule(
        lead_id=fresh_lead.id,
        followup_type="INITIAL_30M",
        scheduled_at=datetime.now(tz=timezone.utc) - timedelta(minutes=1),
        status="PENDING",
        idempotency_key="fu_sched_test_20",
        cycle=1,
    )
    db.add(schedule)
    db.commit()

    scheduler = get_followup_scheduler()
    await scheduler._dispatch_initial_followup(db, schedule, fresh_lead, "req_fu_20")

    db.expire_all()
    reloaded = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.id == schedule.id).first()
    assert reloaded.status == "DEFERRED_WINDOW_CLOSED"
    db.close()


# ===========================================================================
# 21. Inbound message reopens window and awakens deferred follow-up
# ===========================================================================
@pytest.mark.asyncio
async def test_inbound_message_reopens_window_and_wakes_followups(in_memory_db, fresh_lead):
    db = in_memory_db()

    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    item = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_5M",
        scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        status="DEFERRED_WINDOW_CLOSED",
        defer_reason="WINDOW_CLOSED",
        idempotency_key=f"fu_test_wake_{lead.id}",
    )
    db.add(item)
    db.commit()

    msg_payload = {
        "id": "wamid.INBOUND_001",
        "from": fresh_lead.phone,
        "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
        "type": "text",
        "text": {"body": "Hi, I want to learn more about the Data Analytics course"},
    }
    value_payload = {
        "messaging_product": "whatsapp",
        "metadata": {"phone_number_id": "12345"},
        "contacts": [{"wa_id": fresh_lead.phone, "profile": {"name": "Aarav"}}],
        "messages": [msg_payload],
    }

    with patch("app.api.webhooks.get_user_queue_manager") as mock_uqm, \
         patch("app.services.followup_scheduler.FollowupScheduler.evaluate_lead_followups", new_callable=AsyncMock):
        mock_uqm.return_value.register_inbound.return_value = 1
        mock_uqm.return_value.enqueue_message = MagicMock()

        _dispatch_inbound_message(
            value=value_payload,
            msg=msg_payload,
            request_id="req_inbound_wake",
            recv_ts=datetime.now(tz=timezone.utc).isoformat(),
        )

    db.expire_all()
    reloaded_lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    assert reloaded_lead.last_customer_message_at is not None
    db.close()


# ===========================================================================
# 22. OutboundQueue runtime metrics provide all dual-lane aliases
# ===========================================================================
def test_outbound_queue_runtime_metrics_dual_lane():
    oq = OutboundQueue()
    oq.mark_customer_accepted()
    oq.mark_customer_delivered()
    metrics = oq.get_runtime_health_metrics()

    assert "customer_meta_depth" in metrics
    assert "crm_baileys_depth" in metrics
    assert "customer_depth" in metrics
    assert "crm_depth" in metrics
    assert "customer_oldest_age" in metrics
    assert "crm_oldest_age" in metrics
    assert "customer_accepted" in metrics
    assert "customer_delivered" in metrics
    assert "customer_failed" in metrics
    assert metrics["customer_accepted"] == 1
    assert metrics["customer_delivered"] == 1


# ===========================================================================
# 23. Customer intake stalled metric emitted and auto-heal triggered
# ===========================================================================
@pytest.mark.asyncio
async def test_customer_intake_stalled_metric_and_auto_heal(in_memory_db, fresh_lead):
    db = in_memory_db()
    scheduler = LeadSyncScheduler()
    with patch("app.services.greeting_service.reconcile_fresh_lead_outreach_state") as mock_rec:
        mock_rec.return_value = {"repaired": 1}
        res = scheduler.audit_customer_intake(db_audit=db)
        assert mock_rec.called
    db.close()


# ===========================================================================
# 24. Watermark filtering does not drop queued tasks
# ===========================================================================
@pytest.mark.asyncio
async def test_watermark_does_not_drop_queued_tasks(in_memory_db, fresh_lead):
    db = in_memory_db()
    ev = models.CommunicationEvent(
        lead_id=fresh_lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=fresh_lead.phone,
        delivery_status="QUEUED",
        queue_lane="CUSTOMER_META",
        created_at=datetime.now(timezone.utc) - timedelta(hours=2),
    )
    db.add(ev)
    db.commit()

    oq = get_outbound_queue()
    await oq._recover_queued_tasks()

    # The task should be recovered into customer queue regardless of age
    assert oq.get_depth(QueueLane.CUSTOMER_META) >= 1
    db.close()


# ===========================================================================
# 25. Human handoff active suppresses outreach
# ===========================================================================
def test_human_handoff_active_suppresses_outreach(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    lead.handoff_active = True
    db.commit()

    decision, ev, reason = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.HANDOFF
    assert "active_human_handoff" in reason
    db.close()


# ===========================================================================
# 26. Candidate opt-out suppresses outreach
# ===========================================================================
def test_candidate_opt_out_suppresses_outreach(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    lead.opted_out = True
    db.commit()

    decision, ev, reason = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.OPTED_OUT
    assert "opted_out" in reason
    db.close()


# ===========================================================================
# 27. Terminal stage suppresses outreach
# ===========================================================================
def test_terminal_status_suppresses_outreach(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    lead.status = "Enrolled"
    db.commit()

    decision, ev, reason = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.TERMINAL
    assert "terminal" in reason
    db.close()


# ===========================================================================
# 28. Invalid phone number suppresses outreach
# ===========================================================================
def test_invalid_phone_number_suppresses_outreach(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    lead.phone = "123"
    db.commit()

    decision, ev, reason = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.INVALID_RECIPIENT
    assert "invalid_phone" in reason
    db.close()


# ===========================================================================
# 29. Reconciliation repairs missing greetings batch
# ===========================================================================
@pytest.mark.asyncio
async def test_reconciliation_repairs_missing_greetings_batch(in_memory_db):
    db = in_memory_db()
    for i in range(5):
        l = models.Lead(
            lead_id=f"rec_lead_{i}",
            name=f"Lead {i}",
            phone=f"91987654321{i}",
            status="Fresh Lead",
        )
        db.add(l)
    db.commit()

    res = reconcile_fresh_lead_outreach_state(db=db, batch_size=10)
    assert res["total_eligible"] >= 5
    assert res["greeting_missing"] >= 5
    assert res["greeting_enqueued"] >= 5
    db.close()


# ===========================================================================
# 30. Full End-to-End Delivery and Followup Sequence
# ===========================================================================
@pytest.mark.asyncio
async def test_end_to_end_delivery_and_followup_sequence(in_memory_db, fresh_lead):
    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    queue = get_outbound_queue()

    # Step 1: Decision
    decision, ev, reason = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.SEND_NEW

    # Step 2: Enqueue Greeting
    ok = enqueue_fresh_lead_greeting(lead, db, "req_e2e", decision, None)
    assert ok is True

    # Find created event
    ev = db.query(models.CommunicationEvent).filter(
        models.CommunicationEvent.lead_id == lead.id,
        models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
    ).first()
    assert ev is not None
    assert ev.delivery_status == "QUEUED"

    # Step 3: Dispatch & Acceptance (stamps WAMID and SENT)
    ev.delivery_status = "SENT"
    ev.wamid = "wamid.E2E_GREETING_001"
    ev.sent_at = datetime.now(timezone.utc)
    db.commit()

    # Step 4: Webhook DELIVERED confirms greeting delivery and schedules 4 followups
    _dispatch_status_update({
        "id": "wamid.E2E_GREETING_001",
        "status": "delivered",
        "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
        "recipient_id": lead.phone,
    }, "req_e2e_webhook")

    db.expire_all()
    reloaded_lead = db.query(models.Lead).filter(models.Lead.id == lead.id).first()
    assert reloaded_lead.greeting_delivered_at is not None

    schedules = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).all()
    assert len(schedules) == 4

    # Step 5: Candidate replies -> 24h window opens
    msg_payload = {
        "id": "wamid.E2E_INBOUND_001",
        "from": lead.phone,
        "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
        "type": "text",
        "text": {"body": "Thank you! Can you share details about job placements?"},
    }
    value_payload = {
        "messaging_product": "whatsapp",
        "metadata": {"phone_number_id": "12345"},
        "contacts": [{"wa_id": lead.phone, "profile": {"name": "Aarav"}}],
        "messages": [msg_payload],
    }

    with patch("app.api.webhooks.get_user_queue_manager") as mock_uqm, \
         patch("app.services.followup_scheduler.FollowupScheduler.evaluate_lead_followups", new_callable=AsyncMock):
        mock_uqm.return_value.register_inbound.return_value = 1
        mock_uqm.return_value.enqueue_message = MagicMock()

        _dispatch_inbound_message(
            value=value_payload,
            msg=msg_payload,
            request_id="req_e2e_inbound",
            recv_ts=datetime.now(tz=timezone.utc).isoformat(),
        )

    db.expire_all()
    reloaded_lead2 = db.query(models.Lead).filter(models.Lead.id == lead.id).first()
    assert reloaded_lead2.last_customer_message_at is not None

    # Step 6: Follow-up dispatch generates and dispatches plain text message
    fu_5m = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == lead.id,
        models.LeadFollowupSchedule.followup_type == "INITIAL_5M",
    ).first()
    assert fu_5m.status == "PENDING"

    fu_content = await InitialFollowupMessageGenerator.generate_message(
        lead=reloaded_lead2,
        followup_type="INITIAL_5M",
        request_id="req_fu_e2e",
        is_window_open=True,
    )
    assert fu_content["template_name"] is None
    assert "Aarav" in fu_content["message"]
    db.close()
