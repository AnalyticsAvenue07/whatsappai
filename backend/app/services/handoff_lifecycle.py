import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional
from sqlalchemy.orm import Session

from app import crud, models
from app.config import settings
from app.database import SessionLocal

logger = logging.getLogger(__name__)

class HandoffLifecycle:
    """
    Manages transitions in the human handoff lifecycle, including completion,
    channel-aware failure handoffs, and expiration.
    """

    @classmethod
    async def start(
        cls,
        db: Session,
        lead: models.Lead,
        reason: str,
        request_id: str,
        channel: str = "whatsapp",
        query: Optional[str] = None
    ) -> bool:
        """
        Initiates the handoff process. Enforces source isolation:
        Email pipeline failures are logged but isolated from the WhatsApp CRM updates group.
        
        PRODUCTION POLICY: Only customer-explicit sales/handoff signals may start a handoff.
        Allowed handoff reasons: EXPLICIT_CONSULTANT_REQUEST, PURCHASE_INTENT,
                                  ENROLLMENT_INTENT, CALLBACK_REQUEST,
                                  CUSTOMER_COMPLAINT_OR_REPEATED_QA_FAILURES
        Rejected reasons: qa_grounding_or_quality_failed, pipeline_retrieval_failed,
                          REASONING_LEAK, TIMEOUT, or any internal error code.
        """
        # ── POSITIVE ALLOWLIST FOR CANONICAL HANDOFF ──────────────────────────────
        _ALLOWED_HANDOFF_REASONS = {
            "EXPLICIT_CONSULTANT_REQUEST",
            "PURCHASE_INTENT",
            "ENROLLMENT_INTENT",
            "CALLBACK_REQUEST",
            "CUSTOMER_COMPLAINT_OR_REPEATED_QA_FAILURES",
        }
        
        reason_upper = (reason or "").strip().upper()
        is_allowed = (reason_upper in _ALLOWED_HANDOFF_REASONS) or any(
            reason_upper.startswith(ar) for ar in _ALLOWED_HANDOFF_REASONS
        )
        if not is_allowed:
            logger.warning(
                f"HANDOFF_REJECTED | correlation_id={request_id} | lead_id={lead.id} | "
                f"reason={reason!r} | cause=reason_not_in_positive_allowlist | "
                f"action=SUPPRESSED | crm_notification=False"
            )
            return False

        prev_state = lead.conversation_state or "ACTIVE_CONVERSATION"
        
        # 1. Update DB model attributes
        lead.status = "needs_human_followup"
        lead.handoff_active = True
        lead.handoff_reason = reason[:255]
        lead.handoff_at = datetime.now(tz=timezone.utc)
        lead.handoff_started_at = datetime.now(tz=timezone.utc)
        lead.conversation_state = "HANDOFF_ACTIVE"
        
        crud.update_conversation_state(db, lead.id, "HANDOFF_ACTIVE")

        logger.info(
            f"HANDOFF_STARTED | correlation_id={request_id} | lead_id={lead.id} | "
            f"channel={channel} | reason={reason} | prev_state={prev_state} | "
            f"new_state=HANDOFF_ACTIVE | decision=PAUSED"
        )

        # 2. Source Isolation Check: Send WhatsApp CRM alerts only for customer-facing channels
        from app.services.notification_eligibility import NotificationEligibility
        eligible, eligibility_reason = NotificationEligibility.is_eligible(
            lead=lead,
            channel=channel,
            notification_type="pipeline_failure" if "failed" in reason.lower() else "handoff_alert",
            failure_reason=reason
        )

        if not eligible:
            logger.info(
                f"NOTIFICATION_FILTERED | lead_id={lead.id} | channel={channel} | "
                f"source=handoff_started | reason={eligibility_reason} | decision=SKIP"
            )
            return False

        logger.info(
            f"SOURCE_VALIDATED | lead_id={lead.id} | channel={channel} | "
            f"source=handoff_started | decision=ALLOW"
        )

        # Send formatted notification to WhatsApp updates group
        from app.services.whatsapp_service import WhatsAppService
        from app.services.message_types import MessageType
        from app.services.notification_router import (
            CRMNotificationType,
            resolve_crm_notification_group,
            get_notification_correlation_id,
            log_crm_routing,
        )
        
        target_group = resolve_crm_notification_group(CRMNotificationType.HUMAN_HANDOFF)
        cid = get_notification_correlation_id(CRMNotificationType.HUMAN_HANDOFF, lead.id if lead else "unknown", suffix=request_id)
        log_crm_routing(CRMNotificationType.HUMAN_HANDOFF, target_group, lead.id if lead else "unknown", cid)

        now_utc = datetime.now(tz=timezone.utc)
        ist = now_utc + timedelta(hours=5, minutes=30)
        ts_str = ist.strftime("%d %b %Y, %H:%M IST")
        
        trigger_preview = (query or "N/A")[:150]
        email_line = f"✉️ *Email:*    {lead.email}\n" if (lead and lead.email) else ""
        
        notify_text = (
            f"🤝 *HUMAN HANDOFF TRIGGERED*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n\n"
            f"👤 *Name:*    {lead.name or 'Unknown'}\n"
            f"📱 *Phone:*   {lead.phone or 'N/A'}\n"
            f"{email_line}"
            f"🕐 *Time:*    {ts_str}\n"
            f"🆔 *Req ID:*  {cid}\n"
            f"📝 *Reason:*  {reason}\n"
            f"💬 *Trigger:* {trigger_preview}\n\n"
            f"⚠️ AI has been paused. Please arrange a callback."
        )

        try:
            from app.services.outbound_queue import get_outbound_queue, QueuePriority
            payload = {
                "group_name": target_group,
                "message": notify_text,
                "message_type": MessageType.CRM_NOTIFICATION,
                "crm_notification": True,
                "lead_id": lead.id if lead else None,
                "correlation_id": cid,
            }
            get_outbound_queue().push("whatsapp", payload, request_id or cid, priority=QueuePriority.CRM_NOTIFICATION)
            logger.info(f"[{cid}] HANDOFF_NOTIFICATION_QUEUED | group_name={target_group} | lead_id={lead.id if lead else 'N/A'}")
        except Exception as e:
            logger.error(f"[{cid}] Failed to queue WhatsApp handoff notification: {e}")

        return True

    @classmethod
    def complete(cls, db: Session, lead: models.Lead, request_id: str) -> None:
        """
        Resumes AI processing by completing/clearing the handoff state.
        """
        prev_state = lead.conversation_state or "HANDOFF_ACTIVE"
        crud.complete_handoff(db, lead.id)
        
        logger.info(
            f"HANDOFF_COMPLETED | correlation_id={request_id} | lead_id={lead.id} | "
            f"phone={lead.phone} | channel=whatsapp | source={lead.source} | "
            f"prev_state={prev_state} | new_state=ACTIVE_CONVERSATION | decision=RESUMED"
        )
        logger.info(
            f"HANDOFF_RESUMED | correlation_id={request_id} | lead_id={lead.id} | "
            f"phone={lead.phone} | channel=whatsapp | source={lead.source} | "
            f"prev_state={prev_state} | new_state=ACTIVE_CONVERSATION | trigger=manual_complete"
        )

    @classmethod
    def expire(cls, db: Session, lead: models.Lead, request_id: str) -> None:
        """
        Automatically expires a handoff due to consultant inactivity timeout.
        Resumes AI processing.
        """
        prev_state = lead.conversation_state or "HANDOFF_ACTIVE"
        
        # Calculate duration
        duration_hours = 0.0
        if lead.handoff_started_at:
            duration = datetime.now(tz=timezone.utc) - lead.handoff_started_at.replace(tzinfo=timezone.utc)
            duration_hours = duration.total_seconds() / 3600.0

        crud.expire_handoff(db, lead.id)
        
        logger.info(
            f"HANDOFF_EXPIRED | correlation_id={request_id} | lead_id={lead.id} | "
            f"handoff_duration_hours={duration_hours:.2f} | prev_state={prev_state} | "
            f"new_state=ACTIVE_CONVERSATION | decision=RESUMED"
        )
        logger.info(
            f"HANDOFF_RESUMED | correlation_id={request_id} | lead_id={lead.id} | "
            f"phone={lead.phone} | channel=whatsapp | source={lead.source} | "
            f"prev_state={prev_state} | new_state=ACTIVE_CONVERSATION | trigger=timeout_expire"
        )


class HandoffExpiryScanner:
    """
    Background worker that periodically checks the database for timed-out handoffs
    and automatically restores the AI to active conversation status.
    """
    _task: Optional[asyncio.Task] = None
    _running: bool = False

    @classmethod
    def start(cls) -> None:
        if not settings.RUN_HANDOFF_EXPIRY_SCANNER:
            logger.info("HANDOFF_EXPIRY_SCANNER_DISABLED")
            return
        
        cls._running = True
        cls._task = asyncio.create_task(cls._scan_loop())
        logger.info("Handoff Expiry Scanner started background thread loop")

    @classmethod
    def stop(cls) -> None:
        cls._running = False
        if cls._task and not cls._task.done():
            cls._task.cancel()
            logger.info("Handoff Expiry Scanner stopped background loop")

    @classmethod
    async def _scan_loop(cls) -> None:
        while cls._running:
            try:
                await cls.scan_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"HandoffExpiryScanner loop error: {e}", exc_info=True)
            
            # Check every 60 seconds
            await asyncio.sleep(60.0)

    @classmethod
    def _scan_once_sync(cls) -> None:
        db = SessionLocal()
        try:
            now_utc = datetime.now(tz=timezone.utc)
            timeout_limit = now_utc - timedelta(hours=settings.HANDOFF_TIMEOUT_HOURS)
            
            # Query for active handoffs
            active_handoffs = (
                db.query(models.Lead)
                .filter(models.Lead.handoff_active == True)
                .all()
            )
            
            expired_count = 0
            for lead in active_handoffs:
                started_at = lead.handoff_started_at
                if not started_at:
                    started_at = lead.handoff_at or now_utc
                
                # Normalize to offset-aware timezone comparison
                if started_at.tzinfo is None:
                    started_at = started_at.replace(tzinfo=timezone.utc)
                
                if started_at <= timeout_limit:
                    req_id = f"timeout_reset_{uuid_short()}"
                    HandoffLifecycle.expire(db, lead, req_id)
                    expired_count += 1
            
            if expired_count > 0:
                logger.info(f"[HANDOFF_EXPIRY_SCANNER] Expired and reset {expired_count} handoffs.")
        finally:
            db.close()

    @classmethod
    async def scan_once(cls) -> None:
        """
        Finds all leads with handoff_active = True where the handoff_started_at
        exceeds settings.HANDOFF_TIMEOUT_HOURS (executed off the event loop).
        """
        await asyncio.to_thread(cls._scan_once_sync)

def uuid_short() -> str:
    import uuid
    return uuid.uuid4().hex[:8]
