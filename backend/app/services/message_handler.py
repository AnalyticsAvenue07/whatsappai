"""
MessageHandler — Analytics Avenue Admissions AI Agent message pipeline.

ARCHITECTURAL CHANGES (v3.0):
  FIX-7: Removed orphaned `ai_service = AIService()` class attribute.
          AIGateway is the SOLE AI path. AIService is deprecated.
  FIX-8: Reordered pipeline: lock → dedup → lead lookup → gates → persist stub
          → AIGateway → update conversation → send reply.
  ORCH-1: MessageHandler is now a thin gateway router. All AI logic lives in
          AIGateway.process_message().
  HANDOFF-2: pipeline.PAUSED and HANDOFF_ACTIVE guard added.
  TRACE-1: request_id propagated through entire pipeline.

Rules Implemented
-----------------
  Rule 1  : No spamming — greeting sent once, awaiting_response set True.
  Rule 2  : Activate only on reply — AI pipeline runs only if lead has been greeted.
  Rule 3  : Ignore WhatsApp groups — Layer 3 hard stop.
  Rule 4  : Individual chat only.
  Rule 9  : Human handoff — escalate and notify CRM group.
  Rule 10 : Lead memory — multi-level memory updated in AIGateway.
  Rule 11 : PlannerAgent routes (FAQ / Cache / RAG / Memory / LLM / Fallback).
  Rule 15 : CRM notifications — LEAD_REPLIED and HUMAN_HANDOFF_REQUEST only.

GROUP PROTECTION — LAYER 3 (Defense-in-Depth, third gate)
----------------------------------------------------------
Even if Layers 1 (bridge) and 2 (webhook) both fail to filter a group
message, this layer adds a hard guard at the very start of
``process_incoming_message()``.
"""

from __future__ import annotations
import asyncio
import logging
import os
import re
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional

from app import crud, schemas
from app.config import settings
from app.models import Lead
from app.services.faq_engine import FAQEngine, get_faq_engine
from app.services.whatsapp_service import WhatsAppService
from app.utils.comm_utils import normalize_phone, mask_phone

logger = logging.getLogger(__name__)

# ── CRM notification templates (Rule 15) ─────────────────────────────────────

_CRM_LEAD_REPLIED_TEMPLATE = """\
CRM UPDATE — CANDIDATE REPLY
━━━━━━━━━━━━━━━━━━━━

👤 *Name:*    {lead_name}
📱 *Phone:*   {lead_phone}
{email_line}🕐 *Time:*    {timestamp}

📝 *Conversation:*
{preview}

📌 *Action:*
Please follow up and clarify details with candidate."""

_CRM_HANDOFF_TEMPLATE = """\
🤝 *HUMAN HANDOFF REQUEST*
━━━━━━━━━━━━━━━━━━━━

👤 *Name:*    {lead_name}
📱 *Phone:*   {lead_phone}
{email_line}🕐 *Time:*    {timestamp}

📝 *Trigger:*
{preview}

⚠️ *Action:* Please arrange a consultant callback."""

_SAFE_FALLBACK = (
    "I apologize, I'm having a brief technical issue right now. 😊\n\n"
    "I'd still love to help you! Could you please resend your message, "
    "or explore our programmes at https://analyticsavenue.in"
)


def _jid_to_phone(jid: str) -> str:
    """Extract normalized phone number from a WhatsApp JID."""
    clean = jid.replace("whatsapp:", "").replace("+", "")
    if "@" in clean:
        clean = clean.split("@")[0]
    clean = re.sub(r"[^\d]", "", clean)
    return clean


def _ist_timestamp() -> str:
    """Return current time as a human-readable IST string."""
    from datetime import timedelta
    now_utc = datetime.now(tz=timezone.utc)
    ist = now_utc + timedelta(hours=5, minutes=30)
    return ist.strftime("%d %b %Y, %H:%M IST")


class MessageHandler:
    """
    Layer 3 message routing. Delegates all AI logic to AIGateway.
    FIX-7: No AIService class attribute — AIGateway is the sole AI path.
    """
    whatsapp_service = WhatsAppService()
    # FIX-7: REMOVED `ai_service = AIService()` — this was the orphaned dual AI path
    faq_engine: FAQEngine = get_faq_engine()

    @classmethod
    async def send_lead_notification(cls, lead: Lead, action: str) -> None:
        """Send lead notification to WhatsApp CRM group (NEW LEAD event)."""
        try:
            phone_display = lead.phone if lead.phone else "Not provided"
            await cls.whatsapp_service.send_lead_notification(
                lead_name=lead.name or "New Lead",
                lead_phone=phone_display,
                action=action,
            )
            logger.info(f"Lead notification sent for lead {lead.id}")
        except Exception as e:
            logger.error(f"Failed to send WhatsApp notification: {e}")

    @classmethod
    async def _notify_conversation_started(
        cls,
        db: Any,
        lead: Lead,
        message: str,
        request_id: Optional[str] = None,
        inbound_message_id: Optional[str] = None,
    ) -> bool:
        """
        Send exactly ONE operational event notification to the Crm Updates group
        when the conversation transitions to ACTIVE_CONVERSATION upon candidate's first genuine reply.
        """
        if lead.conversation_started_notified_at is not None:
            logger.info(
                f"[{request_id}] CONVERSATION_STARTED_ALREADY_NOTIFIED | lead_id={lead.id} | "
                f"notified_at={lead.conversation_started_notified_at} | decision=skip_notification"
            )
            return False

        try:
            crud.mark_conversation_started_notified(db, lead.id)
            lead.conversation_started_notified_at = datetime.now(tz=timezone.utc)
            db.commit()
            db.refresh(lead)

            from app.services.notification_router import (
                CRMNotificationType,
                resolve_crm_notification_group,
                get_notification_correlation_id,
                log_crm_routing,
                format_conversation_started_notification,
            )
            target_group = resolve_crm_notification_group(CRMNotificationType.CONVERSATION_STARTED)
            inbound_msg_id = inbound_message_id or request_id
            cid = get_notification_correlation_id(CRMNotificationType.CONVERSATION_STARTED, lead.id, suffix=inbound_msg_id)
            log_crm_routing(CRMNotificationType.CONVERSATION_STARTED, target_group, lead.id, cid)

            # Resolve program / topic from lead memory or data
            program_or_topic = "Analytics Avenue Programs"
            if lead.memory_v2 and isinstance(lead.memory_v2, dict):
                ep = lead.memory_v2.get("episodic", {})
                if ep.get("preferred_course"):
                    program_or_topic = ep.get("preferred_course")
            if lead.data and isinstance(lead.data, dict):
                tt = lead.data.get("topic_tracker", {})
                if tt.get("active_program"):
                    program_or_topic = tt.get("active_program")
                elif tt.get("active_topic"):
                    program_or_topic = tt.get("active_topic")

            # Resolve intent / topic summary from message
            intent_summary = "Candidate Inquiry"
            msg_lower = (message or "").lower()
            if any(w in msg_lower for w in ["syllabus", "curriculum", "modules", "topics", "content", "what will i learn"]):
                intent_summary = "Curriculum & Syllabus Inquiry"
            elif any(w in msg_lower for w in ["project", "projects", "capstone", "portfolio"]):
                intent_summary = "Projects & Hands-on Practice"
            elif any(w in msg_lower for w in ["fee", "fees", "cost", "price", "emi", "discount", "scholarship"]):
                intent_summary = "Fee & Pricing Details"
            elif any(w in msg_lower for w in ["duration", "how long", "timeline", "months", "weeks", "batch schedule"]):
                intent_summary = "Course Duration & Schedule"
            elif any(w in msg_lower for w in ["placement", "job", "salary", "hiring", "package"]):
                intent_summary = "Placement & Career Support"
            elif any(w in msg_lower for w in ["mentor", "mentors", "faculty", "instructor", "who teaches"]):
                intent_summary = "Mentorship & Faculty Inquiry"
            elif any(w in msg_lower for w in ["interested", "join", "enroll", "register", "admission", "buy", "purchase"]):
                intent_summary = "Program Enrollment / High Interest"
            elif any(w in msg_lower for w in ["consultant", "call", "callback", "talk", "speak", "counselor"]):
                intent_summary = "Consultation / Callback Request"

            text = format_conversation_started_notification(
                lead_name=lead.name or "Candidate",
                phone=lead.phone or "Unknown",
                email=lead.email,
                program_or_topic=program_or_topic,
                latest_message=message,
                intent=intent_summary,
                action="Continue the conversation and assist the candidate.",
            )
            from app.services.outbound_queue import get_outbound_queue, QueuePriority
            queue = get_outbound_queue()
            
            group_payload = {
                "group_name": target_group,
                "message": text,
                "lead_id": lead.id,
                "correlation_id": cid,
                "inbound_message_id": inbound_msg_id,
                "inbound_wamid": inbound_msg_id,
                "crm_notification": True,
                "message_type": "CRM_CONVERSATION_STARTED",
            }
            logger.info(f"[{cid}] CONVERSATION_STARTED_EVENT | lead_id={lead.id} | phone={mask_phone(lead.phone)}")
            pushed = queue.push(
                task_type="whatsapp",
                payload=group_payload,
                request_id=request_id or cid,
                priority=QueuePriority.CRM_NOTIFICATION,
            )
            if pushed:
                logger.info(f"[{cid}] CONVERSATION_STARTED_CRM_UPDATE_QUEUED | group={target_group} | lead_id={lead.id}")
            else:
                logger.info(f"[{cid}] CONVERSATION_STARTED_CRM_UPDATE_SUPPRESSED | group={target_group} | lead_id={lead.id}")
            return bool(pushed)
        except Exception as e:
            logger.warning(f"[{request_id}] CONVERSATION_STARTED_CRM_NOTIFY_ERROR | error={e}")
            return False

    # Backward compatibility aliases
    _notify_candidate_reply = _notify_conversation_started
    _notify_crm_group = _notify_conversation_started


    @classmethod
    async def _notify_new_inbound_lead(
        cls,
        db: Any,
        lead: Lead,
        first_message: str,
        request_id: Optional[str] = None,
    ) -> None:
        """
        Send a notification to the Crm Testing group when a new lead is created via inbound message.
        """
        try:
            from app.services.notification_router import (
                CRMNotificationType,
                resolve_crm_notification_group,
                get_notification_correlation_id,
                log_crm_routing,
            )
            target_group = resolve_crm_notification_group(CRMNotificationType.NEW_LEAD)
            cid = get_notification_correlation_id(CRMNotificationType.NEW_LEAD, lead.id, suffix=request_id)
            log_crm_routing(CRMNotificationType.NEW_LEAD, target_group, lead.id, cid)

            phone_display = lead.phone or "Unknown"
            email_line = f"✉️ *Email:*    {lead.email}\n" if lead.email else ""
            text = (
                f"🆕 *NEW INBOUND LEAD*\n"
                f"━━━━━━━━━━━━━━━━━━━━\n\n"
                f"👤 *Name:*    {lead.name or 'Unknown'}\n"
                f"📱 *Phone:*   {phone_display}\n"
                f"{email_line}"
                f"🕐 *Time:*    {_ist_timestamp()}\n"
                f"🌐 *Source:*  {lead.source or 'whatsapp'}\n\n"
                f"📝 *First message:*\n"
                f"{first_message[:200]}\n\n"
                f"📌 *Action:* Please follow up with the lead."
            )
            from app.services.outbound_queue import get_outbound_queue, QueuePriority
            queue = get_outbound_queue()
            
            group_payload = {
                "group_name": target_group,
                "message": text,
                "lead_id": lead.id,
                "correlation_id": cid,
                "crm_notification": True,
                "message_type": "CRM_NOTIFICATION",
            }
            queue.push(
                task_type="whatsapp",
                payload=group_payload,
                request_id=request_id or cid,
                priority=QueuePriority.CONSULTATION,
            )
            logger.info(f"[{cid}] NEW_LEAD_NOTIFY_ENQUEUED | group={target_group} | lead_id={lead.id}")
        except Exception as e:
            logger.warning(f"[{request_id}] CRM group notify new inbound lead enqueue failed: {e}")

    @classmethod
    async def process_incoming_message(
        cls,
        from_number: str,
        message: str,
        is_group: bool = False,
        phone: Optional[str] = None,
        timestamp: Optional[str] = None,
        message_id: Optional[str] = None,
        request_id: Optional[str] = None,
        sequence: int = 0,
    ) -> None:
        """
        Process an incoming WhatsApp message through the admissions AI pipeline.

        FIX-8 Pipeline order:
          1. LAYER 3 group guard
          2. Normalize JID → phone
          3. Acquire distributed DB lock (per phone)
          4. Inbound dedup check (by message_id)
          5. Lead lookup / auto-create
          6. Content-based dedup check
          7. State guards (PAUSED, HANDOFF_ACTIVE)
          8. Gate B: welcome_whatsapp_sent check
          9. Gate C: first-reply activation
          10. *** AIGateway.process_message() *** (all AI logic here)
          11. Persist conversation (with unique message_id constraint)
          12. Send reply via WhatsApp
        """
        from app.database import SessionLocal
        from app.services.metrics import get_metrics_registry
        from app.models import Conversation as _Conversation
        from sqlalchemy.exc import IntegrityError

        if not request_id:
            request_id = f"req_{uuid.uuid4().hex[:12]}"

        logger.info(f"[{request_id}] [CONVERSATION_STARTED] | phone={mask_phone(phone)} | from_number={mask_phone(from_number)}")

        metrics = get_metrics_registry()
        metrics.increment("inbound_whatsapp_count")
        timestamp = datetime.now(tz=timezone.utc).isoformat()

        # ── LAYER 3: Group protection gate (hard stop) ──────────────────────
        if is_group:
            logger.warning(
                f"[{request_id}] AI_PROCESSING_BLOCKED | "
                f"timestamp={timestamp} | from={from_number} | "
                "reason=group_message | decision=discard | next_action=stop_pipeline"
            )
            try:
                db_g = SessionLocal()
                try:
                    from app.services.lifecycle import MessageLifecycleTracker
                    MessageLifecycleTracker.update_lifecycle(db_g, request_id, "MESSAGE_REJECTED", error="group_message")
                finally:
                    db_g.close()
            except Exception:
                pass
            return

        # ── Normalize JID → phone ─────────────────────────────────────────────
        if phone:
            phone = normalize_phone(phone)
            logger.info(
                f"[{request_id}] IDENTITY_RESOLVED | source=bridge_provided | "
                f"jid={from_number} | phone={phone} | candidate_phone_normalized=true"
            )
        else:
            jid_phone = _jid_to_phone(from_number)
            phone = normalize_phone(jid_phone) if jid_phone else jid_phone
            logger.info(
                f"[{request_id}] IDENTITY_RESOLVED | source=jid_extract | "
                f"jid={from_number} | normalized={phone} | candidate_phone_normalized=true"
            )

        logger.info(
            f"[{request_id}] INCOMING_MESSAGE | "
            f"timestamp={timestamp} | phone={phone} | "
            f"preview={message[:80]!r}"
        )

        start_time = time.time()
        lead = None
        typing_heartbeat_task: Optional[asyncio.Task] = None

        db = SessionLocal()
        lock_key = f"lock:user:{phone}"

        async def _run_pipeline():
            nonlocal lead, typing_heartbeat_task
            # ── Acquire Distributed DB Lock FIRST ─────────────────────
            from app.utils.lock_manager import DBLockManager
            if not await DBLockManager.acquire_job_lock(db, lock_key, ttl_seconds=60, timeout_seconds=10):
                logger.warning(
                    f"[{request_id}] CONCURRENT_REQUEST_BLOCKED | "
                    f"phone={phone} | reason=lock_timeout | decision=fallback | next_action=send_fallback_reply"
                )
                try:
                    from app.services.lifecycle import MessageLifecycleTracker
                    MessageLifecycleTracker.update_lifecycle(db, request_id, "MESSAGE_DEFERRED", error="lock_timeout")
                except Exception:
                    pass
                # Send fallback reply on lock timeout to satisfy the Guaranteed Response Policy
                try:
                    reply_to = phone if phone else from_number
                    if reply_to and not reply_to.endswith("@g.us"):
                        from app.services.customer_response_validator import CustomerResponseValidator
                        validated_fallback = _SAFE_FALLBACK
                        if not CustomerResponseValidator.validate(validated_fallback).is_safe:
                            validated_fallback = CustomerResponseValidator.get_safe_fallback("SUPPORT.company")
                        from app.services.outbound_queue import get_outbound_queue, QueuePriority
                        get_outbound_queue().push(
                            task_type="whatsapp",
                            payload={
                                "phone": reply_to,
                                "message": validated_fallback,
                                "lead_id": lead.id if lead else None,
                                "correlation_id": message_id or request_id,
                                "inbound_wamid": message_id or request_id,
                                "message_type": "AI_REPLY",
                                "message_category": "AI_REPLY",
                                "original_message_type": "AI_REPLY",
                                "trigger_source": "inbound_whatsapp_lock_fallback",
                            },
                            request_id=request_id,
                            priority=QueuePriority.USER_REPLY,
                        )
                except Exception:
                    pass
                return

            logger.info(
                f"[{request_id}] LOCK_ACQUIRED | "
                f"phone={phone} | lock_key={lock_key} | "
                f"message_id={message_id or 'N/A'}"
            )

            # Record message lifecycle status - AI_PROCESSING
            try:
                from app.services.lifecycle import MessageLifecycleTracker
                MessageLifecycleTracker.update_lifecycle(db, request_id, "AI_PROCESSING")
            except Exception:
                pass

            # ── Dispatch Early Typing Indicator & Start Periodic Heartbeat ──
            async def _typing_heartbeat_loop(dest_phone: str, inbound_msg_id: Optional[str], req_id: str):
                try:
                    from app.services.whatsapp_client import WhatsAppClient
                    wa = WhatsAppClient()
                    while True:
                        await asyncio.sleep(8.0)
                        await wa.send_typing_indicator(
                            to=dest_phone,
                            is_typing=True,
                            message_id=inbound_msg_id,
                            request_id=req_id,
                        )
                except asyncio.CancelledError:
                    pass
                except Exception as hb_err:
                    logger.debug(f"[{req_id}] Typing indicator heartbeat non-critical error: {hb_err}")

            try:
                from app.services.whatsapp_client import WhatsAppClient
                asyncio.create_task(
                    WhatsAppClient().send_typing_indicator(
                        to=phone,
                        is_typing=True,
                        message_id=message_id,
                        request_id=request_id,
                    )
                )
                if phone and not phone.endswith("@g.us"):
                    typing_heartbeat_task = asyncio.create_task(
                        _typing_heartbeat_loop(phone, message_id, request_id)
                    )
            except Exception as _type_err:
                logger.debug(f"[{request_id}] Early typing indicator dispatch non-blocking error: {_type_err}")

            # ── Inbound Dedup Check by message_id ────────────────────────────
            if message_id:
                existing_conv = crud.get_conversation_by_message_id(db, message_id)
                if existing_conv:
                    metrics.increment("duplicates_ignored_count")
                    logger.info(f"[{request_id}] [DEDUP_CHECK] | message_id={message_id} | reason=message_id_already_processed | decision=discard | next_action=stop_pipeline")
                    try:
                        from app.services.lifecycle import MessageLifecycleTracker
                        MessageLifecycleTracker.update_lifecycle(db, request_id, "MESSAGE_SKIPPED", error="message_id_already_processed")
                    except Exception:
                        pass
                    return

            # ── GATE A: Lead lookup by phone ──────────────────────────────────
            lead = crud.get_lead_by_phone(db, phone, request_id=request_id)

            if not lead:
                logger.info(f"[{request_id}] LEAD_NOT_FOUND | phone={mask_phone(phone)} | trying TeleCRM...")
                from app.services.telecrm_service import TeleCRMService
                telecrm_svc = TeleCRMService()
                crm_lead = await telecrm_svc.get_lead_by_phone(phone)

                if crm_lead:
                    existing_crm_lead = crud.get_lead_by_external_id(db, crm_lead.lead_id)
                    if not existing_crm_lead and crm_lead.phone:
                        existing_crm_lead = crud.get_lead_by_phone(db, crm_lead.phone, request_id=request_id)
                    if existing_crm_lead:
                        lead = existing_crm_lead
                        logger.info(
                            f"[{request_id}] TELECRM_EXISTING_LEAD_REUSED | "
                            f"db_id={lead.id} | lead_id={lead.lead_id}"
                        )
                    else:
                        logger.info(
                            f"[{request_id}] TELECRM_LEAD_RESOLVED | "
                            f"lead_id={crm_lead.lead_id} | name={crm_lead.name!r}"
                        )
                        lead_create = schemas.LeadCreate(
                            lead_id=crm_lead.lead_id,
                            name=crm_lead.name or "WhatsApp Lead",
                            phone=phone,
                            email=crm_lead.email or None,
                            status=crm_lead.status or "Fresh Lead",
                            source=crm_lead.source or "telecrm",
                            data=crm_lead.raw_payload,
                        )
                        lead = crud.create_lead(db, lead_create)
                        lead.welcome_whatsapp_sent = True
                        lead.awaiting_response = False
                        crud.update_conversation_state(db, lead.id, "ACTIVE_CONVERSATION")
                        lead.conversation_state = "ACTIVE_CONVERSATION"
                        db.commit()
                        db.refresh(lead)
                        await cls._notify_new_inbound_lead(db, lead, message, request_id=request_id)
                else:
                    logger.info(
                        f"[{request_id}] UNKNOWN_USER | phone={mask_phone(phone)} | "
                        "creating inbound lead"
                    )
                    lead_id = f"inbound_{phone}_{int(datetime.now(tz=timezone.utc).timestamp())}"
                    lead_create = schemas.LeadCreate(
                        lead_id=lead_id,
                        name="WhatsApp Lead",
                        phone=phone,
                        email=None,
                        status="Fresh Lead",
                        source="whatsapp",
                        data={"created_from": "inbound_whatsapp", "jid": from_number, "phone": phone},
                    )
                    lead = crud.create_lead(db, lead_create)
                    lead.welcome_whatsapp_sent = True
                    lead.awaiting_response = False
                    crud.update_conversation_state(db, lead.id, "ACTIVE_CONVERSATION")
                    lead.conversation_state = "ACTIVE_CONVERSATION"
                    db.commit()
                    db.refresh(lead)
                    await cls._notify_new_inbound_lead(db, lead, message, request_id=request_id)

            # If the lead state was inactive, automatically resume ACTIVE_CONVERSATION
            if lead.conversation_state in ["IDLE", "CLOSED", "FOLLOW_UP"]:
                logger.info(
                    f"[{request_id}] IDLE_RESUME | lead_id={lead.id} | "
                    f"state transitioned from {lead.conversation_state} to ACTIVE_CONVERSATION"
                )
                crud.update_conversation_state(db, lead.id, "ACTIVE_CONVERSATION")
                lead.conversation_state = "ACTIVE_CONVERSATION"
                db.commit()

            # ── Content-based dedup check (5-second window) ───────────────────
            last_conv = (
                db.query(_Conversation)
                .filter(_Conversation.lead_id == lead.id)
                .order_by(_Conversation.timestamp.desc())
                .first()
            )
            if last_conv:
                last_ts = last_conv.timestamp
                if last_ts and last_ts.tzinfo is None:
                    last_ts = last_ts.replace(tzinfo=timezone.utc)
                time_diff = (datetime.now(tz=timezone.utc) - last_ts).total_seconds()
                if last_conv.direction == "incoming" and last_conv.message == message and time_diff < 5.0:
                    if not message_id or last_conv.whatsapp_message_id == message_id:
                        metrics.increment("duplicates_ignored_count")
                        logger.info(
                            f"[{request_id}] [DEDUP_CHECK] | "
                            f"lead_id={lead.id} | reason=duplicate_content_and_id | time_diff={time_diff:.3f}s | decision=discard | next_action=stop_pipeline"
                        )
                        try:
                            from app.services.lifecycle import MessageLifecycleTracker
                            MessageLifecycleTracker.update_lifecycle(db, request_id, "MESSAGE_SKIPPED", error="duplicate_content_and_id")
                        except Exception:
                            pass
                        return
                    else:
                        logger.info(
                            f"[{request_id}] [DEDUP_CHECK] | "
                            f"lead_id={lead.id} | reason=identical_content_different_id | time_diff={time_diff:.3f}s | action=allow"
                        )

            logger.info(
                f"[{request_id}] LEAD_FOUND | lead_id={lead.id} | name={lead.name!r} | "
                f"phone={mask_phone(phone)} | welcome_sent={lead.welcome_whatsapp_sent} | "
                f"state={lead.conversation_state} | awaiting={lead.awaiting_response} | "
                f"handoff_active={getattr(lead, 'handoff_active', False)}"
            )

            t0 = time.perf_counter()
            logger.info(f"[{request_id}] DIAG_STALL | time_since_lead_found={time.perf_counter() - t0:.6f}s | stage=LEAD_FOUND_start")

            # ── Refactored State guards ───────────────────────────────────────
            is_paused = (lead.conversation_state == "PAUSED") or getattr(lead, "handoff_active", False) or (lead.conversation_state == "HANDOFF_ACTIVE")
            
            if is_paused:
                reason = lead.handoff_reason or "unknown"
                reason_lower = reason.lower()
                
                # Check for expired handoff pause (exceeding configured hours)
                is_expired = False
                if lead.handoff_started_at:
                    started_at = lead.handoff_started_at.replace(tzinfo=timezone.utc) if lead.handoff_started_at.tzinfo is None else lead.handoff_started_at
                    elapsed = datetime.now(tz=timezone.utc) - started_at
                    if elapsed > timedelta(hours=settings.HANDOFF_TIMEOUT_HOURS):
                        is_expired = True
                elif lead.handoff_at:
                    started_at = lead.handoff_at.replace(tzinfo=timezone.utc) if lead.handoff_at.tzinfo is None else lead.handoff_at
                    elapsed = datetime.now(tz=timezone.utc) - started_at
                    if elapsed > timedelta(hours=settings.HANDOFF_TIMEOUT_HOURS):
                        is_expired = True
                
                # Classification: System/infrastructure/timeout issues or consultation continuation
                is_manual_lock = reason in ("MANUAL_COUNSELOR_LOCK", "EXPLICIT_LEGAL_ESCALATION", "HUMAN_TAKEOVER")
                is_infra_failure = (
                    "failed" in reason_lower or 
                    "timeout" in reason_lower or 
                    "circuit_breaker" in reason_lower or 
                    "kms_not_ready" in reason_lower or
                    "fallback" in reason_lower or
                    "consecutive" in reason_lower or
                    reason == "unknown" or
                    not getattr(lead, "handoff_active", False) or
                    reason == "pipeline_retrieval_failed" or
                    reason == "qa_grounding_failed" or
                    reason == "qa_validation_failed"
                )
                
                if is_expired or is_infra_failure or not is_manual_lock:
                    logger.info(
                        f"[{request_id}] STATE_GUARD_RESUME | lead_id={lead.id} | "
                        f"reason={reason} | is_expired={is_expired} | action=resume_and_process"
                    )
                    from app.services.handoff_lifecycle import HandoffLifecycle
                    HandoffLifecycle.complete(db, lead, request_id)
                    db.refresh(lead)
                else:
                    # Active manual counselor lock (legal issue, explicit human takeover)
                    logger.info(
                        f"[{request_id}] PIPELINE_BLOCKED | lead_id={lead.id} | "
                        f"reason=manual_counselor_lock | handoff_reason={reason} | decision=discard"
                    )
                    try:
                        from app.services.lifecycle import MessageLifecycleTracker
                        MessageLifecycleTracker.update_lifecycle(db, request_id, "MESSAGE_SKIPPED", error=f"handoff_active:{reason}")
                    except Exception:
                        pass
                    return

            logger.info(f"[{request_id}] DIAG_STALL | time_since_lead_found={time.perf_counter() - t0:.6f}s | stage=state_guards_checked")

            # ── GATE B: Was the lead ever greeted? ────────────────────────────
            if not lead.welcome_whatsapp_sent:
                logger.info(
                    f"[{request_id}] PRE_GREETING_MESSAGE | lead_id={lead.id} | "
                    "activating_conversation=True"
                )
                crud.mark_welcome_whatsapp_sent(db, lead.id)
                crud.set_awaiting_response(db, lead.id, False)
                crud.update_conversation_state(db, lead.id, "ACTIVE_CONVERSATION")
                lead.welcome_whatsapp_sent = True
                lead.awaiting_response = False
                lead.conversation_state = "ACTIVE_CONVERSATION"

            logger.info(f"[{request_id}] DIAG_STALL | time_since_lead_found={time.perf_counter() - t0:.6f}s | stage=gate_b_checked")

            # ── GATE C: First reply / state resumption — activate conversation ───
            # Update last_customer_message_at for Meta 24h session window tracking
            now_inbound = datetime.now(tz=timezone.utc)
            lead.last_customer_message_at = now_inbound
            db.commit()

            # Session window is now OPEN
            logger.info(f"[{request_id}] WHATSAPP_SESSION_WINDOW_OPENED | lead_id={lead.id} | phone={mask_phone(lead.phone)} | correlation_id={request_id}")
            logger.info(f"[{request_id}] FOLLOWUP_SESSION_WINDOW_REOPENED | lead_id={lead.id} | session_window=OPEN | correlation_id={request_id}")

            # Wake and evaluate followup scheduler immediately for this lead
            try:
                from app.services.followup_scheduler import get_followup_scheduler, FollowupScheduler
                get_followup_scheduler().wake()
                asyncio.create_task(FollowupScheduler.evaluate_lead_followups(lead.id))
            except Exception as wake_err:
                logger.warning(f"[{request_id}] Failed to wake followup scheduler on session open: {wake_err}")

            # Broadcast live update to connected WebSocket clients
            try:
                from app.websocket_manager import manager
                asyncio.create_task(
                    manager.broadcast({
                        "type": "lead_update",
                        "event": "STATUS_UPDATE",
                        "data": {
                            "lead_id": lead.id,
                            "phone": lead.phone,
                            "session_window": "OPEN",
                        }
                    })
                )
            except Exception as ws_err:
                logger.warning(f"[{request_id}] Error broadcasting WebSocket session open: {ws_err}")

            # P1-2, P1-3: Dedicated Opt-Out Classifier
            clean_msg_lower = (message or "").strip().lower()
            strict_optout_patterns = [
                r"^\s*stop\s*$",
                r"^\s*unsubscribe\s*$",
                r"^\s*remove\s+me\s*$",
                r"\bdo\s+not\s+(?:message|contact|call)\s+me\b",
                r"\bdont\s+(?:message|contact|call)\s+me\b",
                r"\bopt\s*out\b",
                r"\bstop\s+(?:messaging|contacting)\s+me\b",
                r"\bplease\s+unsubscribe\b",
            ]
            is_opt_out = any(re.search(pat, clean_msg_lower) for pat in strict_optout_patterns)
            if is_opt_out:
                crud.mark_marketing_opted_out(db, lead.id)
                if re.match(r"^\s*(stop|unsubscribe)\s*$", clean_msg_lower):
                    lead.opted_out = True
                    lead.opted_out_at = now_inbound
                try:
                    from app.services.consent_service import ConsentService
                    from app.services.followup_scheduler import FollowupScheduler
                    from app.services.onboarding_workflow import OnboardingWorkflow
                    ConsentService.record_opt_out(
                        db,
                        lead.id,
                        opt_out_type="global" if getattr(lead, "opted_out", False) else "marketing",
                        reason="candidate_replied_opt_out",
                    )
                    FollowupScheduler.cancel_initial_followups(db, lead.id, reason="candidate_opted_out")
                    FollowupScheduler.cancel_post_conversation_followups(db, lead.id, reason="candidate_opted_out")
                    FollowupScheduler.cancel_memory_followup(db, lead.id, reason="candidate_opted_out")
                    crud.cancel_all_lead_followup_sequences(db, lead.id, reason="candidate_opted_out")
                    OnboardingWorkflow.on_followups_stopped_or_completed(
                        db, lead, reason="candidate_opted_out", channel="whatsapp", request_id=request_id
                    )
                    db.commit()
                except Exception as _fu_cancel_err:
                    logger.warning(f"[{request_id}] FOLLOWUP_CANCEL_ERROR | lead_id={lead.id} | error={_fu_cancel_err}")
                logger.info(f"[{request_id}] CANDIDATE_OPTED_OUT | lead_id={lead.id} | message={message!r}")

            if lead.awaiting_response or lead.conversation_state in ["NEW", "GREETING_SENT", "WAITING_FOR_REPLY", "NEW_LEAD", "WAITING_FOR_CANDIDATE_REPLY", "IDLE", "CLOSED", "FOLLOW_UP", "EXPIRED"]:
                logger.info(
                    f"[{request_id}] STATE_TRANSITION | lead_id={lead.id} | "
                    "next_state=ACTIVE_CONVERSATION"
                )
                prev_st = lead.conversation_state
                crud.set_awaiting_response(db, lead.id, False)
                crud.update_conversation_state(db, lead.id, "ACTIVE_CONVERSATION")
                lead.awaiting_response = False
                lead.conversation_state = "ACTIVE_CONVERSATION"

                # If returning from inactive/idle/closed state, increment version to invalidate old schedules
                if prev_st in ["IDLE", "CLOSED", "EXPIRED", "FOLLOW_UP"]:
                    crud.increment_lead_conversation_version(db, lead.id)

                db.commit()

            if not is_opt_out:
                # Unconditionally cancel pending initial, post-conversation, memory, status,
                # and awareness follow-ups on any inbound candidate reply regardless of current conversation_state.
                try:
                    from app.services.followup_scheduler import FollowupScheduler
                    from app.services.onboarding_workflow import OnboardingWorkflow
                    FollowupScheduler.cancel_initial_followups(db, lead.id, reason="candidate_replied")
                    FollowupScheduler.cancel_post_conversation_followups(db, lead.id, reason="candidate_replied")
                    FollowupScheduler.cancel_memory_followup(db, lead.id, reason="candidate_active")
                    crud.cancel_all_lead_followup_sequences(db, lead.id, reason="candidate_replied")
                    OnboardingWorkflow.on_followups_stopped_or_completed(
                        db, lead, reason="candidate_replied", channel="whatsapp", request_id=request_id
                    )
                    db.commit()
                except Exception as _fu_cancel_err:
                    logger.warning(f"[{request_id}] FOLLOWUP_CANCEL_ERROR | lead_id={lead.id} | error={_fu_cancel_err}")

                try:
                    crud.mark_awareness_replied(db, lead.id)
                except Exception as _aw_rep_err:
                    logger.warning(f"[{request_id}] MARK_AWARENESS_REPLIED_ERROR | lead_id={lead.id} | error={_aw_rep_err}")

            logger.info(f"[{request_id}] DIAG_STALL | time_since_lead_found={time.perf_counter() - t0:.6f}s | stage=gate_c_checked")

            # ── Update lead memory timestamp ──────────────────────────────────
            crud.update_last_message_time(db, lead.id)

            # ── PART 3 & 31: ONE CRM Updates notification when conversation starts ──
            if not is_opt_out and lead.conversation_started_notified_at is None:
                try:
                    await cls._notify_conversation_started(
                        db=db,
                        lead=lead,
                        message=message,
                        request_id=request_id,
                        inbound_message_id=message_id,
                    )
                except Exception as notif_err:
                    logger.warning(f"[{request_id}] CONVERSATION_STARTED_NOTIFY_ERROR | error={notif_err}")

            logger.info(f"[{request_id}] DIAG_STALL | time_since_lead_found={time.perf_counter() - t0:.6f}s | stage=calling_ai_gateway")

            # ── AI Gateway Processing (all AI logic here) ─────────────────────
            from app.services.ai_gateway import AIGateway
            ai_response = await AIGateway.process_message(
                db=db,
                lead=lead,
                message=message,
                message_id=message_id,
                request_id=request_id,
                channel="whatsapp",
            )

            # Mark message lifecycle as AI_FINALIZED transactionally
            try:
                from app.services.lifecycle import MessageLifecycleTracker
                MessageLifecycleTracker.update_lifecycle(db, request_id, "AI_FINALIZED")
            except Exception:
                pass

            # ── Single Final Answer Idempotency Check ─────────────────────
            inbound_key = message_id or request_id
            is_first_final = crud.record_inbound_final_answer(
                db,
                inbound_wamid=inbound_key,
                answer_version=1,
                conversation_id=lead.id,
                answer_status="AI_FINALIZED"
            )
            if not is_first_final:
                logger.warning(
                    f"[{request_id}] DUPLICATE_FINAL_ANSWER_SUPPRESSED | inbound_wamid={inbound_key} | action=drop"
                )
                try:
                    from app.services.lifecycle import MessageLifecycleTracker
                    MessageLifecycleTracker.update_lifecycle(db, request_id, "MESSAGE_SKIPPED", error="duplicate_final_answer")
                except Exception:
                    pass
                return

            # ── Persist conversation (unique message_id constraint) ────────────
            try:
                crud.create_conversation(
                    db,
                    schemas.ConversationCreate(
                        lead_id=lead.id,
                        message=message,
                        response=ai_response.response,
                        direction="incoming",
                        whatsapp_message_id=message_id,
                        prompt_version=AIGateway.PROMPT_VERSION,
                    ),
                )
                logger.info(
                    f"[{request_id}] MESSAGE_SAVED | lead_id={lead.id} | "
                    f"version={AIGateway.PROMPT_VERSION}"
                )
            except IntegrityError:
                db.rollback()
                metrics.increment("duplicates_ignored_count")
                logger.warning(
                    f"[{request_id}] DUPLICATE_DB_INSERT_PREVENTED | "
                    f"message_id={message_id} | action=discard_reply"
                )
                try:
                    from app.services.lifecycle import MessageLifecycleTracker
                    MessageLifecycleTracker.update_lifecycle(db, request_id, "MESSAGE_SKIPPED", error="duplicate_db_insert")
                except Exception:
                    pass
                return

            # Mark message lifecycle as OUTBOUND_QUEUED
            try:
                from app.services.lifecycle import MessageLifecycleTracker
                MessageLifecycleTracker.update_lifecycle(db, request_id, "OUTBOUND_QUEUED")
            except Exception:
                pass

            # Check if watchdog has already set lifecycle status to FAILED
            try:
                from app.models import MessageLifecycle
                lifecycle_rec = db.query(MessageLifecycle).filter(MessageLifecycle.request_id == request_id).first()
                if lifecycle_rec and lifecycle_rec.status == "FAILED":
                    logger.warning(
                        f"[{request_id}] LATE_ARRIVING_REPLY_DROPPED | "
                        f"lifecycle status is FAILED | action=drop"
                    )
                    try:
                        from app.services.lifecycle import MessageLifecycleTracker
                        MessageLifecycleTracker.update_lifecycle(db, request_id, "MESSAGE_FAILED", error="late_arriving_reply_dropped")
                    except Exception:
                        pass
                    return
            except Exception as e:
                logger.warning(f"[{request_id}] LIFECYCLE_CHECK_ERROR | error={e}")

            # ── Enqueue AI reply to candidate ─────────────────────────────────
            from app.services.customer_response_validator import CustomerResponseValidator
            from app.services.output_guardrail import OutputGuardrail
            
            raw_reply = ai_response.response
            guardrail_res = OutputGuardrail.sanitize(
                raw_reply,
                user_question=message,
                request_id=request_id
            )
            final_reply_text = guardrail_res.text
            if not final_reply_text:
                final_reply_text = CustomerResponseValidator.get_safe_fallback(intent_path="", user_question=message)

            # Stale response check: If a newer message has arrived from this user, suppress old reply
            from app.api.webhooks import get_user_queue_manager
            queue_mgr = get_user_queue_manager()
            if not queue_mgr.is_latest_request(phone, request_id):
                logger.warning(
                    f"[{request_id}] STALE_RESPONSE_SUPPRESSED | phone={phone} | "
                    f"newer message has superseded this generation | action=drop"
                )
                return

            from app.services.outbound_queue import get_outbound_queue, QueuePriority
            queue = get_outbound_queue()
            
            queue_payload = {
                "phone": phone,
                "message": final_reply_text,
                "lead_id": lead.id,
                "correlation_id": message_id or request_id,
                "inbound_wamid": message_id or request_id,
                "message_type": "AI_REPLY",
                "message_category": "AI_REPLY",
                "original_message_type": "AI_REPLY",
                "trigger_source": "inbound_whatsapp_reply",
            }
            
            push_success = queue.push(
                task_type="whatsapp",
                payload=queue_payload,
                request_id=request_id,
                priority=QueuePriority.USER_REPLY,
            )

            # Stop typing heartbeat as soon as outbound response is queued
            if typing_heartbeat_task and not typing_heartbeat_task.done():
                typing_heartbeat_task.cancel()

            if not push_success:
                logger.error(
                    f"[{request_id}] OUTBOUND_PERSISTENCE_FAILED | "
                    f"lead_id={lead.id} | to={phone} | action=abort_pipeline"
                )
                logger.error(
                    f"[{request_id}] PIPELINE_FAILED | "
                    f"stage=outbound_enqueue | error=outbound_persistence_failed"
                )
                try:
                    from app.services.lifecycle import MessageLifecycleTracker
                    MessageLifecycleTracker.update_lifecycle(db, request_id, "MESSAGE_FAILED", error="outbound_persistence_failed")
                except Exception:
                    pass
                return

            logger.info(
                f"[{request_id}] OUTBOUND_QUEUE_DEPTH | "
                f"depth={len(queue._priority_queue)} | "
                f"phone={phone} | lead_id={lead.id}"
            )
            logger.info(
                f"[{request_id}] [QUEUE_ENQUEUED] | lead_id={lead.id} | "
                f"to={phone} | type=AI | sentiment={ai_response.sentiment}"
            )

            total_latency = int((time.time() - start_time) * 1000)
            logger.info(
                f"[{request_id}] PIPELINE_COMPLETED | "
                f"phone={phone} | "
                f"lead_id={lead.id} | "
                f"message_id={message_id or 'N/A'} | "
                f"total_latency_ms={total_latency}"
            )

        pipeline_task = asyncio.create_task(_run_pipeline())
        watchdog_timeout = getattr(settings, "WATCHDOG_TIMEOUT_SECONDS", 15.0)
        stall_timeout = 15.0
        
        # Initialize progress tracking
        from app.utils.progress_tracker import start_request_tracking, get_request_times
        start_request_tracking(request_id)
        
        try:
            # ── Response Watchdog: Progress-aware polling loop ────────────────
            while not pipeline_task.done():
                await asyncio.sleep(0.2)
                
                now = time.time()
                start_t, last_activity = get_request_times(request_id)
                time_since_progress = now - last_activity
                time_elapsed = now - start_t
                
                # Check stall condition
                if time_since_progress > stall_timeout:
                    logger.error(
                        f"[{request_id}] WATCHDOG_STALL_TIMEOUT | pipeline stalled for {time_since_progress:.1f}s | "
                        f"limit={stall_timeout}s | raising TimeoutError"
                    )
                    raise asyncio.TimeoutError("Pipeline stalled")
                
                # Check absolute hard watchdog timeout condition (NO progress extensions)
                if time_elapsed > watchdog_timeout:
                    logger.error(
                        f"[{request_id}] WATCHDOG_TIMEOUT | pipeline exceeded hard deadline of {watchdog_timeout}s | "
                        f"elapsed={time_elapsed:.1f}s | raising TimeoutError"
                    )
                    raise asyncio.TimeoutError("Pipeline exceeded hard limit")
            
            # If task completed, await it to propagate any exceptions
            await pipeline_task
            
        except asyncio.TimeoutError:
            # Check if AI processing already finalized transactionally — if so, watchdog loses ownership
            from app.services.lifecycle import MessageLifecycleTracker
            check_db = db
            try:
                if not db or not db.is_active or db.bind is None:
                    check_db = SessionLocal()
            except Exception:
                check_db = SessionLocal()
            persisted_status = MessageLifecycleTracker.get_lifecycle_status(check_db, request_id)
            if check_db is not db:
                check_db.close()

            if persisted_status in ("AI_FINALIZED", "OUTBOUND", "OUTBOUND_QUEUED", "OUTBOUND_SENDING", "OUTBOUND_SENT", "SENT", "DELIVERED", "COMPLETED"):
                logger.info(
                    f"[{request_id}] WATCHDOG_DEOWNED | status={persisted_status} | "
                    f"AI response already finalized/outbound, watchdog permanently relinquishing ownership"
                )
                return

            logger.error(
                f"[{request_id}] WATCHDOG_TIMEOUT | pipeline execution exceeded {watchdog_timeout}s limit | "
                f"phone={phone} | from={from_number} | generating fallback"
            )
            metrics.increment("llm_failures_count")
            
            # Explicitly cancel the underlying task to prevent orphaned execution
            pipeline_task.cancel()
            try:
                await pipeline_task
            except asyncio.CancelledError:
                logger.info(f"[{request_id}] WATCHDOG_TASK_CANCELLED | successfully cancelled underlying pipeline task")
            except Exception as e:
                logger.warning(f"[{request_id}] WATCHDOG_TASK_CLEANUP_ERR | error={e}")
            
            # Update lifecycle to FAILED
            try:
                lifecycle_db = db
                try:
                    if not db or not db.is_active or db.bind is None:
                        lifecycle_db = SessionLocal()
                except Exception:
                    lifecycle_db = SessionLocal()
                MessageLifecycleTracker.update_lifecycle(lifecycle_db, request_id, "FAILED", error="WATCHDOG_TIMEOUT")
                if lifecycle_db is not db:
                    lifecycle_db.close()
            except Exception:
                pass
                
            # Send domain-aware fallback reply directly via OutboundQueue
            try:
                reply_to = phone if phone else from_number
                if reply_to and not reply_to.endswith("@g.us"):
                    from app.services.customer_response_validator import CustomerResponseValidator
                    fallback_text = CustomerResponseValidator.get_safe_fallback(
                        intent_path="COURSE.catalog" if any(w in message.lower() for w in ["course", "program", "syllabus", "sql", "analytics"]) else "SUPPORT.company",
                        user_question=message
                    )
                    if lead and getattr(lead, "consultation_requested", False):
                        fallback_text = (
                            "Thank you for your message! Rest assured, our Senior Data Consultant will be in touch with you shortly. "
                            "Feel free to ask any other questions about our curriculum in the meantime! 😊"
                        )
                    from app.services.outbound_queue import get_outbound_queue, QueuePriority
                    get_outbound_queue().push(
                        task_type="whatsapp",
                        payload={
                            "phone": reply_to,
                            "message": fallback_text,
                            "lead_id": lead.id if lead else None,
                            "correlation_id": message_id or request_id,
                            "inbound_wamid": message_id or request_id,
                            "message_type": "AI_REPLY",
                            "message_category": "AI_REPLY",
                            "original_message_type": "AI_REPLY",
                            "trigger_source": "inbound_whatsapp_watchdog_fallback",
                        },
                        request_id=request_id,
                        priority=QueuePriority.USER_REPLY,
                    )
                    logger.info(f"[{request_id}] WATCHDOG_FALLBACK_QUEUED | to={reply_to} | source=watchdog")
            except Exception as fe:
                logger.error(f"[{request_id}] WATCHDOG_FALLBACK_FAILED | could not queue watchdog fallback: {fe}")

        except Exception as e:
            metrics.increment("llm_failures_count")
            
            # Extract component details for diagnostic logging
            err_type = type(e).__name__
            err_msg = str(e)
            
            logger.error(
                f"[{request_id}] MESSAGE_PIPELINE_FAILED | "
                f"error_type={err_type} | error={err_msg} | "
                f"phone={phone} | lead_id={lead.id if lead else None}\n"
                f"{traceback.format_exc()}"
            )

            # Record message lifecycle status - FAILED
            try:
                from app.services.lifecycle import MessageLifecycleTracker
                lifecycle_db = db
                if not lifecycle_db or not lifecycle_db.is_active:
                    lifecycle_db = SessionLocal()
                MessageLifecycleTracker.update_lifecycle(lifecycle_db, request_id, "FAILED", error=f"{err_type}:{err_msg}")
                if lifecycle_db is not db:
                    lifecycle_db.close()
            except Exception:
                pass

            # Fallback reply — always respond, never leave candidate hanging
            try:
                reply_to = phone if phone else from_number
                if reply_to and not reply_to.endswith("@g.us"):
                    fallback_text = _SAFE_FALLBACK
                    if lead and getattr(lead, "consultation_requested", False):
                        fallback_text = (
                            "I apologize, I'm having a brief technical issue right now. 😊\n\n"
                            "Rest assured, our Senior Data Consultant will be in touch with you shortly. "
                            "Thank you for your patience!"
                        )
                    from app.services.customer_response_validator import CustomerResponseValidator
                    if not CustomerResponseValidator.validate(fallback_text).is_safe:
                        fallback_text = CustomerResponseValidator.get_safe_fallback("SUPPORT.company")
                    from app.services.outbound_queue import get_outbound_queue, QueuePriority
                    get_outbound_queue().push(
                        task_type="whatsapp",
                        payload={
                            "phone": reply_to,
                            "message": fallback_text,
                            "lead_id": lead.id if lead else None,
                            "correlation_id": message_id or request_id,
                            "inbound_wamid": message_id or request_id,
                            "message_type": "AI_REPLY",
                            "message_category": "AI_REPLY",
                            "original_message_type": "AI_REPLY",
                            "trigger_source": "inbound_whatsapp_exception_fallback",
                        },
                        request_id=request_id,
                        priority=QueuePriority.USER_REPLY,
                    )
                    logger.info(
                        f"[{request_id}] FALLBACK_REPLY_QUEUED | to={reply_to} | "
                        "reason=pipeline_exception"
                    )
            except Exception:
                logger.error(f"[{request_id}] FALLBACK_REPLY_FAILED | could not send error fallback")
        finally:
            if typing_heartbeat_task and not typing_heartbeat_task.done():
                typing_heartbeat_task.cancel()

            # ── Resilient Lock Release and DB Closure ─────────────────────────
            from app.utils.lock_manager import DBLockManager
            release_db = db
            is_closed = False
            try:
                if not db or not db.is_active or db.bind is None:
                    is_closed = True
            except Exception:
                is_closed = True
            
            if is_closed:
                logger.info(f"[{request_id}] DB_CONNECTION_INVALID_ON_CLEANUP | instantiating new session for lock release")
                release_db = SessionLocal()
                
            try:
                DBLockManager.release_job_lock(release_db, lock_key)
            except Exception as le:
                logger.warning(f"[{request_id}] LOCK_RELEASE_FAILED | error={le}")
            finally:
                if release_db is not db:
                    try:
                        release_db.close()
                    except Exception:
                        pass
                try:
                    db.close()
                except Exception:
                    pass
                    
            # Clear progress tracking
            try:
                from app.utils.progress_tracker import clear_progress
                clear_progress(request_id)
            except Exception:
                pass

            logger.info(
                f"[{request_id}] PIPELINE_CLEANUP_COMPLETE | from={from_number} | phone={phone} | "
                f"ts={datetime.now(tz=timezone.utc).isoformat()}"
            )