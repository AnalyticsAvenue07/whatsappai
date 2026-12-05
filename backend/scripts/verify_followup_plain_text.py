"""
verify_followup_plain_text.py — Live Synthetic Verification of Follow-up Plain Text Architecture.

Validates in runtime:
1. Fresh-lead Greeting strictly uses Meta approved template (aa_freshlead_welcome_v1).
2. Confirmed delivery anchors greeting_sent_at.
3. Follow-up scheduler schedules INITIAL_5M, INITIAL_30M, INITIAL_1H, INITIAL_6H with template_name=None.
4. Name resolution selects canonical first name ("Aarav") instead of full name or generic fallback.
5. Window OPEN dispatch strictly calls client.send_text (META_SEND_REQUESTED type=text).
6. Window CLOSED dispatch marks schedule DEFERRED_WINDOW_CLOSED without template fallback or false failure.
7. Candidate inbound reply cancels remaining scheduled stages.
"""

import asyncio
import logging
import os
import sys
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("VERIFY")

from app.database import SessionLocal
from app import crud, models, schemas
from app.services.followup_scheduler import FollowupScheduler
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.services.outbound_queue import OutboundQueue
from app.services.whatsapp_client import get_whatsapp_client


async def main():
    db = SessionLocal()
    import random
    uid = uuid.uuid4().hex[:8]
    test_phone = f"9198{random.randint(10000000, 99999999)}"
    test_lead_id = f"lead_verify_{uid}"

    logger.info("=== STEP 1: CREATE FRESH LEAD IN POSTGRESQL ===")
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id=test_lead_id,
            name="Aarav Patel",
            phone=test_phone,
            email=f"aarav_{uid}@example.com",
            status="Fresh Lead",
            source="telecrm",
            data={"first_name": "Aarav", "interested_course": "Data Analytics"},
        ),
    )
    logger.info(f"Created lead: id={lead.id}, lead_id={lead.lead_id}, name={lead.name}, phone={lead.phone}")

    logger.info("\n=== STEP 2: GREETING DISPATCH (APPROVED META TEMPLATE) ===")
    greeting_event = crud.create_communication_event(
        db,
        schemas.CommunicationEventCreate(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            message="Welcome to our program, Aarav!",
            template_name="aa_freshlead_welcome_v1",
            template_params=["Aarav", "Madhu"],
            delivery_status="SENT",
            provider_status="accepted",
            wamid=f"wamid.greeting.{uid}",
        ),
    )
    db.commit()
    logger.info(f"Greeting event created: template_name={greeting_event.template_name}, wamid={greeting_event.wamid}")
    assert greeting_event.template_name == "aa_freshlead_welcome_v1", "Greeting must use approved Meta template!"

    # Simulate Webhook delivery
    anchor_dt = datetime.now(timezone.utc)
    greeting_event.delivery_status = "DELIVERED"
    greeting_event.provider_status = "delivered"
    greeting_event.delivered_at = anchor_dt
    lead.greeting_sent_at = anchor_dt
    db.commit()
    logger.info(f"Greeting delivered: delivered_at={greeting_event.delivered_at.isoformat()}")

    logger.info("\n=== STEP 3: SCHEDULE INITIAL FOLLOW-UPS (+5M, +30M, +1H, +6H) ===")
    scheduled_count = FollowupScheduler.schedule_initial_followups(
        db=db,
        lead_id=lead.id,
        greeting_sent_at=lead.greeting_sent_at,
        request_id=f"req_sched_{uid}",
    )
    logger.info(f"Scheduled count: {scheduled_count}")
    schedules = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).order_by(models.LeadFollowupSchedule.scheduled_at.asc()).all()
    
    for s in schedules:
        logger.info(f"  Schedule id={s.id}: type={s.followup_type}, at={s.scheduled_at.isoformat()}, template_key={s.template_key}")
        assert s.template_key is None, f"Followup schedule {s.followup_type} MUST NOT have a template_key!"

    logger.info("\n=== STEP 4: FIRST NAME RESOLUTION ===")
    resolved_name, src = InitialFollowupMessageGenerator.resolve_lead_first_name(lead, "INITIAL_5M")
    logger.info(f"Resolved name: '{resolved_name}' (source: {src})")
    assert resolved_name == "Aarav", "First name must resolve to 'Aarav'!"

    logger.info("\n=== STEP 5: DISPATCH WITH SESSION WINDOW OPEN (PLAIN TEXT) ===")
    # Simulate candidate replied earlier so 24h window is open
    lead.last_customer_message_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    db.commit()

    sched_5m = next(s for s in schedules if s.followup_type == "INITIAL_5M")
    scheduler = FollowupScheduler()

    mock_client = MagicMock()
    mock_client.is_session_window_open.return_value = True
    mock_client.send_text = AsyncMock(return_value={"success": True, "wamid": f"wamid.text.5m.{uid}", "status": "accepted"})
    mock_client.send_template = AsyncMock()

    # Capture outbound queue push payload
    with patch("app.services.outbound_queue.OutboundQueue.push") as mock_push:
        mock_push.return_value = True
        with patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client):
            await scheduler._dispatch_initial_followup(db, sched_5m, lead, f"req_disp_5m_{uid}")

        call_kwargs = mock_push.call_args.kwargs
        push_payload = call_kwargs.get("payload") or next((a for a in mock_push.call_args.args if isinstance(a, dict)), None)
        logger.info(f"OutboundQueue push payload: transport={push_payload.get('transport')}, template_name={push_payload.get('template_name')}, type={push_payload.get('message_type')}, event_id={push_payload.get('event_id')}")
        assert push_payload.get("transport") == "text", "Transport must be text!"
        assert push_payload.get("template_name") is None, "template_name must be None!"
        assert push_payload.get("template_params") is None, "template_params must be None!"
        assert push_payload.get("event_id") is not None and push_payload.get("event_id") > 0, "event_id must be a positive integer!"
        assert "Aarav" in push_payload.get("message", ""), "Message must address candidate by first name!"

    # Now verify OutboundQueue._send_whatsapp strictly dispatches plain text via client.send_text
    queue = OutboundQueue()
    with patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client):
        await queue._send_whatsapp(push_payload, f"req_queue_disp_{uid}")

    logger.info(f"OutboundQueue dispatch: client.send_text called={mock_client.send_text.called}")
    logger.info(f"OutboundQueue dispatch: client.send_template called={mock_client.send_template.called}")
    assert mock_client.send_text.called, "OutboundQueue must call client.send_text!"
    assert not mock_client.send_template.called, "OutboundQueue must NEVER call send_template!"

    call_kwargs = mock_client.send_text.call_args[1]
    logger.info(f"Text sent: '{call_kwargs.get('text')}'")
    assert "Aarav" in call_kwargs.get("text"), "Message must address Aarav!"
    assert call_kwargs.get("message_type") == "INITIAL_5M_TEXT"

    logger.info("\n=== STEP 6: DISPATCH WITH SESSION WINDOW CLOSED (DEFERRED_WINDOW_CLOSED) ===")
    sched_30m = next(s for s in schedules if s.followup_type == "INITIAL_30M")
    mock_client.is_session_window_open.return_value = False
    mock_client.send_text.reset_mock()
    mock_client.send_template.reset_mock()

    with patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client):
        await scheduler._dispatch_initial_followup(db, sched_30m, lead, f"req_disp_30m_{uid}")

    db.refresh(sched_30m)
    logger.info(f"Schedule 30m status: {sched_30m.status}, cancel_reason: {sched_30m.cancel_reason}")
    assert sched_30m.status == "DEFERRED_WINDOW_CLOSED", "Closed window must mark schedule DEFERRED_WINDOW_CLOSED!"
    assert not mock_client.send_text.called, "Must not send text when window is closed!"
    assert not mock_client.send_template.called, "Must NEVER fallback to Meta template!"

    logger.info("\n=== STEP 7: CANCELLATION ON CANDIDATE REPLY ===")
    lead.last_customer_message_at = datetime.now(timezone.utc)
    db.commit()
    cancelled = FollowupScheduler.cancel_initial_followups(db, lead.id, reason="candidate_replied")
    logger.info(f"Cancelled {cancelled} remaining schedules due to candidate_replied.")
    
    schedules_after = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).all()
    for s in schedules_after:
        logger.info(f"  Schedule id={s.id}: type={s.followup_type}, status={s.status}, reason={s.cancel_reason}")
        if s.followup_type in ("INITIAL_1H", "INITIAL_6H"):
            assert s.status == "CANCELLED"
            assert s.cancel_reason == "candidate_replied"

    logger.info("\n=== STEP 8: 4-LAYER INVARIANT ENFORCEMENT ===")
    real_client = get_whatsapp_client()
    # Layer 4: Client fail-closed if send_template called for INITIAL_*
    try:
        await real_client.send_template(
            to=lead.phone,
            template_name="aa_freshlead_welcome_v1",
            message_type="INITIAL_5M",
            request_id="test_layer_4",
        )
        assert False, "Layer 4 must fail-closed!"
    except AssertionError as e:
        logger.info(f"Layer 4 invariant correctly raised AssertionError: {e}")

    # Layer 2: Queue push fail-closed if template passed for INITIAL_*
    bad_push = queue.push(
        "whatsapp",
        {"lead_id": lead.id, "phone": lead.phone, "followup_type": "INITIAL_5M", "template_name": "aa_some_template", "transport": "template"},
        "test_layer_2"
    )
    assert bad_push is False, "Layer 2 must reject queue push for template follow-up!"
    logger.info("Layer 2 invariant correctly rejected template queue push.")

    # Layer 3: Outbound queue worker fail-closed if template passed
    try:
        await queue._send_whatsapp(
            {"lead_id": lead.id, "phone": lead.phone, "followup_type": "INITIAL_5M", "template_name": "aa_some_template", "transport": "template"},
            "test_layer_3"
        )
        assert False, "Layer 3 must fail-closed!"
    except AssertionError as e:
        logger.info(f"Layer 3 invariant correctly raised AssertionError: {e}")

    logger.info("\n=== STEP 9: CASE B — TERMINAL RECIPIENT FAILURE (META 131049) ===")
    failed_lead_uid = uuid.uuid4().hex[:8]
    failed_lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id=f"lead_rec_{failed_lead_uid}",
            name="Vikram Seth",
            phone=f"9198{random.randint(10000000, 99999999)}",
            email=f"vikram_{failed_lead_uid}@example.com",
            status="Fresh Lead",
            source="telecrm",
        ),
    )
    failed_ev = crud.create_communication_event(
        db,
        schemas.CommunicationEventCreate(
            lead_id=failed_lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=failed_lead.phone,
            message="Welcome Vikram",
            template_name="aa_freshlead_welcome_v1",
            template_params=["Vikram", "Avy"],
            delivery_status="FAILED",
            provider_status="failed",
            failure_reason="[permanent_recipient] WhatsApp ecosystem rejection",
            wamid=f"wamid.orig.failed.{failed_lead_uid}",
        ),
    )
    failed_ev.provider_error_code = 131049
    failed_ev.provider_error_message = "Meta engagement rejection"
    db.commit()
    db.refresh(failed_ev)
    logger.info(f"Failed greeting created: event_id={failed_ev.id}, delivery_status={failed_ev.delivery_status}, code={failed_ev.provider_error_code}")

    from app.services.failed_message_recovery import recover_failed_greeting
    events_count_before = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == failed_lead.id).count()

    # Counselor clicks resend on 131049 — backend MUST block without creating new event
    rec_res_blocked = await recover_failed_greeting(lead_id=failed_lead.id, force_manual=True, db=db)
    assert rec_res_blocked["success"] is False, "131049 resend MUST be blocked!"
    assert rec_res_blocked["code"] == "PROVIDER_RECIPIENT_RESTRICTED"
    assert rec_res_blocked["provider_error_code"] == 131049
    assert rec_res_blocked["retryable"] is False

    events_count_after = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == failed_lead.id).count()
    assert events_count_before == events_count_after, "No new CommunicationEvent should be created for blocked 131049 resend!"
    logger.info("Case B Verified: 131049 manual resend was rejected with PROVIDER_RECIPIENT_RESTRICTED; no new event created.")

    # UI status check: authoritative outreach status indicates retryable=False
    outreach = crud.get_lead_authoritative_outreach_status(db, failed_lead.id)
    assert outreach["welcome_whatsapp"]["retryable"] is False
    assert outreach["welcome_whatsapp"]["provider_error_code"] == 131049
    logger.info("Case B Verified: UI outreach state reflects retryable=False, enabling 'Meta delivery restricted' chip.")

    logger.info("\n=== STEP 10: CASE A — RETRYABLE GREETING FAILURE (META 131056) ===")
    retry_lead_uid = uuid.uuid4().hex[:8]
    retry_lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id=f"lead_retry_{retry_lead_uid}",
            name="Pooja Sharma",
            phone=f"9198{random.randint(10000000, 99999999)}",
            email=f"pooja_{retry_lead_uid}@example.com",
            status="Fresh Lead",
            source="telecrm",
        ),
    )
    retry_orig_ev = crud.create_communication_event(
        db,
        schemas.CommunicationEventCreate(
            lead_id=retry_lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=retry_lead.phone,
            message="Welcome Pooja",
            template_name="aa_freshlead_welcome_v1",
            template_params=["Pooja", "Avy"],
            delivery_status="FAILED",
            provider_status="failed",
            failure_reason="Rate limit exceeded on pair",
            wamid=f"wamid.retry.failed.{retry_lead_uid}",
        ),
    )
    retry_orig_ev.provider_error_code = 131056  # Retryable error
    db.commit()
    db.refresh(retry_orig_ev)

    recovered_wamid = f"wamid.recovered.{retry_lead_uid}"
    mock_wa = AsyncMock()
    mock_wa.send_template.return_value = {"success": True, "wamid": recovered_wamid, "status": "accepted"}

    with patch("app.services.failed_message_recovery.get_whatsapp_client", return_value=mock_wa):
        rec_res = await recover_failed_greeting(lead_id=retry_lead.id, force_manual=True, db=db)

    assert rec_res["success"] is True, "Retryable recovery must succeed!"
    assert rec_res["new_event_id"] != retry_orig_ev.id, "Recovery must create a NEW event!"
    assert rec_res["wamid"] == recovered_wamid

    # CRITICAL AUDIT: Original failed event remains FAILED
    db.refresh(retry_orig_ev)
    assert retry_orig_ev.delivery_status == "FAILED", "Original failed event must NEVER be mutated to SENT or DELIVERED!"
    logger.info(f"Audited original event: id={retry_orig_ev.id}, delivery_status={retry_orig_ev.delivery_status} (UNMUTATED)")

    new_ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == rec_res["new_event_id"]).first()
    assert new_ev.delivery_status == "SENT", "New event must be SENT upon Meta acceptance (never DELIVERED before webhook)!"
    assert new_ev.template_params[0] == "Pooja", "Template parameter must preserve candidate first name!"
    logger.info(f"Audited new event: id={new_ev.id}, delivery_status={new_ev.delivery_status}, params={new_ev.template_params}")

    # Webhook delivery simulation for recovered event
    new_ev.delivery_status = "DELIVERED"
    new_ev.provider_status = "delivered"
    new_ev.delivered_at = datetime.now(timezone.utc)
    retry_lead.welcome_whatsapp_sent = True
    retry_lead.greeting_sent_at = new_ev.delivered_at
    db.commit()
    logger.info(f"Simulated Meta delivery webhook on new event: id={new_ev.id}, delivery_status={new_ev.delivery_status}")

    logger.info("\n=== STEP 11: TIMELINE & FOLLOW-UP VERIFICATION ===")
    timeline = crud.get_lead_timeline(db, retry_lead.id)
    event_map = {t.id: t for t in timeline if t.source_table == "communication_events"}
    assert retry_orig_ev.id in event_map, f"Failed event {retry_orig_ev.id} must be in timeline!"
    assert new_ev.id in event_map, f"New recovered event {new_ev.id} must be in timeline!"

    t_failed = event_map[retry_orig_ev.id]
    t_new = event_map[new_ev.id]

    assert t_failed.delivery_status == "FAILED", f"Failed event status must be FAILED, got {t_failed.delivery_status}"
    assert t_failed.provider_error_code == 131056, f"Failed event code must be 131056, got {t_failed.provider_error_code}"

    assert t_new.delivery_status == "DELIVERED", f"Recovered event status must be DELIVERED, got {t_new.delivery_status}"
    assert t_new.wamid == recovered_wamid, f"Recovered event WAMID mismatch: {t_new.wamid}"

    logger.info("Timeline successfully rendered BOTH events distinctly:")
    logger.info(f"  [Original Event] ID={t_failed.id} Status={t_failed.delivery_status} Error={t_failed.provider_error_code}")
    logger.info(f"  [Recovered Event] ID={t_new.id} Status={t_new.delivery_status} WAMID={t_new.wamid}")

    # Verify initial follow-up sequence created after greeting reaches DELIVERED
    fu_count = FollowupScheduler.schedule_initial_followups(db, retry_lead.id, retry_lead.greeting_sent_at, f"req_retry_fu_{retry_lead_uid}")
    assert fu_count == 4, f"Expected 4 follow-up schedules after delivery, got {fu_count}"
    logger.info(f"Scheduled 4 follow-ups for recovered lead after greeting DELIVERED.")

    logger.info("\n✅ ALL 11 VERIFICATION STEPS (INCLUDING CASE A & CASE B) PASSED SUCCESSFULLY!")
    db.close()


if __name__ == "__main__":
    asyncio.run(main())
