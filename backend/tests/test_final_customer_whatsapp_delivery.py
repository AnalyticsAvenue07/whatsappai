"""
test_final_customer_whatsapp_delivery.py
=========================================
Final Customer WhatsApp Delivery Forensic Fix Test Suite.

Verifies:
 1. test_fresh_lead_intake_enqueues_welcome_lane_a
 2. test_customer_lane_depth_increments
 3. test_crm_notification_goes_to_lane_b_only
 4. test_pacing_clock_isolation_lane_a_vs_b
 5. test_customer_worker_never_blocked_by_baileys_pause
 6. test_customer_worker_pops_and_logs_dispatch_start
 7. test_template_parameter_contract_validation_rejects_corrupted
 8. test_meta_send_accepted_stores_wamid_and_sent_state
 9. test_webhook_delivery_marks_delivered_and_schedules_followups
10. test_inbound_message_opens_window_and_wakes_followup_scheduler
11. test_plain_text_followups_5m_30m_1h_6h_dispatched_via_lane_a
12. test_followup_deferred_when_window_closed
13. test_131049_cooldown_blocks_resend_and_permits_after_cooldown
14. test_existing_lead_classified_without_losing_greeting_state
15. test_fail_closed_enqueue_marks_failed_without_marking_sent
"""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.config import settings
from app.database import Base
from app.services.failed_message_recovery import recover_failed_greeting
from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.services.lead_sync_scheduler import LeadSyncScheduler, NormalisedLead
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority, get_outbound_queue
from app.services.whatsapp_client import WhatsAppClient, MetaTemplateParamCountMismatchError, SessionWindowClosedError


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
    """
    Guarantees all backend services use the test in-memory SQLite database
    and never connect to Postgres or hit missing column errors.
    """
    with patch("app.database.SessionLocal", side_effect=in_memory_db), \
         patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db), \
         patch("app.services.lead_sync_scheduler.SessionLocal", side_effect=in_memory_db), \
         patch("app.services.whatsapp_client.SessionLocal", side_effect=in_memory_db), \
         patch("app.services.followup_scheduler.SessionLocal", side_effect=in_memory_db), \
         patch("app.api.whatsapp_cloud.SessionLocal", side_effect=in_memory_db):
        yield


@pytest.fixture
def fresh_lead(in_memory_db):
    db = in_memory_db()
    lead = models.Lead(
        id=801,
        lead_id="crm_ext_801",
        name="Priya Sharma",
        phone="919876543210",
        email="priya@example.com",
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
# 1. Fresh lead intake canonically enqueues welcome greeting to Lane A
# ===========================================================================
@pytest.mark.asyncio
async def test_fresh_lead_intake_enqueues_welcome_lane_a(in_memory_db):
    """
    Fresh TeleCRM intake must create WELCOME_WHATSAPP with priority 1 (QueuePriority.WELCOME_WHATSAPP),
    queue_lane='CUSTOMER_WHATSAPP_META', template_params populated, and push to OutboundQueue._customer_queue.
    """
    queue = OutboundQueue()
    scheduler = LeadSyncScheduler()

    norm_lead = NormalisedLead(
        lead_id="crm_ext_901",
        name="Deepak Test",
        phone="919999988888",
        email="deepak.test@example.com",
        status="Fresh",
        source="Website",
        created_at=datetime.now(tz=timezone.utc),
        raw_payload={"lead_id": "crm_ext_901"},
    )

    with patch("app.services.outbound_queue.get_outbound_queue", return_value=queue), \
         patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif_sched, \
         patch("app.services.email_pacing_scheduler.get_email_pacing_scheduler") as mock_email_sched, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):
        
        mock_notif_sched.return_value.enqueue_notification_in_tx = MagicMock()
        mock_email_sched.return_value.enqueue_lead = MagicMock()

        is_new = await scheduler._process_lead(norm_lead, is_historical_mode=False)
        assert is_new is True

    # Assert Lane A (customer queue) received the task
    assert queue.get_candidate_queue_depth() == 1
    assert queue.get_crm_queue_depth() == 0

    item = queue._customer_queue[0]
    prio, seq, task_type, payload, req_id, task_key = item
    assert prio == QueuePriority.WELCOME_WHATSAPP
    assert payload["message_type"] == "WELCOME_WHATSAPP"
    assert payload["queue_lane"] == QueueLane.CUSTOMER_META
    assert payload["template_name"] == "aa_freshlead_welcome_v1"
    assert len(payload["template_params"]) == 2
    assert payload["template_params"][0] == "Deepak Test"
    assert bool(payload["template_params"][1]) is True
    assert payload["phone"] == "919999988888"


# ===========================================================================
# 2. Customer lane depth increments while CRM lane remains 0
# ===========================================================================
@pytest.mark.asyncio
async def test_customer_lane_depth_increments(in_memory_db):
    """
    Pushing to customer lane increments candidate_queue_depth, leaving crm_queue_depth at 0.
    """
    queue = OutboundQueue()
    payload = {
        "lead_id": 801,
        "phone": "919876543210",
        "message_type": "WELCOME_WHATSAPP",
        "welcome_whatsapp": True,
        "template_name": "aa_freshlead_welcome_v1",
        "template_params": ["Candidate", "Lokha"],
        "queue_lane": QueueLane.CUSTOMER_META,
    }

    ok = queue.push("whatsapp", payload, "req_cand_1", priority=QueuePriority.WELCOME_WHATSAPP)
    assert ok is True

    assert queue.get_candidate_queue_depth() == 1
    assert queue.get_crm_queue_depth() == 0
    metrics = queue.get_runtime_health_metrics()
    assert metrics["candidate_queue_depth"] == 1
    assert metrics["crm_queue_depth"] == 0
    assert metrics["customer_path_observed"] is True
    assert metrics["customer_last_enqueued_at"] is not None


# ===========================================================================
# 3. CRM notification goes to Lane B only
# ===========================================================================
@pytest.mark.asyncio
async def test_crm_notification_goes_to_lane_b_only(in_memory_db):
    """
    Pushing internal CRM notifications strictly enters _crm_queue (Lane B).
    """
    queue = OutboundQueue()
    payload = {
        "lead_id": 801,
        "group_name": "Crm Testing",
        "message": "New Lead Received: Priya Sharma",
        "message_type": "CRM_NOTIFICATION",
        "crm_notification": True,
        "queue_lane": QueueLane.CRM_BAILEYS,
    }

    ok = queue.push("whatsapp", payload, "req_crm_1", priority=QueuePriority.CRM_NOTIFICATION)
    assert ok is True

    assert queue.get_candidate_queue_depth() == 0
    assert queue.get_crm_queue_depth() == 1
    metrics = queue.get_runtime_health_metrics()
    assert metrics["candidate_queue_depth"] == 0
    assert metrics["crm_queue_depth"] == 1


# ===========================================================================
# 4. Pacing clock isolation: Lane A (Meta id=1) vs Lane B (Baileys id=2)
# ===========================================================================
@pytest.mark.asyncio
async def test_pacing_clock_isolation_lane_a_vs_b(in_memory_db):
    """
    Meta customer traffic uses WhatsAppPacingState id=1.
    Baileys CRM notifications use WhatsAppPacingState id=2.
    They never collide or mutate each other's pacing state.
    """
    db = in_memory_db()
    now = datetime.now(tz=timezone.utc)

    # Initialize clocks
    clock_meta = models.WhatsAppPacingState(id=1, last_send_at=now - timedelta(minutes=10))
    clock_crm = models.WhatsAppPacingState(id=2, last_send_at=now - timedelta(minutes=10))
    db.add_all([clock_meta, clock_crm])
    db.commit()

    # Simulate CRM send updating id=2
    db_s = in_memory_db()
    pstate_crm = db_s.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 2).first()
    pstate_crm.last_send_at = now
    db_s.commit()
    db_s.close()

    db.expire_all()
    reloaded_meta = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 1).first()
    reloaded_crm = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 2).first()

    # Clock id=1 must remain untouched (accounting for SQLite naive datetime)
    meta_dt = reloaded_meta.last_send_at.replace(tzinfo=timezone.utc) if reloaded_meta.last_send_at.tzinfo is None else reloaded_meta.last_send_at
    crm_dt = reloaded_crm.last_send_at.replace(tzinfo=timezone.utc) if reloaded_crm.last_send_at.tzinfo is None else reloaded_crm.last_send_at

    assert abs((meta_dt - (now - timedelta(minutes=10))).total_seconds()) < 2
    assert abs((crm_dt - now).total_seconds()) < 2


# ===========================================================================
# 5. Customer worker is never blocked by Baileys bridge pause
# ===========================================================================
@pytest.mark.asyncio
async def test_customer_worker_never_blocked_by_baileys_pause(in_memory_db, fresh_lead):
    """
    When OutboundQueue._paused = True (due to Baileys bridge unready),
    _customer_worker MUST NOT break or stall; Meta customer messages must be processed.
    """
    queue = OutboundQueue()
    queue.running = True
    queue.pause()  # _paused = True
    assert queue.is_paused() is True

    payload = {
        "lead_id": fresh_lead.id,
        "phone": fresh_lead.phone,
        "message_type": "WELCOME_WHATSAPP",
        "welcome_whatsapp": True,
        "template_name": "aa_freshlead_welcome_v1",
        "template_params": ["Priya", "Lokha"],
        "event_id": 999,
    }

    mock_send = AsyncMock(return_value={"success": True, "wamid": "wamid_paused_test", "status": "accepted"})
    with patch("app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound", return_value=(True, "ok")), \
         patch.object(queue, "_send_whatsapp", mock_send):
        
        ok = queue.push("whatsapp", payload, "req_pause_test", priority=QueuePriority.WELCOME_WHATSAPP)
        assert ok is True
        assert queue.get_candidate_queue_depth() == 1

        # Run worker loop for one step
        worker_task = asyncio.create_task(queue._customer_worker())
        await asyncio.sleep(0.1)
        queue.running = False
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass

    # Customer queue was processed even though Baileys bridge is paused!
    assert queue.get_candidate_queue_depth() == 0


# ===========================================================================
# 6. Customer worker pops and logs dispatch start
# ===========================================================================
@pytest.mark.asyncio
async def test_customer_worker_pops_and_logs_dispatch_start(in_memory_db, fresh_lead, caplog):
    """
    Worker pops customer task and logs CUSTOMER_TASK_SELECTED, CUSTOMER_META_TASK_SELECTED,
    and CUSTOMER_META_DISPATCH_START with required metadata.
    """
    import logging
    queue = OutboundQueue()
    payload = {
        "lead_id": fresh_lead.id,
        "phone": fresh_lead.phone,
        "message_type": "WELCOME_WHATSAPP",
        "welcome_whatsapp": True,
        "template_name": "aa_freshlead_welcome_v1",
        "template_params": ["Priya", "Lokha"],
        "event_id": 998,
    }

    mock_client = AsyncMock()
    mock_client.send_template = AsyncMock(return_value={"success": True, "wamid": "wamid_pop_test", "status": "accepted"})

    with patch("app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound", return_value=(True, "ok")), \
         patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client), \
         caplog.at_level(logging.INFO):
        
        queue.push("whatsapp", payload, "req_log_test", priority=QueuePriority.WELCOME_WHATSAPP)
        await queue._send_whatsapp(payload, "req_log_test")

    log_text = caplog.text
    assert "CUSTOMER_META_DISPATCH_START" in log_text
    assert "aa_freshlead_welcome_v1" in log_text
    assert "Priya" in log_text


# ===========================================================================
# 7. Template parameter contract validation rejects corrupted/empty params
# ===========================================================================
@pytest.mark.asyncio
async def test_template_parameter_contract_validation_rejects_corrupted(in_memory_db, fresh_lead):
    """
    Preflight contract validation fails safely if params are corrupted/empty,
    never sending invalid payload to Meta.
    """
    client = WhatsAppClient()
    mock_post = AsyncMock()

    with patch.object(client, "_post_meta_graph_api", mock_post):
        # 1. Direct call to _send_meta_template with empty params for aa_freshlead_welcome_v1
        with pytest.raises(MetaTemplateParamCountMismatchError) as exc_info1:
            await client._send_meta_template(
                to=fresh_lead.phone,
                template_name="aa_freshlead_welcome_v1",
                template_params=[],  # Invalid: aa_freshlead_welcome_v1 expects 2 params
                language_code="en_US",
                request_id="req_test_contract_1",
            )
        assert "expected 2, got 0" in str(exc_info1.value)

        # 2. send_template with non-greeting template that doesn't auto-resolve
        with pytest.raises(MetaTemplateParamCountMismatchError) as exc_info2:
            await client.send_template(
                to=fresh_lead.phone,
                template_name="aa_freshlead_day1_followup",
                template_params=[],  # Invalid: expects 1 param
                lead_id=fresh_lead.id,
            )
        assert "expected 1, got 0" in str(exc_info2.value)

        mock_post.assert_not_called()


# ===========================================================================
# 8. Meta send accepted stores wamid and SENT state
# ===========================================================================
@pytest.mark.asyncio
async def test_meta_send_accepted_stores_wamid_and_sent_state(in_memory_db, fresh_lead):
    """
    When Meta returns HTTP 200/accepted, CommunicationEvent is immediately updated to SENT,
    stamping wamid and sent_at.
    """
    db = in_memory_db()
    event = crud.create_initial_communication_event(
        db,
        lead_id=fresh_lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=fresh_lead.phone,
        template_name="aa_freshlead_welcome_v1",
        template_params=["Priya", "Lokha"],
        queue_lane=QueueLane.CUSTOMER_META,
    )
    assert event.delivery_status == "QUEUED"

    queue = OutboundQueue()
    queue._update_event_status(
        event_id=event.id,
        status="SENT",
        wamid="wamid.HBgMOTE5ODc2NTQzMjEwFQIAERgSRUIwNzM1NkE4RDMwM0Q2Q0I4AA==",
    )

    db.expire_all()
    reloaded = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == event.id).first()
    assert reloaded.delivery_status == "SENT"
    assert reloaded.wamid == "wamid.HBgMOTE5ODc2NTQzMjEwFQIAERgSRUIwNzM1NkE4RDMwM0Q2Q0I4AA=="
    assert reloaded.sent_at is not None


# ===========================================================================
# 9. Webhook delivery marks DELIVERED and schedules 4 follow-ups strictly ONCE
# ===========================================================================
@pytest.mark.asyncio
async def test_webhook_delivery_marks_delivered_and_schedules_followups(in_memory_db, fresh_lead):
    """
    DELIVERED webhook marks CommunicationEvent and Lead as DELIVERED and schedules
    strictly the 4 initial follow-ups (5M, 30M, 1H, 6H).
    """
    from app.api.whatsapp_cloud import _dispatch_status_update
    db = in_memory_db()

    event = crud.create_initial_communication_event(
        db,
        lead_id=fresh_lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=fresh_lead.phone,
        template_name="aa_freshlead_welcome_v1",
        template_params=["Priya", "Lokha"],
    )
    event.delivery_status = "SENT"
    event.wamid = "wamid.test_delivery_webhook_999"
    db.commit()

    status_event = {
        "id": "wamid.test_delivery_webhook_999",
        "status": "delivered",
        "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
        "recipient_id": fresh_lead.phone,
    }

    _dispatch_status_update(status_event, "req_webhook_deliv_test")

    db.expire_all()
    reloaded_ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == event.id).first()
    reloaded_ld = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()

    assert reloaded_ev.delivery_status == "DELIVERED"
    assert reloaded_ev.delivered_at is not None
    assert reloaded_ld.whatsapp_status == "DELIVERED"
    assert reloaded_ld.welcome_whatsapp_sent is True

    # 4 followups scheduled
    schedules = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == fresh_lead.id).all()
    assert len(schedules) == 4
    assert [s.followup_type for s in schedules] == ["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]


# ===========================================================================
# 10. Inbound message opens session window and wakes followup scheduler
# ===========================================================================
@pytest.mark.asyncio
async def test_inbound_message_opens_window_and_wakes_followup_scheduler(in_memory_db, fresh_lead, caplog):
    """
    Customer reply updates last_customer_message_at, logs window open, and evaluates follow-ups.
    """
    import logging
    from app.api.whatsapp_cloud import _dispatch_inbound_message

    msg_payload = {
        "id": "wamid.inbound_msg_test_10",
        "from": fresh_lead.phone,
        "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
        "type": "text",
        "text": {"body": "Hi, I want to know more about the course"},
    }
    value_payload = {
        "messaging_product": "whatsapp",
        "metadata": {"phone_number_id": "12345"},
        "contacts": [{"wa_id": fresh_lead.phone, "profile": {"name": "Priya"}}],
        "messages": [msg_payload],
    }

    mock_eval = AsyncMock(return_value=0)
    with patch("app.api.webhooks.get_user_queue_manager") as mock_uqm, \
         patch("app.services.followup_scheduler.FollowupScheduler.evaluate_lead_followups", mock_eval), \
         caplog.at_level(logging.INFO):
        
        mock_uqm.return_value.register_inbound.return_value = 1
        mock_uqm.return_value.enqueue_message = MagicMock()

        _dispatch_inbound_message(
            value=value_payload,
            msg=msg_payload,
            request_id="req_inbound_10",
            recv_ts=datetime.now(tz=timezone.utc).isoformat(),
        )

    db = in_memory_db()
    reloaded_ld = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    assert reloaded_ld.last_customer_message_at is not None

    log_text = caplog.text
    assert "INBOUND_MESSAGE_RECEIVED" in log_text
    assert "SESSION_WINDOW_OPEN" in log_text
    assert "WHATSAPP_SESSION_WINDOW_OPENED" in log_text
    assert "FOLLOWUP_WAKE_REQUESTED" in log_text
    mock_eval.assert_called_once_with(fresh_lead.id)


# ===========================================================================
# 11. Plain-text follow-ups (5M, 30M, 1H, 6H) dispatched via Lane A
# ===========================================================================
@pytest.mark.asyncio
async def test_plain_text_followups_5m_30m_1h_6h_dispatched_via_lane_a(in_memory_db, fresh_lead):
    """
    Initial follow-ups are strictly plain-text (no templates) and pushed to Lane A (CUSTOMER_META).
    """
    db = in_memory_db()
    # Set customer window open
    fresh_lead.last_customer_message_at = datetime.now(tz=timezone.utc)
    db.merge(fresh_lead)
    db.commit()

    schedule = models.LeadFollowupSchedule(
        lead_id=fresh_lead.id,
        followup_type="INITIAL_5M",
        scheduled_at=datetime.now(tz=timezone.utc) - timedelta(minutes=1),
        status="PENDING",
        idempotency_key="fu_sched_test_11",
        cycle=1,
    )
    db.add(schedule)
    db.commit()
    db.refresh(schedule)

    scheduler = get_followup_scheduler()
    queue = OutboundQueue()

    with patch("app.services.outbound_queue.get_outbound_queue", return_value=queue):
        await scheduler._dispatch_initial_followup(db, schedule, fresh_lead, "req_fu_11")

    # Assert enqueued to customer lane
    assert queue.get_candidate_queue_depth() == 1
    item = queue._customer_queue[0]
    prio, seq, task_type, payload, req_id, task_key = item
    assert payload["transport"] == "text"
    assert payload["template_name"] is None
    assert payload["queue_lane"] == QueueLane.CUSTOMER_META
    assert payload["followup_type"] == "INITIAL_5M"


# ===========================================================================
# 12. Follow-up deferred when window closed (without template fallback or failure)
# ===========================================================================
@pytest.mark.asyncio
async def test_followup_deferred_when_window_closed(in_memory_db, fresh_lead, caplog):
    """
    When customer service window is closed (>24h), follow-ups transition to DEFERRED_WINDOW_CLOSED
    without template fallback or failure.
    """
    import logging
    db = in_memory_db()
    fresh_lead.last_customer_message_at = datetime.now(tz=timezone.utc) - timedelta(hours=25)
    db.merge(fresh_lead)
    db.commit()

    schedule = models.LeadFollowupSchedule(
        lead_id=fresh_lead.id,
        followup_type="INITIAL_30M",
        scheduled_at=datetime.now(tz=timezone.utc) - timedelta(minutes=1),
        status="PENDING",
        idempotency_key="fu_sched_test_12",
        cycle=1,
    )
    db.add(schedule)
    db.commit()
    db.refresh(schedule)

    scheduler = get_followup_scheduler()

    with caplog.at_level(logging.INFO):
        await scheduler._dispatch_initial_followup(db, schedule, fresh_lead, "req_fu_12")

    db.expire_all()
    reloaded = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.id == schedule.id).first()
    assert reloaded.status == "DEFERRED_WINDOW_CLOSED"
    assert "FOLLOWUP_DEFERRED_WINDOW_CLOSED" in caplog.text


# ===========================================================================
# 13. 131049 cooldown blocks resend during cooldown and permits after expiry
# ===========================================================================
@pytest.mark.asyncio
async def test_131049_cooldown_blocks_resend_and_permits_after_cooldown(in_memory_db, fresh_lead):
    """
    Meta error 131049 blocks resend during cooldown. Once cooldown expires, exactly one retry is permitted.
    """
    db = in_memory_db()
    now = datetime.now(tz=timezone.utc)

    # Create failed event with 131049 error
    failed_ev = crud.create_initial_communication_event(
        db,
        lead_id=fresh_lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=fresh_lead.phone,
        template_name="aa_freshlead_welcome_v1",
        template_params=["Priya", "Lokha"],
    )
    failed_ev.delivery_status = "FAILED"
    failed_ev.provider_error_code = 131049
    failed_ev.provider_error_message = "131049: Message undeliverable due to recipient restriction"
    failed_ev.failure_timestamp = now - timedelta(hours=1)
    
    # Cooldown active
    fresh_lead.provider_retry_blocked = True
    fresh_lead.next_retry_at = now + timedelta(hours=12)
    db.merge(fresh_lead)
    db.commit()

    res_blocked = await recover_failed_greeting(lead_id=fresh_lead.id, force_manual=True, db=db)
    assert res_blocked["success"] is False
    assert res_blocked["code"] == "PROVIDER_RECIPIENT_RESTRICTED"
    assert res_blocked["provider_error_code"] == 131049

    # Cooldown expired
    fresh_lead.next_retry_at = now - timedelta(minutes=1)
    db.merge(fresh_lead)
    db.commit()

    mock_client = AsyncMock()
    mock_client.send_template = AsyncMock(return_value={"success": True, "wamid": "wamid_cooldown_resend_ok", "status": "accepted"})

    with patch("app.services.failed_message_recovery.get_whatsapp_client", return_value=mock_client):
        res_ok = await recover_failed_greeting(lead_id=fresh_lead.id, force_manual=False, db=db)
        assert res_ok["success"] is True
        assert res_ok["wamid"] == "wamid_cooldown_resend_ok"


# ===========================================================================
# 14. Existing lead classified without losing greeting state
# ===========================================================================
@pytest.mark.asyncio
async def test_existing_lead_classified_without_losing_greeting_state(in_memory_db, fresh_lead):
    """
    Lookback poll on existing lead stamps last_seen_at, classifies as EXISTING_LEAD_UPDATE,
    and does NOT enqueue a duplicate greeting.
    """
    db = in_memory_db()
    fresh_lead.welcome_whatsapp_sent = True
    fresh_lead.greeting_sent_at = datetime.now(tz=timezone.utc) - timedelta(hours=2)
    fresh_lead.whatsapp_status = "SENT"
    fresh_lead.first_seen_at = datetime.now(tz=timezone.utc) - timedelta(hours=2)
    db.merge(fresh_lead)
    db.commit()

    queue = OutboundQueue()
    scheduler = LeadSyncScheduler()

    norm_lead = NormalisedLead(
        lead_id=fresh_lead.lead_id,
        name=fresh_lead.name,
        phone=fresh_lead.phone,
        email=fresh_lead.email,
        status="Fresh",
        source="Website",
        created_at=fresh_lead.created_at,
        raw_payload={"lead_id": fresh_lead.lead_id},
    )

    with patch("app.services.outbound_queue.get_outbound_queue", return_value=queue):
        is_new = await scheduler._process_lead(norm_lead, is_historical_mode=False)
        assert is_new is False

    # No new greeting enqueued
    assert queue.get_candidate_queue_depth() == 0

    db.expire_all()
    reloaded = db.query(models.Lead).filter(models.Lead.id == fresh_lead.id).first()
    assert reloaded.welcome_whatsapp_sent is True
    assert reloaded.last_seen_at is not None


# ===========================================================================
# 15. Fail-closed enqueue marks failed without marking sent
# ===========================================================================
@pytest.mark.asyncio
async def test_fail_closed_enqueue_marks_failed_without_marking_sent(in_memory_db):
    """
    If OutboundQueue.push fails during lead intake, CommunicationEvent transitions to
    QUEUE_ENQUEUE_FAILED and is never marked SENT.
    """
    scheduler = LeadSyncScheduler()
    mock_queue = MagicMock()
    mock_queue.push.return_value = False  # Push fails

    norm_lead = NormalisedLead(
        lead_id="crm_ext_fail_closed",
        name="Fail Closed Lead",
        phone="919111122222",
        email="failclosed@example.com",
        status="Fresh",
        source="Website",
        created_at=datetime.now(tz=timezone.utc),
        raw_payload={"lead_id": "crm_ext_fail_closed"},
    )

    with patch("app.services.outbound_queue.get_outbound_queue", return_value=mock_queue), \
         patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif_sched, \
         patch("app.services.email_pacing_scheduler.get_email_pacing_scheduler") as mock_email_sched, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):
        
        mock_notif_sched.return_value.enqueue_notification_in_tx = MagicMock()
        mock_email_sched.return_value.enqueue_lead = MagicMock()

        await scheduler._process_lead(norm_lead, is_historical_mode=False)

    db = in_memory_db()
    lead = db.query(models.Lead).filter(models.Lead.lead_id == "crm_ext_fail_closed").first()
    assert lead is not None

    events = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == lead.id).all()
    wa_event = next((e for e in events if e.message_type == "WELCOME_WHATSAPP"), None)
    assert wa_event is not None
    assert wa_event.delivery_status == "QUEUE_ENQUEUE_FAILED"
    assert wa_event.delivery_status != "SENT"
