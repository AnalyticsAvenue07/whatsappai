"""
email_conversation_handler.py - Email Conversational AI Handler

This is the email-channel equivalent of MessageHandler (WhatsApp).

Pipeline
--------
 1. Deduplication check (Message-ID + email hash)
 2. Mark email as being processed (lock-before-process)
 3. Thread detection (In-Reply-To / References / Subject fallback)
 4. Lead resolution (email lookup -> auto-create if new)
 5. Conversation state guard (PAUSED / HANDOFF_ACTIVE)
 6. Call AIGateway.process_message(channel="email")
 7. Format response via EmailFormatter
 8. Send reply via EmailService.send_conversational_reply()
 9. Persist conversation record
 10. Update memory + thread state

ARCHITECTURAL GUARANTEE
-----------------------
This handler NEVER calls Groq, KnowledgeService, Planner, or any RAG
component directly.  EVERYTHING goes through AIGateway.process_message().
"""

from __future__ import annotations

import hashlib
import logging
import time
import traceback
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app import crud, schemas
from app.config import settings
from app.database import SessionLocal
from app.services.email_formatter import format_email_response
from app.services.email_service import EmailService
from app.utils.comm_utils import normalize_name, validate_email

logger = logging.getLogger(__name__)

_email_service = EmailService()

# Safe fallback when the AI pipeline fails completely
_EMAIL_FALLBACK_PLAIN = (
    "Thank you for reaching out to Analytics Avenue.\n\n"
    "We have received your message and our team will respond to you shortly.\n\n"
    "For urgent queries, please contact us at support@analyticsavenue.in.\n\n"
    "Warm regards,\n"
    "Analytics Avenue Team"
)


def _build_email_hash(sender_email: str, subject: str, body: str) -> str:
    """SHA-256 of sender+subject+first-500-chars of body for dedup fallback."""
    raw = (sender_email.lower() + subject.lower() + body[:500]).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _normalize_subject(subject: str) -> str:
    """Remove Re:/Fwd: prefixes and normalise whitespace for subject matching."""
    s = subject.strip().lower()
    for prefix in ("re:", "fwd:", "fw:"):
        while s.startswith(prefix):
            s = s[len(prefix):].strip()
    return s


def _extract_sender_name(display_name: str, email: str) -> str:
    """Return a best-effort display name from the From header."""
    if display_name and display_name.strip():
        return normalize_name(display_name.strip())
    local = email.split("@")[0]
    parts = local.replace(".", " ").replace("_", " ").replace("-", " ").split()
    return " ".join(p.capitalize() for p in parts) if parts else "Lead"


class EmailConversationHandler:
    """
    Orchestrates the full email conversational AI pipeline.
    Delegates all AI logic exclusively to AIGateway.process_message().
    """

    @classmethod
    async def process_inbound_email(
        cls,
        sender_email: str,
        sender_name: str,
        subject: str,
        body: str,
        message_id: str,
        in_reply_to: str = "",
        references: str = "",
    ) -> None:
        """
        Entry point called by the IMAP EmailPoller for each new inbound email.

        Parameters
        ----------
        sender_email : From address
        sender_name  : Display name from From header
        subject      : Email subject (raw)
        body         : Plain-text body (reply quotation stripped)
        message_id   : Message-ID header value
        in_reply_to  : In-Reply-To header (may be empty for fresh emails)
        references   : References header chain
        """
        request_id = "email_{}".format(uuid.uuid4().hex[:12])
        start_time = time.time()

        # Validate sender
        if not sender_email or not validate_email(sender_email):
            logger.warning(
                "[{}] EMAIL_RECEIVED_INVALID | sender_email={!r} | discarding".format(
                    request_id, sender_email
                )
            )
            return

        # Skip emails from ourselves (prevent echo loops)
        if sender_email.lower().strip() == settings.SMTP_FROM_EMAIL.lower().strip():
            logger.info(
                "[{}] EMAIL_SELF_SENT_SKIPPED | sender={!r}".format(request_id, sender_email)
            )
            return

        logger.info(
            "[{}] EMAIL_RECEIVED | from={!r} | subject={!r} | msg_id={!r}".format(
                request_id, sender_email, subject[:80], message_id
            )
        )

        email_hash = _build_email_hash(sender_email, subject, body)

        db = SessionLocal()
        lead = None
        thread = None
        try:
            # Deduplication gate
            if crud.is_email_already_processed(db, message_id, email_hash):
                logger.info(
                    "[{}] EMAIL_ALREADY_PROCESSED | msg_id={!r} | discarding".format(
                        request_id, message_id
                    )
                )
                return

            # Mark as processing immediately to prevent concurrent duplicates
            crud.mark_email_processed(
                db,
                message_id=message_id,
                email_hash=email_hash,
                status="processing",
            )
            logger.info("[{}] EMAIL_DEDUP_LOCKED | msg_id={!r}".format(request_id, message_id))

            # Thread detection
            subject_norm = _normalize_subject(subject)

            # Priority 1: In-Reply-To header match
            if in_reply_to:
                thread = crud.get_email_thread_by_message_id(db, in_reply_to)
                if thread:
                    logger.info(
                        "[{}] THREAD_IDENTIFIED | method=in_reply_to | thread_id={}".format(
                            request_id, thread.thread_id
                        )
                    )

            # Priority 2: References chain match
            if not thread and references:
                for ref_id in references.split():
                    thread = crud.get_email_thread_by_message_id(db, ref_id)
                    if thread:
                        logger.info(
                            "[{}] THREAD_IDENTIFIED | method=references | thread_id={}".format(
                                request_id, thread.thread_id
                            )
                        )
                        break

            # Lead resolution
            if thread:
                lead = crud.get_lead(db, thread.lead_id)
                logger.info(
                    "[{}] CONVERSATION_FOUND | lead_id={} | thread_id={}".format(
                        request_id, thread.lead_id, thread.thread_id
                    )
                )

            if not lead:
                lead = crud.get_lead_by_email(db, sender_email)
                if lead:
                    logger.info(
                        "[{}] CONVERSATION_FOUND | lead_id={} | method=email_lookup".format(
                            request_id, lead.id
                        )
                    )
                    # Priority 3: Subject match fallback
                    if not thread:
                        thread = crud.get_email_thread_by_lead_and_subject(
                            db, lead.id, subject_norm
                        )
                        if thread:
                            logger.info(
                                "[{}] THREAD_IDENTIFIED | method=subject_norm | thread_id={}".format(
                                    request_id, thread.thread_id
                                )
                            )

            # Auto-create lead if completely unknown
            if not lead:
                lead_name = _extract_sender_name(sender_name, sender_email)
                logger.info(
                    "[{}] NEW_EMAIL_LEAD | email={!r} | auto_creating".format(
                        request_id, sender_email
                    )
                )
                lead_id_str = "email_{}_{}".format(
                    sender_email.replace("@", "_").replace(".", "_"),
                    int(time.time()),
                )
                lead_create = schemas.LeadCreate(
                    lead_id=lead_id_str,
                    name=lead_name,
                    phone=None,
                    email=sender_email,
                    status="Fresh Lead",
                    source="email",
                    data={
                        "created_from": "inbound_email",
                        "sender_email": sender_email,
                    },
                )
                lead = crud.create_lead(db, lead_create)
                lead.welcome_email_sent = True
                lead.awaiting_response = False
                crud.update_conversation_state(db, lead.id, "ACTIVE_CONVERSATION")
                lead.conversation_state = "ACTIVE_CONVERSATION"
                db.commit()
                db.refresh(lead)
                logger.info(
                    "[{}] NEW_LEAD_CREATED | lead_id={} | email={!r}".format(
                        request_id, lead.id, sender_email
                    )
                )

            # Create thread if new
            if not thread:
                new_thread_id = uuid.uuid4().hex
                thread = crud.create_email_thread(
                    db,
                    lead_id=lead.id,
                    thread_id=new_thread_id,
                    subject=subject,
                    subject_norm=subject_norm,
                    first_message_id=message_id,
                    email_address=sender_email,
                )
                logger.info(
                    "[{}] THREAD_CREATED | thread_id={}".format(request_id, new_thread_id)
                )

            # Update thread with this inbound message ID
            crud.update_email_thread(db, thread, message_id)
            logger.info(
                "[{}] THREAD_UPDATED | thread_id={}".format(request_id, thread.thread_id)
            )

            # ── Email unsubscribe / opt-out detection & reply cancellation ────
            body_check = (body or "").strip().lower()
            import re as _re
            is_email_optout = any(
                _re.search(pat, body_check)
                for pat in (
                    r"^\s*(?:unsubscribe|stop|opt\s*out|remove\s+me)\s*$",
                    r"\bunsubscribe\s+me\b",
                    r"\bdo\s+not\s+(?:email|mail|contact|message)\s+me\b",
                    r"\bstop\s+(?:sending|emailing|messaging)\b",
                )
            )
            if is_email_optout:
                try:
                    from app.services.consent_service import ConsentService
                    ConsentService.record_opt_out(
                        db,
                        lead.id,
                        opt_out_type="marketing",
                        reason="candidate_email_unsubscribe",
                    )
                except Exception as opt_exc:
                    logger.warning("[{}] EMAIL_OPTOUT_RECORD_ERROR | lead_id={} | err={!r}".format(request_id, lead.id, opt_exc))

            # If this lead has active awareness/status/initial follow-up rows, mark them replied/cancelled.
            try:
                updated_count = crud.mark_awareness_replied(db, lead.id)
                if updated_count:
                    logger.info(
                        "[{}] AWARENESS_REPLY_DETECTED | lead_id={} | "
                        "rows_updated={} | sender={!r}".format(
                            request_id, lead.id, updated_count, sender_email
                        )
                    )
            except Exception as aw_exc:
                logger.warning(
                    "[{}] AWARENESS_REPLY_HOOK_ERROR | lead_id={} | error={!r}".format(
                        request_id, lead.id, aw_exc
                    )
                )

            if is_email_optout:
                try:
                    from app.services.followup_scheduler import FollowupScheduler
                    from app.services.onboarding_workflow import OnboardingWorkflow
                    FollowupScheduler.cancel_initial_followups(db, lead.id, reason="candidate_opted_out")
                    FollowupScheduler.cancel_post_conversation_followups(db, lead.id, reason="candidate_opted_out")
                    FollowupScheduler.cancel_memory_followup(db, lead.id, reason="candidate_opted_out")
                    crud.cancel_all_lead_followup_sequences(db, lead.id, reason="candidate_opted_out")
                    OnboardingWorkflow.on_followups_stopped_or_completed(
                        db, lead, reason="candidate_opted_out", channel="email", request_id=request_id
                    )
                    db.commit()
                except Exception:
                    pass
                _finalize_dedup_log(db, message_id, lead.id, thread.thread_id, "opted_out")
                return

            # Candidate replied by email: pause/stop email-dependent & initial follow-ups cleanly
            try:
                from app.services.followup_scheduler import FollowupScheduler
                from app.services.onboarding_workflow import OnboardingWorkflow
                crud.cancel_lead_status_followups(db, lead.id, reason="candidate_replied_email")
                FollowupScheduler.cancel_initial_followups(db, lead.id, reason="candidate_replied_email")
                OnboardingWorkflow.on_followups_stopped_or_completed(
                    db, lead, reason="candidate_replied_email", channel="email", request_id=request_id
                )
            except Exception as rep_err:
                logger.warning("[{}] EMAIL_REPLY_CANCEL_FOLLOWUPS_WARN | lead_id={} | err={!r}".format(request_id, lead.id, rep_err))


            # State guards
            if lead.conversation_state == "PAUSED":
                logger.info(
                    "[{}] EMAIL_PIPELINE_BLOCKED | lead_id={} | reason=PAUSED".format(
                        request_id, lead.id
                    )
                )
                _finalize_dedup_log(db, message_id, lead.id, thread.thread_id, "skipped")
                return

            if getattr(lead, "handoff_active", False):
                logger.info(
                    "[{}] EMAIL_PIPELINE_BLOCKED | lead_id={} | reason=HANDOFF_ACTIVE".format(
                        request_id, lead.id
                    )
                )
                _finalize_dedup_log(db, message_id, lead.id, thread.thread_id, "skipped")
                return

            # Activate conversation state if needed
            if lead.awaiting_response or lead.conversation_state in [
                "NEW", "GREETING_SENT", "WAITING_FOR_REPLY", "NEW_LEAD"
            ]:
                crud.set_awaiting_response(db, lead.id, False)
                crud.update_conversation_state(db, lead.id, "ACTIVE_CONVERSATION")
                lead.awaiting_response = False
                lead.conversation_state = "ACTIVE_CONVERSATION"

            crud.update_last_message_time(db, lead.id)

            # Call AIGateway - THE ONLY AI ENTRY POINT
            from app.services.ai_gateway import AIGateway

            logger.info(
                "[{}] AI_GATEWAY_START | channel=email | lead_id={}".format(
                    request_id, lead.id
                )
            )

            ai_response = await AIGateway.process_message(
                db=db,
                lead=lead,
                message=body,
                message_id=message_id,
                request_id=request_id,
                channel="email",
            )

            logger.info(
                "[{}] AI_GATEWAY_COMPLETE | lead_id={} | sentiment={}".format(
                    request_id, lead.id, ai_response.sentiment
                )
            )

            # Email formatting
            display_name = lead.name or sender_name or ""
            plain_text, html_body = format_email_response(
                ai_response=ai_response.response,
                lead_name=display_name,
                sender_email=sender_email,
                include_greeting=True,
            )

            logger.info(
                "[{}] EMAIL_FORMATTING_COMPLETE | lead_id={} | plain_len={} | html_len={}".format(
                    request_id, lead.id, len(plain_text), len(html_body)
                )
            )

            # Build reply subject
            reply_subject = (
                subject if subject.lower().startswith("re:") else "Re: " + subject
            )

            # Build References header for threading
            existing_refs = thread.references_chain or ""
            if message_id and message_id not in existing_refs:
                reply_references = (existing_refs + " " + message_id).strip()
            else:
                reply_references = existing_refs

            # Send email reply
            logger.info(
                "[{}] EMAIL_SENDING | to={!r} | subject={!r}".format(
                    request_id, sender_email, reply_subject
                )
            )

            sent = await _email_service.send_conversational_reply(
                to_email=sender_email,
                to_name=display_name,
                subject=reply_subject,
                plain_text=plain_text,
                html=html_body,
                in_reply_to=message_id,
                references=reply_references,
                thread_id=thread.thread_id,
            )

            if sent:
                logger.info("[{}] EMAIL_SENT | to={!r}".format(request_id, sender_email))
            else:
                logger.error(
                    "[{}] EMAIL_SEND_FAILED | to={!r}".format(request_id, sender_email)
                )

            # Persist conversation record
            try:
                crud.create_conversation(
                    db,
                    schemas.ConversationCreate(
                        lead_id=lead.id,
                        message=body,
                        response=ai_response.response,
                        direction="incoming",
                        whatsapp_message_id=message_id,
                        prompt_version=AIGateway.PROMPT_VERSION,
                    ),
                )
                logger.info(
                    "[{}] CONVERSATION_SAVED | lead_id={}".format(request_id, lead.id)
                )
            except Exception as conv_err:
                logger.warning(
                    "[{}] CONVERSATION_SAVE_FAILED | error={}".format(request_id, conv_err)
                )

            # Finalize dedup log
            _finalize_dedup_log(
                db, message_id, lead.id, thread.thread_id,
                "processed" if sent else "send_failed",
            )

            total_ms = int((time.time() - start_time) * 1000)
            logger.info(
                "[{}] EMAIL_PIPELINE_COMPLETE | lead_id={} | total_ms={} | sent={}".format(
                    request_id, lead.id, total_ms, sent
                )
            )

        except Exception as e:
            total_ms = int((time.time() - start_time) * 1000)
            logger.error(
                "[{}] EMAIL_PIPELINE_FAILED | sender={!r} | error={}\n{}".format(
                    request_id, sender_email, e, traceback.format_exc()
                )
            )
            # Update dedup log to failed
            try:
                from app.models import InboundEmailLog
                log_entry = (
                    db.query(InboundEmailLog)
                    .filter(InboundEmailLog.message_id == message_id)
                    .first()
                )
                if log_entry:
                    log_entry.status = "failed"
                    log_entry.error = str(e)[:500]
                    db.commit()
            except Exception:
                pass

            # Send fallback email so candidate never left without a response
            try:
                if sender_email and validate_email(sender_email):
                    display_name = lead.name if lead else (sender_name or "")
                    plain_text, html_body = format_email_response(
                        ai_response=_EMAIL_FALLBACK_PLAIN,
                        lead_name=display_name,
                        sender_email=sender_email,
                        include_greeting=True,
                    )
                    reply_subject = (
                        subject if subject.lower().startswith("re:") else "Re: " + subject
                    )
                    await _email_service.send_conversational_reply(
                        to_email=sender_email,
                        to_name=display_name,
                        subject=reply_subject,
                        plain_text=plain_text,
                        html=html_body,
                        in_reply_to=message_id,
                        references=message_id,
                        thread_id="fallback",
                    )
                    logger.info(
                        "[{}] FALLBACK_EMAIL_SENT | to={!r}".format(request_id, sender_email)
                    )
            except Exception:
                logger.error(
                    "[{}] FALLBACK_EMAIL_FAILED | could not send error fallback".format(
                        request_id
                    )
                )

        finally:
            db.close()


def _finalize_dedup_log(
    db,
    message_id: str,
    lead_id: Optional[int],
    thread_id: Optional[str],
    status: str,
) -> None:
    """Update the InboundEmailLog entry with final status."""
    try:
        from app.models import InboundEmailLog
        log_entry = (
            db.query(InboundEmailLog)
            .filter(InboundEmailLog.message_id == message_id)
            .first()
        )
        if log_entry:
            log_entry.status = status
            log_entry.lead_id = lead_id
            log_entry.thread_id = thread_id
            db.commit()
    except Exception as _e:
        logger.warning("DEDUP_LOG_UPDATE_FAILED | error={}".format(_e))
