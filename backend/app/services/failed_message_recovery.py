"""
failed_message_recovery.py — Controlled, Sequential Failed WhatsApp Message Recovery.

Enforces:
1. Provider Error Classification — Permanent recipient/template/auth errors are moved directly
   to DEAD_LETTER and never retried.
2. Transient Rate Limit / Network Recovery — Transient errors are retried with strict pacing.
3. Candidate Inbound Check — If candidate has already replied, automated resend is aborted.
4. Opt-Out & Terminal State Enforcement — Opted out or handed off leads are never messaged.
5. Business Hours Enforcement — Active candidate messages strictly respect [09:00, 22:00) IST.
6. Single-Message Sequential Pacing — Never blasts messages in batches; pauses between each send.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app import crud, models, schemas
from app.database import SessionLocal
from app.services.business_hours import is_business_hours
from app.services.provider_error_classifier import MetaErrorClassifier
from app.services.whatsapp_client import get_whatsapp_client

logger = logging.getLogger(__name__)


async def recover_failed_messages_sequentially(
    limit: int = 10,
    pacing_delay_seconds: float = 30.0,
    dry_run: bool = False,
    force_ignore_business_hours: bool = False,
    target_event_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Controlled, sequential procedure to recover or resolve failed messages in the database.

    Args:
        limit: Maximum number of failed messages to inspect in this cycle.
        pacing_delay_seconds: Pause between individual resends (default: 30.0s).
        dry_run: If True, evaluates decisions and logs them without modifying DB or sending.
        force_ignore_business_hours: If True, bypasses business hour gate (for testing).
        target_event_id: If provided, targets only this specific CommunicationEvent.

    Returns:
        Summary dict containing counts and outcome details.
    """
    summary = {
        "status": "completed",
        "total_eligible": 0,
        "processed": 0,
        "dead_lettered": 0,
        "skipped_opted_out": 0,
        "skipped_candidate_replied": 0,
        "skipped_terminal_or_handoff": 0,
        "skipped_max_retries": 0,
        "resend_attempted": 0,
        "resend_succeeded": 0,
        "resend_failed": 0,
        "details": [],
    }

    # 0. Outbound Automation Safety Switch Gate
    from app.config import settings
    if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        logger.warning(
            "FAILED_MESSAGE_RECOVERY_BLOCKED | reason=outbound_automation_disabled"
        )
        summary["status"] = "blocked_outbound_automation_disabled"
        return summary

    # 1. Business Hours Gate (09:00 - 22:00 IST)
    if not force_ignore_business_hours and not dry_run and not is_business_hours():
        logger.warning(
            "FAILED_MESSAGE_RECOVERY_DEFERRED | reason=outside_business_hours | "
            "action=recovery_halted_until_0900_IST"
        )
        summary["status"] = "deferred_outside_business_hours"
        return summary

    db: Session = SessionLocal()
    try:
        # 2. Query eligible failed WhatsApp events
        q = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.delivery_status.in_(["FAILED", "DEAD_LETTER"]),
            )
        )
        if target_event_id:
            q = q.filter(models.CommunicationEvent.id == target_event_id)

        events: List[models.CommunicationEvent] = (
            q.order_by(models.CommunicationEvent.created_at.asc())
            .limit(limit)
            .all()
        )

        total_eligible = len(events)
        summary["total_eligible"] = total_eligible
        logger.info(
            f"FAILED_MESSAGE_RECOVERY_START | total_eligible={total_eligible} | "
            f"limit={limit} | pacing_delay={pacing_delay_seconds}s | dry_run={dry_run}"
        )

        if total_eligible == 0:
            logger.info("FAILED_MESSAGE_RECOVERY_COMPLETE | reason=no_eligible_events")
            return summary

        client = get_whatsapp_client()

        for ev in events:
            summary["processed"] += 1
            lead_id = ev.lead_id
            lead: Optional[models.Lead] = None
            if lead_id:
                lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()

            # A. Check Lead Existence
            if not lead:
                logger.warning(f"RECOVERY_SKIPPED | event_id={ev.id} | reason=lead_not_found")
                summary["details"].append({"event_id": ev.id, "action": "skipped", "reason": "lead_not_found"})
                continue

            # B. Check Centralized Opt-Out & Channel Consent
            from app.services.consent_service import evaluate_lead_consent
            consent_ch = "email" if (ev.channel or "").lower() == "email" else "whatsapp"
            consent_res = evaluate_lead_consent(db, lead, consent_ch, lead_id=lead_id)
            if not consent_res.allowed:
                logger.info(
                    f"RECOVERY_SKIPPED | event_id={ev.id} | lead_id={lead_id} | reason={consent_res.reason}"
                )
                if consent_res.status == "OPTED_OUT":
                    summary["skipped_opted_out"] += 1
                    target_st = "OPTED_OUT"
                else:
                    summary["skipped_terminal_or_handoff"] += 1
                    target_st = "SUPPRESSED"
                if not dry_run and ev.delivery_status != target_st:
                    ev.delivery_status = target_st
                    ev.failure_reason = f"Consent suppressed: {consent_res.reason}"
                    db.commit()
                summary["details"].append({"event_id": ev.id, "action": target_st.lower(), "lead_id": lead_id, "reason": consent_res.reason})
                continue

            # C. Check Terminal State, Consultation Request, Deleted Flag, or Human Handoff
            is_handoff = (
                getattr(lead, "handoff_active", False)
                or getattr(lead, "handoff_status", "") == "HANDOFF_REQUESTED"
                or str(getattr(lead, "conversation_state", "") or "").upper() in ("HANDOFF_ACTIVE", "HANDOFF_REQUESTED", "PAUSED")
            )
            lead_stage = str(getattr(lead, "status", None) or getattr(lead, "stage", None) or "").lower()
            is_terminal_stage = lead_stage in (
                "won", "lost", "enrolled", "payment received", "not interested", "dropped", "completed", "inactive"
            )
            if is_handoff or is_terminal_stage or getattr(lead, "deleted", False):
                reason = "human_handoff_active" if is_handoff else f"terminal_stage_{lead_stage or 'deleted'}"
                logger.info(f"RECOVERY_SKIPPED | event_id={ev.id} | lead_id={lead_id} | reason={reason}")
                summary["skipped_terminal_or_handoff"] += 1
                summary["details"].append({"event_id": ev.id, "action": "skipped", "reason": reason})
                continue

            # D. Check Inbound Candidate Replies
            # If candidate sent an inbound message after this event was created, skip resending
            ev_created = ev.created_at
            if ev_created and ev_created.tzinfo is None:
                ev_created = ev_created.replace(tzinfo=timezone.utc)

            last_inbound = getattr(lead, "last_customer_message_at", None)
            if last_inbound and last_inbound.tzinfo is None:
                last_inbound = last_inbound.replace(tzinfo=timezone.utc)

            candidate_replied = bool(last_inbound and ev_created and last_inbound > ev_created)
            if not candidate_replied and lead_id:
                # Secondary check in conversations table
                newer_inbound = (
                    db.query(models.Conversation)
                    .filter(
                        models.Conversation.lead_id == lead_id,
                        models.Conversation.direction.in_(["incoming", "inbound"]),
                        models.Conversation.timestamp > ev.created_at,
                    )
                    .first()
                )
                if newer_inbound:
                    candidate_replied = True

            if candidate_replied:
                logger.info(
                    f"RECOVERY_SKIPPED | event_id={ev.id} | lead_id={lead_id} | "
                    f"reason=candidate_already_replied | action=cancel_resend"
                )
                summary["skipped_candidate_replied"] += 1
                summary["details"].append({"event_id": ev.id, "action": "skipped", "reason": "candidate_already_replied"})
                continue

            # E. Classify Provider Error
            error_code = ev.provider_error_code
            error_text = ev.provider_error_message or ev.failure_reason or ""
            classification = MetaErrorClassifier.classify(error_code, error_text)

            logger.info(
                f"RECOVERY_MESSAGE_EVALUATE | event_id={ev.id} | lead_id={lead_id} | "
                f"error_code={error_code} | category={classification.category.value} | "
                f"retryable={classification.is_retryable}"
            )

            # Permanent / Unretryable Failure -> Route immediately to DLQ
            if not classification.is_retryable:
                logger.info(
                    f"RECOVERY_SKIPPED | event_id={ev.id} | lead_id={lead_id} | "
                    f"reason=permanent_provider_error_moved_to_dlq | category={classification.category.value}"
                )
                summary["dead_lettered"] += 1
                if not dry_run:
                    ev.delivery_status = "DEAD_LETTER"
                    ev.failure_reason = f"Permanent: [{classification.category.value}] {classification.user_friendly_summary}"
                    try:
                        dlq_entry = models.DeadLetterQueue(
                            task_type="whatsapp",
                            payload={
                                "lead_id": lead_id,
                                "phone": ev.recipient,
                                "message": ev.message,
                                "template_name": ev.template_name,
                                "template_params": ev.template_params,
                                "event_id": ev.id,
                                "wamid": ev.wamid,
                            },
                            error_message=ev.failure_reason,
                            attempts=ev.retry_count or 1,
                            lead_id=lead_id,
                            request_id=f"recovery_dlq_{ev.id}",
                        )
                        db.add(dlq_entry)
                    except Exception as dlq_err:
                        logger.error(f"DLQ write failed for event {ev.id}: {dlq_err}")
                    db.commit()

                summary["details"].append({
                    "event_id": ev.id,
                    "action": "dead_lettered",
                    "category": classification.category.value,
                    "reason": classification.user_friendly_summary,
                })
                continue

            # F. Check Max Retries Limit
            current_retries = ev.retry_count or 0
            if current_retries >= 3:
                logger.warning(
                    f"RECOVERY_SKIPPED | event_id={ev.id} | lead_id={lead_id} | "
                    f"reason=max_retries_exceeded | retries={current_retries}"
                )
                summary["skipped_max_retries"] += 1
                if not dry_run and ev.delivery_status != "DEAD_LETTER":
                    ev.delivery_status = "DEAD_LETTER"
                    ev.failure_reason = f"Max retries ({current_retries}) exceeded: {error_text}"
                    db.commit()
                summary["details"].append({"event_id": ev.id, "action": "skipped", "reason": "max_retries_exceeded"})
                continue

            # G. Dry Run Check
            if dry_run:
                logger.info(
                    f"RECOVERY_EVALUATED_DRY_RUN | event_id={ev.id} | lead_id={lead_id} | "
                    f"action=would_resend | retry_count={current_retries + 1}"
                )
                summary["resend_attempted"] += 1
                summary["details"].append({"event_id": ev.id, "action": "dry_run_resend_eligible"})
                continue

            # H. Perform Paced Sequential Resend
            # Detect whether this event represents an initial follow-up stage
            # STRICT INVARIANT: Initial follow-ups are strictly plain-text without template names
            f_type = None
            msg_type_str = str(ev.message_type or "").upper()
            tmpl_name_str = str(ev.template_name or "").lower()

            if not ev.template_name and not tmpl_name_str:
                if "INITIAL_5M" in msg_type_str or "5M" in msg_type_str:
                    f_type = "INITIAL_5M"
                elif "INITIAL_30M" in msg_type_str or "30M" in msg_type_str:
                    f_type = "INITIAL_30M"
                elif "INITIAL_1H" in msg_type_str or "1H" in msg_type_str:
                    f_type = "INITIAL_1H"
                elif "INITIAL_6H" in msg_type_str or "6H" in msg_type_str:
                    f_type = "INITIAL_6H"
                elif msg_type_str.startswith("INITIAL_") or msg_type_str == "FOLLOW_UP":
                    f_type = "INITIAL_30M"

            is_initial_fu = bool(f_type)

            if is_initial_fu:
                # Follow-ups MUST evaluate customer service window before plain-text sending
                if not client.is_session_window_open(lead):
                    logger.info(
                        f"RECOVERY_SKIPPED | event_id={ev.id} | lead_id={lead_id} | "
                        f"reason=window_closed | action=deferred_window_closed"
                    )
                    summary["details"].append({
                        "event_id": ev.id,
                        "action": "deferred_window_closed",
                        "lead_id": lead_id,
                        "followup_type": f_type,
                    })
                    continue

            logger.info(
                f"RECOVERY_RESEND_PACED | event_id={ev.id} | lead_id={lead_id} | "
                f"is_initial_followup={is_initial_fu} | delay_seconds={pacing_delay_seconds} | attempt={current_retries + 1}"
            )
            summary["resend_attempted"] += 1
            ev.retry_count = current_retries + 1

            req_id = f"recovery_{ev.id}_{int(datetime.now(tz=timezone.utc).timestamp())}"
            try:
                if is_initial_fu:
                    # STRICT PLAIN TEXT FOR INITIAL FOLLOW-UPS:
                    # 1. Historical failed event remains FAILED to preserve audit trail
                    # 2. Generate dynamic text using canonical lead name
                    # 3. Create a NEW event and send as plain text
                    from app.services.initial_followup_generator import InitialFollowupMessageGenerator
                    content_dict = await InitialFollowupMessageGenerator.generate_message(
                        lead=lead,
                        followup_type=f_type,
                        request_id=req_id,
                        is_window_open=True,
                    )
                    text_body = content_dict.get("message") or ""

                    new_event = crud.create_communication_event(
                        db,
                        schemas.CommunicationEventCreate(
                            lead_id=lead_id,
                            channel="whatsapp",
                            message_type=f"{f_type}_TEXT",
                            recipient=ev.recipient,
                            message=text_body,
                            delivery_status="QUEUED",
                            template_name=None,
                            template_params=None,
                            priority=5,
                        )
                    )
                    db.commit()

                    res = await client.send_text(
                        to=ev.recipient,
                        text=text_body,
                        lead_id=lead_id,
                        request_id=req_id,
                        message_type=f"{f_type}_TEXT",
                        event_id=new_event.id,
                    )

                    target_event = new_event
                elif ev.message_type == "WELCOME_WHATSAPP" or (ev.template_name and ev.template_name.startswith("aa_freshlead_welcome")):
                    # Controlled greeting recovery: never mutate historical FAILED event
                    res = await recover_failed_greeting(lead_id=lead_id, force_manual=False, db=db)
                    if res.get("success"):
                        summary["resend_succeeded"] += 1
                        summary["details"].append({"event_id": res.get("new_event_id"), "action": "resend_success", "wamid": res.get("wamid")})
                    else:
                        summary["resend_failed"] += 1
                        summary["details"].append({"event_id": ev.id, "action": "resend_failed", "error": res.get("reason") or res.get("error")})
                    target_event = None
                elif ev.template_name:
                    new_event = crud.create_communication_event(
                        db,
                        schemas.CommunicationEventCreate(
                            lead_id=lead_id,
                            channel="whatsapp",
                            message_type=ev.message_type,
                            recipient=ev.recipient,
                            message=ev.message,
                            delivery_status="QUEUED",
                            template_name=ev.template_name,
                            template_params=ev.template_params,
                            priority=2,
                        )
                    )
                    db.commit()

                    res = await client.send_template(
                        to=ev.recipient,
                        template_name=ev.template_name,
                        template_params=ev.template_params or [],
                        lead_id=lead_id,
                        request_id=req_id,
                        message_type=ev.message_type,
                        event_id=new_event.id,
                    )
                    target_event = new_event
                else:
                    new_event = crud.create_communication_event(
                        db,
                        schemas.CommunicationEventCreate(
                            lead_id=lead_id,
                            channel="whatsapp",
                            message_type=ev.message_type or "TEXT",
                            recipient=ev.recipient,
                            message=ev.message,
                            delivery_status="QUEUED",
                            template_name=None,
                            template_params=None,
                            priority=2,
                        )
                    )
                    db.commit()

                    res = await client.send_text(
                        to=ev.recipient,
                        text=ev.message or "",
                        lead_id=lead_id,
                        request_id=req_id,
                        message_type=ev.message_type,
                        event_id=new_event.id,
                    )
                    target_event = new_event

                if target_event is not None:
                    if res.get("success"):
                        wamid = res.get("wamid")
                        prov_status = res.get("status", "accepted")
                        target_event.delivery_status = "SENT"
                        target_event.provider_status = prov_status
                        if wamid:
                            target_event.wamid = wamid
                        target_event.sent_at = datetime.now(tz=timezone.utc)
                        db.commit()
                        summary["resend_succeeded"] += 1
                        logger.info(
                            f"RECOVERY_RESEND_SUCCESS | original_event_id={ev.id} | target_event_id={target_event.id} | "
                            f"lead_id={lead_id} | wamid={wamid} | provider_status={prov_status}"
                        )
                        summary["details"].append({"event_id": target_event.id, "action": "resend_success", "wamid": wamid})
                    else:
                        target_event.delivery_status = "FAILED"
                        target_event.failure_reason = res.get("error") or "Recovery resend rejected"
                        db.commit()
                        summary["resend_failed"] += 1
                        logger.warning(f"RECOVERY_RESEND_FAILED | event_id={target_event.id} | error={target_event.failure_reason}")
                        summary["details"].append({"event_id": target_event.id, "action": "resend_failed", "error": target_event.failure_reason})

            except Exception as resend_err:
                ev.retry_count = current_retries + 1
                db.commit()
                summary["resend_failed"] += 1
                logger.error(f"RECOVERY_RESEND_EXCEPTION | event_id={ev.id} | error={resend_err}")
                summary["details"].append({"event_id": ev.id, "action": "resend_exception", "error": str(resend_err)})

            # Pacing sleep between sequential messages
            if pacing_delay_seconds > 0:
                logger.info(f"RECOVERY_PACING_SLEEP | duration={pacing_delay_seconds}s")
                await asyncio.sleep(pacing_delay_seconds)

    finally:
        db.close()

    logger.info(
        f"FAILED_MESSAGE_RECOVERY_COMPLETE | processed={summary['processed']} | "
        f"dead_lettered={summary['dead_lettered']} | resend_attempted={summary['resend_attempted']} | "
        f"resend_succeeded={summary['resend_succeeded']} | resend_failed={summary['resend_failed']}"
    )
    return summary


async def recover_failed_greeting(
    lead_id: int,
    force_manual: bool = False,
    db: Optional[Session] = None,
    enqueue_only: bool = False,
) -> Dict[str, Any]:
    """
    Controlled procedure to recover a failed Meta WhatsApp welcome greeting (aa_freshlead_welcome_v1).

    Invariants Enforced:
    1. NEVER mutates historical FAILED CommunicationEvent to DELIVERED or SENT.
    2. Creates a NEW CommunicationEvent (QUEUED -> SENT on Meta acceptance).
    3. New event gets its own correlation_id, idempotency_key, and receives its own WAMID.
    4. Canonical candidate first name and assigned consultant parameter are preserved & validated.
    5. Provider error 131049 enforces configurable cooldown (WHATSAPP_131049_RETRY_COOLDOWN_HOURS).
       During cooldown, resend is strictly blocked (force_manual cannot bypass provider safety).
       Once cooldown expires, exactly one controlled retry attempt is allowed.
    6. Does not fabricate DELIVERED from HTTP 200 / provider_status=accepted; DELIVERED is stamped only on Meta webhook.
    7. Accurate stage logging: GREETING_RESEND_REQUESTED, GREETING_RESEND_ACCEPTED, GREETING_RESEND_FAILED,
       GREETING_RESEND_BLOCKED, GREETING_RESEND_COOLDOWN.
    """
    import uuid
    from datetime import datetime, timezone, timedelta
    from app.config import settings
    from app.services.knowledge_base import AvyKnowledgeProvider
    from app.services.lead_processor import _build_greeting_whatsapp
    from app.services.initial_followup_generator import InitialFollowupMessageGenerator
    from app.utils.comm_utils import normalize_name, normalize_phone
    from app.utils.lock_manager import DBLockManager

    own_db = False
    if db is None:
        db = SessionLocal()
        own_db = True

    req_id = f"greeting_rec_{lead_id}_{uuid.uuid4().hex[:8]}"

    lock_key = f"resend_greeting_{lead_id}"
    lock_acquired = await DBLockManager.acquire_job_lock(
        db=db,
        lock_key=lock_key,
        ttl_seconds=30,
        timeout_seconds=0,
    )
    if not lock_acquired:
        logger.warning(f"[{req_id}] GREETING_RESEND_BLOCKED | lead_id={lead_id} | reason=concurrent_resend_in_progress")
        return {
            "success": False,
            "code": "CONCURRENT_RESEND_BLOCKED",
            "message": "A greeting resend is already in progress for this lead. Please wait.",
            "retryable": False,
        }

    try:
        lead = crud.get_lead(db, lead_id)
        if not lead:
            logger.warning(f"[{req_id}] GREETING_RESEND_FAILED | lead_id={lead_id} | reason=lead_not_found")
            return {"success": False, "code": "LEAD_NOT_FOUND", "message": "Lead not found", "reason": "lead_not_found"}

        logger.info(f"[{req_id}] GREETING_RESEND_REQUESTED | lead_id={lead_id} | force_manual={force_manual}")

        if getattr(lead, "marketing_opted_out", False) or getattr(lead, "opted_out", False):
            logger.info(f"[{req_id}] GREETING_RESEND_BLOCKED | lead_id={lead_id} | reason=lead_opted_out")
            return {
                "success": False,
                "code": "LEAD_OPTED_OUT",
                "message": "Lead has opted out of communications.",
                "reason": "lead_opted_out",
                "retryable": False,
            }

        from app.utils.comm_utils import validate_phone_number
        is_valid_phone, clean_phone, phone_err = validate_phone_number(lead.phone)
        if not is_valid_phone:
            logger.warning(f"[{req_id}] GREETING_RESEND_BLOCKED | lead_id={lead_id} | reason={phone_err}")
            return {
                "success": False,
                "code": "INVALID_PHONE",
                "message": f"Valid phone number required for WhatsApp greeting ({phone_err}).",
                "reason": phone_err,
                "retryable": False,
            }

        is_handoff = getattr(lead, "handoff_status", "") == "HANDOFF_REQUESTED" or getattr(lead, "handoff_active", False)
        lead_stage = str(getattr(lead, "stage", "") or getattr(lead, "status", "") or "").lower()
        is_terminal_stage = lead_stage in ("won", "lost", "enrolled", "payment received", "not interested")
        if not force_manual and (is_handoff or is_terminal_stage):
            reason = "human_handoff_active" if is_handoff else f"terminal_stage_{lead_stage}"
            logger.info(f"[{req_id}] GREETING_RESEND_BLOCKED | lead_id={lead_id} | reason={reason}")
            return {
                "success": False,
                "code": "TERMINAL_STAGE_OR_HANDOFF",
                "message": f"Cannot resend greeting: lead is in state '{reason}'.",
                "reason": reason,
                "retryable": False,
            }

        if not force_manual and lead.last_customer_message_at:
            logger.info(f"[{req_id}] GREETING_RESEND_BLOCKED | lead_id={lead_id} | reason=candidate_already_replied")
            return {
                "success": False,
                "code": "CANDIDATE_ALREADY_REPLIED",
                "message": "Candidate has already replied. Free-form messaging is active.",
                "reason": "candidate_already_replied",
                "retryable": False,
            }

        # Check if already has a SENT / DELIVERED / READ event
        sent_ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead_id,
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
                models.CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ"]),
            )
            .order_by(models.CommunicationEvent.created_at.desc())
            .first()
        )
        if sent_ev and not force_manual:
            logger.info(f"[{req_id}] GREETING_RESEND_BLOCKED | lead_id={lead_id} | reason=greeting_already_sent | event_id={sent_ev.id}")
            return {
                "success": False,
                "code": "GREETING_ALREADY_SENT",
                "message": "Greeting has already been sent to this lead.",
                "reason": "greeting_already_sent",
                "event_id": sent_ev.id,
                "retryable": False,
            }

        # Query latest failed greeting event for root cause inspection
        failed_ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead_id,
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
                models.CommunicationEvent.delivery_status.in_(["FAILED", "DEAD_LETTER"]),
            )
            .order_by(models.CommunicationEvent.created_at.desc())
            .first()
        )

        now_utc = datetime.now(timezone.utc)
        cooldown_hours = getattr(settings, "WHATSAPP_131049_RETRY_COOLDOWN_HOURS", 24)

        if failed_ev:
            classification = MetaErrorClassifier.classify(
                failed_ev.provider_error_code,
                failed_ev.provider_error_message or failed_ev.failure_reason or "",
            )

            # SPECIAL HANDLING: Meta Error 131049 Recipient Restriction with Cooldown
            if failed_ev.provider_error_code == 131049 or getattr(lead, "provider_retry_blocked", False):
                next_retry = getattr(lead, "next_retry_at", None)
                if not next_retry:
                    base_failure_time = (
                        getattr(lead, "last_provider_failure_at", None)
                        or failed_ev.failure_timestamp
                        or failed_ev.created_at
                        or now_utc
                    )
                    if base_failure_time.tzinfo is None:
                        base_failure_time = base_failure_time.replace(tzinfo=timezone.utc)
                    next_retry = base_failure_time + timedelta(hours=cooldown_hours)
                    lead.next_retry_at = next_retry
                    lead.provider_retry_blocked = True
                    db.commit()

                if next_retry.tzinfo is None:
                    next_retry = next_retry.replace(tzinfo=timezone.utc)

                # COOLDOWN CHECK: If current time is earlier than next_retry_at, retry is BLOCKED!
                if now_utc < next_retry:
                    user_msg = (
                        "Meta is currently restricting delivery to this recipient. "
                        "Retry is available after the configured cooldown."
                    )
                    logger.info(
                        f"[{req_id}] GREETING_RESEND_COOLDOWN | lead_id={lead.id} | "
                        f"event_id={failed_ev.id} | next_retry_at={next_retry.isoformat()} | "
                        f"remaining_seconds={(next_retry - now_utc).total_seconds():.0f}"
                    )
                    logger.warning(
                        f"[{req_id}] GREETING_RESEND_BLOCKED | lead_id={lead.id} | "
                        f"code=PROVIDER_RECIPIENT_RESTRICTED | error_code=131049 | "
                        f"next_retry_at={next_retry.isoformat()} | force_manual={force_manual}"
                    )
                    return {
                        "success": False,
                        "code": "PROVIDER_RECIPIENT_RESTRICTED",
                        "provider_error_code": 131049,
                        "retryable": False,
                        "next_retry_at": next_retry.isoformat(),
                        "message": user_msg,
                        "error": user_msg,
                        "original_failed_event_id": failed_ev.id,
                    }
                else:
                    logger.info(
                        f"[{req_id}] GREETING_RESEND_COOLDOWN_EXPIRED | lead_id={lead.id} | "
                        f"next_retry_at={next_retry.isoformat()} | allowing_controlled_retry=True"
                    )

            elif not classification.is_retryable:
                user_msg = f"Message delivery is permanently blocked by Meta ({classification.user_friendly_summary})."
                logger.warning(
                    f"[{req_id}] GREETING_RESEND_BLOCKED | lead_id={lead.id} | "
                    f"code=PROVIDER_NON_RETRYABLE | error_code={failed_ev.provider_error_code} | "
                    f"retryable=False | force_manual={force_manual}"
                )
                return {
                    "success": False,
                    "code": "PROVIDER_NON_RETRYABLE",
                    "provider_error_code": failed_ev.provider_error_code,
                    "error_code": failed_ev.provider_error_code,
                    "retryable": False,
                    "reason": "non_retryable_error",
                    "message": user_msg,
                    "error": user_msg,
                    "original_failed_event_id": failed_ev.id,
                }

        # ── Canonical Candidate First Name & Counselor Validation ────────────
        first_name, name_source = InitialFollowupMessageGenerator.resolve_lead_first_name(lead)
        invalid_tokens = {"learner", "candidate", "student", "user", "valued customer", "customer", "lead", "none", "null", "n/a", ""}
        clean_first_name = (first_name or "").strip()
        if not clean_first_name or clean_first_name.lower() in invalid_tokens:
            # Attempt fallback token from lead.name
            raw_lead_name = normalize_name(lead.name) if lead.name else ""
            candidate_tokens = [t for t in raw_lead_name.split() if t.lower() not in invalid_tokens]
            clean_first_name = candidate_tokens[0] if candidate_tokens else ""

        if not clean_first_name or clean_first_name.lower() in invalid_tokens:
            logger.warning(
                f"[{req_id}] GREETING_RESEND_BLOCKED | lead_id={lead.id} | "
                f"reason=invalid_template_params | candidate_name={lead.name!r}"
            )
            return {
                "success": False,
                "code": "INVALID_TEMPLATE_PARAMS",
                "message": f"Cannot send greeting: Candidate first name '{lead.name}' is missing or generic.",
                "reason": "invalid_candidate_first_name",
                "retryable": False,
            }

        from app.services.consent_service import evaluate_lead_consent
        from app.services.meta_template_registry import MetaTemplateRegistry

        consent_res = evaluate_lead_consent(db, lead, "whatsapp", lead_id=lead.id)
        if not consent_res.allowed:
            return {
                "success": False,
                "code": "CONSENT_SUPPRESSED",
                "message": f"Greeting suppressed by consent policy: {consent_res.reason}",
                "reason": consent_res.reason,
                "retryable": False,
            }

        tmpl_name = (getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1") or "aa_freshlead_welcome_v1").strip()
        spec, tmpl_params = MetaTemplateRegistry.extract_parameters_for_template(
            tmpl_name, lead, extra_data={"first_name": clean_first_name}
        )
        # Ensure clean_first_name is preserved as first variable when spec expects lead_name
        if spec.variables and spec.variables[0] == "lead_name" and len(tmpl_params) >= 1:
            tmpl_params[0] = clean_first_name
        tmpl_lang = getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", None) or spec.language
        preflight_ok, preflight_reason = MetaTemplateRegistry.validate_preflight(
            template_name=tmpl_name,
            language_code=tmpl_lang,
            params=tmpl_params,
            stage=spec.stage,
            lead_id=lead.id,
            request_id=req_id,
        )
        if not preflight_ok:
            return {
                "success": False,
                "code": "INVALID_TEMPLATE_PARAMS",
                "message": preflight_reason,
                "reason": preflight_reason,
                "retryable": False,
            }
        rendered_body = _build_greeting_whatsapp(lead.name, lead.id, getattr(lead, "source", ""))

        # CRITICAL: Create NEW CommunicationEvent ONLY if eligible — never mutate historical failed_ev!
        new_ev = crud.create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="WELCOME_WHATSAPP",
                recipient=clean_phone,
                message=rendered_body,
                delivery_status="QUEUED",
                template_name=tmpl_name,
                template_params=tmpl_params,
                priority=1 if force_manual else 2,
            ),
        )
        new_ev.queue_lane = "CUSTOMER_META"
        db.commit()

        if enqueue_only:
            from app.services.outbound_queue import get_outbound_queue, QueueLane, QueuePriority
            oq = get_outbound_queue()

            payload = {
                "phone": clean_phone,
                "lead_id": lead.id,
                "event_id": new_ev.id,
                "template_name": tmpl_name,
                "template_params": tmpl_params,
                "language_code": tmpl_lang,
                "message_type": "template",
                "welcome_whatsapp": True,
                "queue_lane": QueueLane.CUSTOMER_META,
                "correlation_id": req_id,
            }
            oq.push(
                task_type="whatsapp",
                payload=payload,
                request_id=req_id,
                priority=QueuePriority.WELCOME_WHATSAPP,
            )
            return {
                "success": True,
                "status": "queued",
                "queued": True,
                "lead_id": lead.id,
                "original_failed_event_id": failed_ev.id if failed_ev else None,
                "new_event_id": new_ev.id,
                "message": "Greeting resend enqueued to CUSTOMER_META queue lane.",
            }

        logger.info(
            f"[{req_id}] GREETING_RESEND_DISPATCHING | lead_id={lead.id} | "
            f"original_failed_event_id={failed_ev.id if failed_ev else None} | "
            f"new_event_id={new_ev.id} | template={tmpl_name} | recipient={clean_phone} | "
            f"params={tmpl_params} | force_manual={force_manual}"
        )

        client = get_whatsapp_client()
        res = await client.send_template(
            to=clean_phone,
            template_name=tmpl_name,
            template_params=tmpl_params,
            language_code=tmpl_lang,
            lead_id=lead.id,
            request_id=req_id,
            message_type="WELCOME_WHATSAPP",
            event_id=new_ev.id,
        )

        if res.get("success"):
            wamid = res.get("wamid")
            prov_status = res.get("status", "accepted")
            new_ev.delivery_status = "SENT"
            new_ev.provider_status = prov_status
            new_ev.wamid = wamid
            new_ev.sent_at = datetime.now(tz=timezone.utc)
            lead.whatsapp_status = "SENT"
            # Update Customer Meta pacing state (id=1)
            try:
                from app.models import WhatsAppPacingState
                pstate = db.query(WhatsAppPacingState).filter(WhatsAppPacingState.id == 1).first()
                if not pstate:
                    pstate = WhatsAppPacingState(id=1)
                    db.add(pstate)
                pstate.last_send_at = datetime.now(tz=timezone.utc)
                pstate.hourly_send_count = (pstate.hourly_send_count or 0) + 1
            except Exception as pace_err:
                logger.warning(f"Error updating WhatsAppPacingState(id=1): {pace_err}")
            db.commit()

            if wamid:
                try:
                    crud.create_conversation(
                        db,
                        schemas.ConversationCreate(
                            lead_id=lead.id,
                            message=rendered_body,
                            response=None,
                            direction="outgoing",
                            whatsapp_message_id=wamid,
                            prompt_version="v1-template",
                        ),
                    )
                    db.commit()
                except Exception as conv_err:
                    logger.warning(f"[{req_id}] Error recording conversation: {conv_err}")

            logger.info(
                f"[{req_id}] GREETING_RESEND_ACCEPTED | lead_id={lead.id} | "
                f"original_failed_event_id={failed_ev.id if failed_ev else None} | "
                f"new_event_id={new_ev.id} | wamid={wamid} | provider_status={prov_status}"
            )
            return {
                "success": True,
                "status": "accepted",
                "lead_id": lead.id,
                "original_failed_event_id": failed_ev.id if failed_ev else None,
                "new_event_id": new_ev.id,
                "wamid": wamid,
                "provider_status": prov_status,
                "message": "Greeting resend accepted by WhatsApp. Awaiting delivery confirmation.",
            }
        else:
            new_ev.delivery_status = "FAILED"
            new_ev.failure_reason = res.get("error") or "Greeting recovery resend rejected"
            new_ev.provider_error_code = res.get("error_code")
            new_ev.provider_error_message = res.get("error_message")
            err_code = res.get("error_code")
            if err_code == 131049:
                lead.last_provider_failure_at = now_utc
                lead.next_retry_at = now_utc + timedelta(hours=cooldown_hours)
                lead.provider_retry_blocked = True
            db.commit()
            logger.warning(
                f"[{req_id}] GREETING_RESEND_FAILED | lead_id={lead.id} | "
                f"new_event_id={new_ev.id} | error={new_ev.failure_reason}"
            )
            return {
                "success": False,
                "status": "failed",
                "code": "PROVIDER_SEND_REJECTED",
                "provider_error_code": new_ev.provider_error_code,
                "lead_id": lead.id,
                "new_event_id": new_ev.id,
                "error": new_ev.failure_reason,
                "message": new_ev.failure_reason,
            }

    finally:
        try:
            DBLockManager.release_job_lock(db, lock_key)
        except Exception:
            pass
        if own_db:
            db.close()


def audit_historical_failed_greetings(db: Session) -> Dict[str, Any]:
    """
    Audits all historical failed WELCOME_WHATSAPP events in the database.
    Returns categorized breakdown:
      - total_failed_greetings
      - eligible_retry
      - cooldown_131049
      - permanent_error
      - invalid_data
      - already_recovered
      - cancelled
    """
    from app.utils.comm_utils import validate_phone_number
    from app.services.provider_error_classifier import MetaErrorClassifier

    failed_events = (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.channel == "whatsapp",
            models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
            models.CommunicationEvent.delivery_status.in_(["FAILED", "DEAD_LETTER"]),
        )
        .order_by(models.CommunicationEvent.created_at.asc())
        .all()
    )

    now_utc = datetime.now(timezone.utc)
    metrics = {
        "total_failed_greetings": len(failed_events),
        "eligible_retry": 0,
        "cooldown_131049": 0,
        "permanent_error": 0,
        "invalid_data": 0,
        "already_recovered": 0,
        "cancelled": 0,
        "details": [],
    }

    seen_lead_ids = set()

    for ev in failed_events:
        lead_id = ev.lead_id
        if not lead_id or lead_id in seen_lead_ids:
            continue
        seen_lead_ids.add(lead_id)

        lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()
        if not lead:
            metrics["invalid_data"] += 1
            metrics["details"].append({"event_id": ev.id, "lead_id": lead_id, "category": "invalid_data", "reason": "lead_not_found"})
            continue

        # Check if already recovered subsequently
        newer_success = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead_id,
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
                models.CommunicationEvent.id != ev.id,
                models.CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ"]),
            )
            .first()
        )
        if newer_success:
            metrics["already_recovered"] += 1
            metrics["details"].append({"event_id": ev.id, "lead_id": lead_id, "category": "already_recovered", "newer_event_id": newer_success.id})
            continue

        # Check opt-out or terminal stage
        is_opted = getattr(lead, "marketing_opted_out", False) or getattr(lead, "opted_out", False)
        lead_stage = str(getattr(lead, "stage", "") or getattr(lead, "status", "") or "").lower()
        is_terminal = lead_stage in ("won", "lost", "enrolled", "payment received", "not interested")
        if is_opted or is_terminal:
            metrics["cancelled"] += 1
            metrics["details"].append({"event_id": ev.id, "lead_id": lead_id, "category": "cancelled", "reason": "opted_out" if is_opted else f"stage_{lead_stage}"})
            continue

        # Check valid phone
        is_valid_phone, clean_phone, _ = validate_phone_number(lead.phone)
        if not is_valid_phone:
            metrics["invalid_data"] += 1
            metrics["details"].append({"event_id": ev.id, "lead_id": lead_id, "category": "invalid_data", "reason": "invalid_phone"})
            continue

        # Check 130472 / recipient experiment restriction (never automatically retry)
        err_combined = f"{ev.provider_error_message or ''} {ev.failure_reason or ''}".lower()
        if ev.provider_error_code == 130472 or "part of an experiment" in err_combined:
            metrics["permanent_error"] += 1
            metrics["details"].append({"event_id": ev.id, "lead_id": lead_id, "category": "permanent_error", "code": ev.provider_error_code or 130472, "reason": "recipient_experiment_restricted"})
            continue

        # Check 131049 healthy ecosystem restriction (never blindly auto-retry)
        if ev.provider_error_code == 131049 or getattr(lead, "provider_retry_blocked", False):
            next_retry = getattr(lead, "next_retry_at", None)
            if next_retry and next_retry.tzinfo is None:
                next_retry = next_retry.replace(tzinfo=timezone.utc)
            metrics["cooldown_131049"] += 1
            metrics["details"].append({
                "event_id": ev.id,
                "lead_id": lead_id,
                "category": "cooldown_131049",
                "next_retry_at": next_retry.isoformat() if next_retry else None,
                "reason": "healthy_ecosystem_restriction_no_auto_retry",
            })
            continue

        # Check permanent provider error (131026, 131030, etc.)
        cls_res = MetaErrorClassifier.classify(ev.provider_error_code, ev.provider_error_message or ev.failure_reason or "")
        if not cls_res.is_retryable:
            metrics["permanent_error"] += 1
            metrics["details"].append({"event_id": ev.id, "lead_id": lead_id, "category": "permanent_error", "code": cls_res.code})
            continue

        metrics["eligible_retry"] += 1
        metrics["details"].append({"event_id": ev.id, "lead_id": lead_id, "category": "eligible_retry"})

    return metrics


def reconcile_failed_whatsapp_messages(
    db: Optional[Session] = None,
    dry_run: bool = False,
    batch_size: int = 100,
    lead_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Forensic Failed WhatsApp Message Reconciliation Engine (Section 6).
    Scans historical candidate WhatsApp failed events, classifies each by error code
    (131049, 131026, 132001, transport, other, unknown), verifies provider restriction
    and cooldown states, checks for existing newer successful deliveries, and produces
    exact operational reconciliation metrics.

    Preserves historical failed events as immutable records.
    """
    from datetime import datetime, timezone
    from app.services.meta_template_registry import MetaTemplateRegistry

    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True

    try:
        now_utc = datetime.now(tz=timezone.utc)
        stats = {
            "total_failed": 0,
            "131049_count": 0,
            "131026_count": 0,
            "132001_count": 0,
            "other_provider_error_count": 0,
            "transport_failure_count": 0,
            "unknown_count": 0,
            "retryable_count": 0,
            "cooldown_count": 0,
            "permanently_blocked_count": 0,
            "repaired_count": 0,
            "already_recovered_count": 0,
            "dry_run": dry_run,
            "details": [],
        }

        q = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.delivery_status.in_(["FAILED", "DEAD_LETTER", "QUEUE_ENQUEUE_FAILED"]),
            )
        )
        if lead_id:
            q = q.filter(models.CommunicationEvent.lead_id == lead_id)

        failed_events = (
            q.order_by(models.CommunicationEvent.created_at.desc())
            .limit(batch_size)
            .all()
        )

        stats["total_failed"] = len(failed_events)

        for ev in failed_events:
            lead = db.query(models.Lead).filter(models.Lead.id == ev.lead_id).first() if ev.lead_id else None

            err_code = ev.provider_error_code
            err_msg = ev.provider_error_message or ev.failure_reason or ""
            classification = MetaErrorClassifier.classify(code=err_code, message=err_msg)
            resolved_code = classification.code or err_code

            # 1. Error Code Classification
            if resolved_code == 131049:
                stats["131049_count"] += 1
            elif resolved_code == 131026:
                stats["131026_count"] += 1
            elif resolved_code == 132001:
                stats["132001_count"] += 1
            elif resolved_code in (500, 502, 503, 504) or "transport" in err_msg.lower() or "timeout" in err_msg.lower():
                stats["transport_failure_count"] += 1
            elif resolved_code is not None:
                stats["other_provider_error_count"] += 1
            else:
                stats["unknown_count"] += 1

            # 2. Recovery / Resolution Status
            # Check if this lead already has a newer successful delivery
            newer_success = None
            if lead:
                newer_success = (
                    db.query(models.CommunicationEvent)
                    .filter(
                        models.CommunicationEvent.lead_id == lead.id,
                        models.CommunicationEvent.channel == "whatsapp",
                        models.CommunicationEvent.id != ev.id,
                        models.CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ"]),
                    )
                    .first()
                )

            if newer_success:
                stats["already_recovered_count"] += 1
                stats["details"].append({
                    "event_id": ev.id,
                    "lead_id": ev.lead_id,
                    "error_code": resolved_code,
                    "action": "already_recovered",
                    "newer_event_id": newer_success.id,
                })
                continue

            if not lead:
                stats["permanently_blocked_count"] += 1
                stats["details"].append({
                    "event_id": ev.id,
                    "lead_id": ev.lead_id,
                    "error_code": resolved_code,
                    "action": "skipped_no_lead",
                })
                continue

            # Opt-out check
            if getattr(lead, "opted_out", False) or getattr(lead, "marketing_opted_out", False):
                stats["permanently_blocked_count"] += 1
                stats["details"].append({
                    "event_id": ev.id,
                    "lead_id": lead.id,
                    "error_code": resolved_code,
                    "action": "skipped_opted_out",
                })
                continue

            # Permanent recipient failure (131026, 131030)
            if resolved_code in (131026, 131030):
                stats["permanently_blocked_count"] += 1
                stats["details"].append({
                    "event_id": ev.id,
                    "lead_id": lead.id,
                    "error_code": resolved_code,
                    "action": "permanently_blocked_recipient",
                })
                continue

            # 131049 Cooldown Handling
            if resolved_code == 131049 or getattr(lead, "provider_retry_blocked", False):
                next_retry = getattr(lead, "next_retry_at", None)
                if next_retry:
                    if next_retry.tzinfo is None:
                        next_retry = next_retry.replace(tzinfo=timezone.utc)
                    if now_utc < next_retry:
                        stats["cooldown_count"] += 1
                        stats["details"].append({
                            "event_id": ev.id,
                            "lead_id": lead.id,
                            "error_code": 131049,
                            "action": "in_active_cooldown",
                            "next_retry_at": next_retry.isoformat(),
                        })
                        continue
                    else:
                        stats["retryable_count"] += 1
                        stats["details"].append({
                            "event_id": ev.id,
                            "lead_id": lead.id,
                            "error_code": 131049,
                            "action": "cooldown_expired_retryable",
                        })
                        continue
                else:
                    stats["retryable_count"] += 1
                    stats["details"].append({
                        "event_id": ev.id,
                        "lead_id": lead.id,
                        "error_code": 131049,
                        "action": "eligible_retry",
                    })
                    continue

            # 132001 Template Configuration Repair
            if resolved_code == 132001:
                spec = None
                if ev.template_name:
                    spec = MetaTemplateRegistry.get_spec_by_meta_name(ev.template_name)
                if not spec and ev.message_type:
                    spec = MetaTemplateRegistry.get_spec_for_stage(ev.message_type.lower())

                if spec:
                    params = MetaTemplateRegistry.extract_parameters_for_stage(spec.stage, lead)
                    is_valid, reason = MetaTemplateRegistry.validate_preflight(
                        template_name=spec.meta_template_name,
                        language_code=spec.language,
                        params=params,
                        stage=spec.stage,
                        lead_id=lead.id,
                    )
                    if is_valid:
                        stats["repaired_count"] += 1
                        stats["retryable_count"] += 1
                        if not dry_run and not ev.template_name:
                            ev.template_name = spec.meta_template_name
                            db.commit()
                        stats["details"].append({
                            "event_id": ev.id,
                            "lead_id": lead.id,
                            "error_code": 132001,
                            "action": "template_repaired",
                            "template_name": spec.meta_template_name,
                        })
                        continue
                    else:
                        stats["permanently_blocked_count"] += 1
                        stats["details"].append({
                            "event_id": ev.id,
                            "lead_id": lead.id,
                            "error_code": 132001,
                            "action": "preflight_failed",
                            "reason": reason,
                        })
                        continue
                else:
                    stats["permanently_blocked_count"] += 1
                    stats["details"].append({
                        "event_id": ev.id,
                        "lead_id": lead.id,
                        "error_code": 132001,
                        "action": "unregistered_template_stage",
                    })
                    continue

            # Generic retryable vs permanent classification
            if classification.is_retryable:
                stats["retryable_count"] += 1
                stats["details"].append({
                    "event_id": ev.id,
                    "lead_id": lead.id,
                    "error_code": resolved_code,
                    "action": "generic_retryable",
                })
            else:
                stats["permanently_blocked_count"] += 1
                stats["details"].append({
                    "event_id": ev.id,
                    "lead_id": lead.id,
                    "error_code": resolved_code,
                    "action": "generic_permanent_failure",
                })

        return stats
    finally:
        if close_db:
            db.close()

