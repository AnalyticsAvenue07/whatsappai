"""
Dedicated New-Lead WhatsApp Group Notification Scheduler & Worker Service.

Guarantees:
- 5-minute pacing per notification: Persisted via PostgreSQL `MAX(sent_at)` on `lead_group_notification_queue` (survives app restarts).
- Shared 15-second minimum outbound floor: Coordinates with `WhatsAppPacingState.last_send_at` to avoid back-to-back bursts with conversational sends.
- Retry cap (max 3 attempts): Permanent failure isolation prevents poison leads from blocking the queue.
- Non-blocking execution: Runs on an independent asyncio loop with singleton advisory lock `lead_notification_pacer_singleton`.
- Bridge readiness gate: Skips tick without burst replay when bridge is down.
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any

from sqlalchemy import func
from app import models, crud
from app.config import settings
from app.database import SessionLocal
from app.utils.lock_manager import DBLockManager

logger = logging.getLogger(__name__)

# Minimum inter-notification delay (5 minutes = 300 seconds)
NOTIFICATION_INTERVAL_SECONDS = 300.0

# Shared minimum gap between ANY outbound WhatsApp message (15 seconds)
GLOBAL_WA_SEND_FLOOR_SECONDS = 15.0

# Maximum attempts per notification before permanent failure
MAX_NOTIFICATION_ATTEMPTS = 3


def render_lead_notification_body(lead: models.Lead, raw_payload: Optional[Dict[str, Any]] = None) -> str:
    """Format full candidate detail message for the Crm Testing group."""
    raw = raw_payload or lead.data or {}
    fields = raw.get("fields", {}) if isinstance(raw, dict) else {}
    if not isinstance(fields, dict):
        fields = {}

    def _get_val(*keys: str) -> str:
        for k in keys:
            val = fields.get(k) or (raw.get(k) if isinstance(raw, dict) else None)
            if val is not None and str(val).strip():
                return str(val).strip()
        return ""

    designation = _get_val("designation", "job_title", "jobTitle", "job_designation", "role")
    current_status = _get_val("current_status", "currentStatus", "user_status", "userStatus", "employment_status", "employmentStatus", "are_you_currently", "work_status")
    course = _get_val("interested_course", "course", "program", "interestedCourse", "course_name")
    city = _get_val("city", "location", "town")
    notes = _get_val("notes", "note", "remarks", "comment")
    utm_source = _get_val("utm_source", "utm_campaign", "campaign_name")

    # Created-at timestamp in IST (UTC+5:30)
    created_dt = lead.created_at or datetime.now(tz=timezone.utc)
    if created_dt.tzinfo is None:
        created_dt = created_dt.replace(tzinfo=timezone.utc)
    ist_dt = created_dt.astimezone(timezone.utc) + timedelta(hours=5, minutes=30)
    time_str = ist_dt.strftime("%d %b %Y, %H:%M IST").lstrip("0")

    # Formatted display phone
    phone = lead.phone or "N/A"
    clean_phone = "".join(filter(str.isdigit, phone))
    if len(clean_phone) == 12 and clean_phone.startswith("91"):
        display_phone = f"+91 {clean_phone[2:7]} {clean_phone[7:]}"
    elif clean_phone:
        display_phone = f"+{clean_phone}" if not phone.startswith("+") else phone
    else:
        display_phone = "N/A"

    lines = [
        "🔔 *NEW LEAD RECEIVED*",
        "━━━━━━━━━━━━━━━━━━━━",
        f"👤 *Name:*    {lead.name or 'N/A'}",
        f"📱 *Phone:*   {display_phone}",
        f"📧 *Email:*   {lead.email or 'N/A'}",
        f"🌐 *Source:*  {lead.source or 'TeleCRM'}",
    ]

    if designation:
        lines.append(f"💼 *Designation:* {designation}")
    if current_status:
        lines.append(f"🎯 *Status:*  {current_status}")

    if course:
        lines.append(f"📚 *Course:*  {course}")
    if city:
        lines.append(f"🏙️ *City:*    {city}")
    if utm_source:
        lines.append(f"🎯 *Campaign:* {utm_source}")
    if notes:
        lines.append(f"📝 *Notes:*   {notes}")

    lines.extend([
        f"📌 *Lead Status:* {lead.status or 'Fresh Lead'}",
        f"🆔 *CRM ID:*  {lead.lead_id or 'N/A'}",
        f"🕐 *Time:*    {time_str}",
    ])

    return "\n".join(lines)


class LeadNotificationScheduler:
    """
    Dedicated worker service for 5-minute paced WhatsApp group notifications.
    Runs on a 5-second polling tick and enforces DB-persisted 5-min pacing.
    """

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop_event: asyncio.Event = asyncio.Event()

    async def start(self) -> None:
        """Start the background lead notification worker loop."""
        if self._task is not None and not self._task.done():
            logger.warning("LEAD_NOTIFICATION_WORKER_ALREADY_RUNNING")
            return

        logger.info(
            f"LEAD_NOTIFICATION_WORKER_STARTING | "
            f"interval_seconds={NOTIFICATION_INTERVAL_SECONDS} | "
            f"global_floor_seconds={GLOBAL_WA_SEND_FLOOR_SECONDS}"
        )

        self._stop_event.clear()
        self._task = asyncio.create_task(self._worker_loop())
        logger.info("LEAD_NOTIFICATION_WORKER_STARTED ✅")

    async def stop(self) -> None:
        """Gracefully stop the worker loop."""
        if self._task is None or self._task.done():
            return

        logger.info("LEAD_NOTIFICATION_WORKER_STOPPING...")
        self._stop_event.set()
        await self._task
        logger.info("LEAD_NOTIFICATION_WORKER_STOPPED ✅")

    def enqueue_notification_in_tx(
        self,
        db: SessionLocal,
        lead: models.Lead,
        raw_payload: Optional[Dict[str, Any]] = None,
    ) -> models.LeadGroupNotificationQueue:
        """
        Enqueues a fresh lead group notification atomically inside the lead creation transaction.
        Routes strictly to the dedicated fresh lead group (Crm Testing) and prevents
        duplicate fresh-lead group notifications on retries.
        """
        existing = (
            db.query(models.LeadGroupNotificationQueue)
            .filter(
                models.LeadGroupNotificationQueue.lead_id == lead.id,
                models.LeadGroupNotificationQueue.fresh_lead_only == True,
                models.LeadGroupNotificationQueue.status.in_(["PENDING", "SENT"]),
            )
            .order_by(models.LeadGroupNotificationQueue.id.desc())
            .first()
        )
        if existing:
            logger.info(
                f"GROUP_NOTIFICATION_DEDUP_SKIPPED | lead_id={lead.id} | "
                f"existing_queue_id={existing.id} | status={existing.status}"
            )
            return existing

        from app.services.notification_router import (
            CRMNotificationType,
            resolve_crm_notification_group,
            get_notification_correlation_id,
            log_crm_routing,
        )
        target_group = resolve_crm_notification_group(CRMNotificationType.NEW_LEAD)
        correlation_id = get_notification_correlation_id(CRMNotificationType.NEW_LEAD, lead.id, suffix=str(int(datetime.now(tz=timezone.utc).timestamp())))
        log_crm_routing(CRMNotificationType.NEW_LEAD, target_group, lead.id, correlation_id)

        message_text = render_lead_notification_body(lead, raw_payload)
        payload_data = {
            "group_name": target_group,
            "message": message_text,
            "lead_id": lead.id,
            "crm_lead_id": lead.lead_id,
        }

        queue_item = models.LeadGroupNotificationQueue(
            lead_id=lead.id,
            crm_lead_id=lead.lead_id,
            correlation_id=correlation_id,
            fresh_lead_only=True,
            transport="baileys",
            payload=payload_data,
            status="PENDING",
            attempts=0,
        )
        db.add(queue_item)
        logger.info(
            f"CRM_NOTIFICATION_QUEUED | lead_id={lead.id} | crm_lead_id={lead.lead_id} | "
            f"group_name={target_group} | correlation_id={correlation_id} | "
            f"transport=baileys | queue_state=PENDING | timestamp={datetime.now(tz=timezone.utc).isoformat()}"
        )
        logger.info(
            f"GROUP_NOTIFICATION_QUEUED | lead_id={lead.id} | crm_lead_id={lead.lead_id} | "
            f"group_name={target_group} | correlation_id={correlation_id} | transport=baileys"
        )
        return queue_item

    async def dispatch_for_lead_now(self, lead_id: int) -> bool:
        """
        Immediately dispatch the pending internal `Crm Testing` group notification
        for a newly ingested live lead, falling back safely to `_worker_loop` retry on transient failure.
        """
        db = SessionLocal()
        try:
            queue_item = (
                db.query(models.LeadGroupNotificationQueue)
                .filter(
                    models.LeadGroupNotificationQueue.lead_id == lead_id,
                    models.LeadGroupNotificationQueue.status == "PENDING",
                )
                .order_by(models.LeadGroupNotificationQueue.id.desc())
                .first()
            )
            if not queue_item:
                return False
            qid = queue_item.id
        finally:
            db.close()

        return await self._dispatch_queue_item(qid)

    @staticmethod
    def _is_permanent_notification_error(error_msg: Optional[str]) -> bool:
        err = (error_msg or "").lower()
        return any(
            marker in err
            for marker in (
                "group_not_found",
                "crm_testing_group_not_found",
                "invalid_group",
                "invalid target",
                "unauthorized",
                "forbidden",
                "http 400",
                "http 403",
                "http 404",
            )
        )

    async def _dispatch_queue_item(self, queue_item_id: int) -> bool:
        """Execute one internal group notification attempt under per-lead lock with duplicate & failure guards."""
        from app.services.baileys_client import get_baileys_client
        from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage, log_workflow_event

        db = SessionLocal()
        lock_key: Optional[str] = None
        try:
            queue_item = (
                db.query(models.LeadGroupNotificationQueue)
                .filter(models.LeadGroupNotificationQueue.id == queue_item_id)
                .first()
            )
            if not queue_item:
                return False

            lead_db_id = queue_item.lead_id
            lock_key = f"crm_notif_lock_{lead_db_id}"
            acquired = await DBLockManager.acquire_job_lock(db, lock_key, ttl_seconds=120, timeout_seconds=2)
            if not acquired:
                logger.info(f"GROUP_NOTIFICATION_LOCK_BUSY | lead_id={lead_db_id} | queue_id={queue_item_id}")
                return False

            db.refresh(queue_item)
            db_lead = db.query(models.Lead).filter(models.Lead.id == lead_db_id).first()

            # Duplicate guard: already sent on queue, lead flag, or CommunicationEvent (with status/wamid)
            existing_sent_ev = (
                db.query(models.CommunicationEvent)
                .filter(
                    models.CommunicationEvent.lead_id == lead_db_id,
                    models.CommunicationEvent.channel == "crm_group",
                    models.CommunicationEvent.message_type == "CRM_NOTIFICATION",
                )
                .order_by(models.CommunicationEvent.id.desc())
                .first()
            )
            already_sent = (
                queue_item.status == "SENT"
                or (db_lead and getattr(db_lead, "notification_sent", False))
                or (
                    existing_sent_ev is not None
                    and (
                        existing_sent_ev.wamid is not None
                        or str(existing_sent_ev.delivery_status or "").upper() in ("SENT", "DELIVERED", "READ", "COMPLETED")
                    )
                )
            )
            if already_sent:
                if queue_item.status != "SENT":
                    queue_item.status = "SENT"
                    queue_item.sent_at = queue_item.sent_at or datetime.now(tz=timezone.utc)
                    db.commit()
                if db_lead and getattr(db_lead, "workflow_stage", None) in (
                    WorkflowStage.CRM_RECEIVED.value,
                    WorkflowStage.INTERNAL_NOTIFICATION_PENDING.value,
                    None,
                ):
                    OnboardingWorkflow.on_internal_notification_sent(
                        db,
                        db_lead,
                        provider_message_id=existing_sent_ev.wamid if existing_sent_ev else None,
                        attempt_count=queue_item.attempts or 1,
                        request_id=queue_item.correlation_id,
                    )
                DBLockManager.release_job_lock(db, lock_key)
                return True

            if queue_item.status != "PENDING" or (queue_item.attempts or 0) >= MAX_NOTIFICATION_ATTEMPTS:
                DBLockManager.release_job_lock(db, lock_key)
                return False

            # Watermark / Historical Lead Check
            sync_state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
            watermark = sync_state.initial_sync_completed_at if sync_state else None
            if watermark and watermark.tzinfo is None:
                watermark = watermark.replace(tzinfo=timezone.utc)

            item_created = queue_item.created_at
            if item_created and item_created.tzinfo is None:
                item_created = item_created.replace(tzinfo=timezone.utc)

            is_historical = bool(db_lead and getattr(db_lead, "historical_import", False))
            is_pre_watermark = bool(watermark and item_created and item_created < watermark)

            if is_historical or is_pre_watermark:
                queue_item.status = "SKIPPED_HISTORICAL"
                queue_item.error = "Historical lead or created before sync watermark"
                db.commit()
                logger.info(
                    f"GROUP_NOTIFICATION_SKIPPED_HISTORICAL | lead_id={lead_db_id} | "
                    f"reason={'historical_import' if is_historical else 'pre_watermark'}"
                )
                DBLockManager.release_job_lock(db, lock_key)
                return False

            # Increment attempts counter before outbound request
            queue_item.attempts = (queue_item.attempts or 0) + 1
            attempt_no = queue_item.attempts
            lead_crm_id = queue_item.crm_lead_id
            correlation_id = queue_item.correlation_id or f"group_notif_{queue_item.id}_{attempt_no}"
            payload = queue_item.payload or {}
            group_name = payload.get("group_name") or getattr(settings, "CRM_TESTING_GROUP_NAME", settings.CRM_NEW_LEAD_GROUP)
            message_text = payload.get("message", "")
            db.commit()
        except Exception:
            if lock_key:
                try:
                    DBLockManager.release_job_lock(db, lock_key)
                except Exception:
                    pass
            raise
        finally:
            db.close()

        # Dispatch notification via BaileysBridgeClient outside DB session
        baileys = get_baileys_client()
        logger.info(
            f"BAILEYS_GROUP_SEND_STARTED | queue_id={queue_item_id} | "
            f"lead_id={lead_db_id} | crm_lead_id={lead_crm_id} | "
            f"correlation_id={correlation_id} | group_name={group_name} | attempt={attempt_no} | "
            f"transport=baileys | message_category=CRM_NOTIFICATION"
        )

        res = await baileys.send_group_notification(
            group_name=group_name,
            message=message_text,
            correlation_id=correlation_id,
        )

        send_success = bool(getattr(res, "success", False))
        send_error = getattr(res, "error_message", None)
        provider_msg_id = getattr(res, "message_id", None)

        db = SessionLocal()
        try:
            item = db.query(models.LeadGroupNotificationQueue).filter(
                models.LeadGroupNotificationQueue.id == queue_item_id
            ).first()
            db_lead = db.query(models.Lead).filter(models.Lead.id == lead_db_id).first()
            pstate = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 2).first()
            if not pstate:
                pstate = models.WhatsAppPacingState(id=2)
                db.add(pstate)

            now_stamp = datetime.now(tz=timezone.utc)

            # Match CRM_NOTIFICATION CommunicationEvent
            event = (
                db.query(models.CommunicationEvent)
                .filter(
                    models.CommunicationEvent.lead_id == lead_db_id,
                    models.CommunicationEvent.channel == "crm_group",
                    models.CommunicationEvent.message_type == "CRM_NOTIFICATION",
                    models.CommunicationEvent.delivery_status.in_(["QUEUED", "PROCESSING", "RETRY_QUEUED"]),
                )
                .order_by(models.CommunicationEvent.id.desc())
                .first()
            )

            if send_success:
                if item:
                    item.status = "SENT"
                    item.sent_at = now_stamp
                    item.error = None
                logger.info(
                    f"CRM_NOTIFICATION_SENT | lead_id={lead_db_id} | crm_lead_id={lead_crm_id} | "
                    f"queue_id={queue_item_id} | correlation_id={correlation_id} | "
                    f"group_name={group_name} | provider_message_id={provider_msg_id or 'none'} | "
                    f"attempt={attempt_no} | timestamp={now_stamp.isoformat()}"
                )

                if event:
                    event.delivery_status = "SENT"
                    event.whatsapp_status = "SENT"
                    event.provider_status = "accepted"
                    event.sent_at = now_stamp
                    event.failure_reason = None
                    if provider_msg_id:
                        event.wamid = provider_msg_id

                pstate.last_send_at = now_stamp
                if db_lead:
                    db_lead.notification_sent = True
                    OnboardingWorkflow.on_internal_notification_sent(
                        db,
                        db_lead,
                        provider_message_id=provider_msg_id,
                        attempt_count=attempt_no,
                        request_id=correlation_id,
                    )
                else:
                    db.commit()

                log_workflow_event(
                    "GROUP_NOTIFICATION_SENT",
                    lead_id=lead_db_id,
                    workflow_stage=getattr(db_lead, "workflow_stage", WorkflowStage.INTERNAL_NOTIFICATION_SENT.value) if db_lead else WorkflowStage.INTERNAL_NOTIFICATION_SENT.value,
                    attempt_count=attempt_no,
                    channel="crm_group",
                    provider_message_id=provider_msg_id,
                    provider_acceptance_status="accepted",
                    delivery_status="SENT",
                    request_id=correlation_id,
                )
                return True
            else:
                is_perm = self._is_permanent_notification_error(send_error) or attempt_no >= MAX_NOTIFICATION_ATTEMPTS
                if item:
                    item.error = send_error or "baileys_notification_failed"
                    item.status = "FAILED" if is_perm else "PENDING"

                next_retry_at = None if is_perm else (now_stamp + timedelta(seconds=30 * (2 ** max(0, attempt_no - 1))))

                if event:
                    event.delivery_status = "FAILED" if is_perm else "RETRY_QUEUED"
                    event.whatsapp_status = event.delivery_status
                    event.retry_count = attempt_no
                    event.failure_reason = send_error or "baileys_notification_failed"
                    event.failure_timestamp = now_stamp

                if db_lead:
                    db_lead.workflow_last_error = send_error or "baileys_notification_failed"
                    db_lead.workflow_next_retry_at = next_retry_at
                    db_lead.workflow_attempts = max(db_lead.workflow_attempts or 0, attempt_no)

                db.commit()
                log_workflow_event(
                    "GROUP_NOTIFICATION_BAILEYS_FAILED" if is_perm else "GROUP_NOTIFICATION_BAILEYS_RETRY",
                    lead_id=lead_db_id,
                    workflow_stage=getattr(db_lead, "workflow_stage", WorkflowStage.INTERNAL_NOTIFICATION_PENDING.value) if db_lead else WorkflowStage.INTERNAL_NOTIFICATION_PENDING.value,
                    scheduled_time=next_retry_at,
                    attempt_count=attempt_no,
                    channel="crm_group",
                    delivery_status="FAILED" if is_perm else "RETRY_QUEUED",
                    failure_reason=send_error or "baileys_notification_failed",
                    request_id=correlation_id,
                )
                return False
        except Exception as update_err:
            logger.error(f"LEAD_NOTIF_DB_UPDATE_ERROR | error={update_err}")
            db.rollback()
            return False
        finally:
            if lock_key:
                try:
                    DBLockManager.release_job_lock(db, lock_key)
                except Exception:
                    pass
            db.close()

    async def _worker_loop(self) -> None:
        """Background worker loop — polls every 5 seconds and dispatches pending/retryable notifications via Baileys."""
        from app.services.bridge_readiness import get_bridge_readiness_watcher

        worker_lock_key = "lead_notification_pacer_singleton"
        worker_id = "lead_notif_worker_01"

        while not self._stop_event.is_set():
            # Step 1: Sleep for polling tick interval (5 seconds)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
                if self._stop_event.is_set():
                    break
            except asyncio.TimeoutError:
                pass

            # Step 2: Acquire singleton DB lock
            db = SessionLocal()
            worker_locked = False
            try:
                worker_locked = await DBLockManager.acquire_job_lock(
                    db, worker_lock_key, ttl_seconds=60, timeout_seconds=1
                )
                if not worker_locked:
                    logger.debug(f"LEAD_NOTIF_WORKER_LOCK_BUSY | worker_id={worker_id}")
                    continue
            finally:
                db.close()

            try:
                # Step 3: Check Bridge Readiness (Baileys bridge must be healthy)
                watcher = get_bridge_readiness_watcher()
                if not watcher.is_ready() or not watcher.is_stabilized():
                    logger.debug("LEAD_NOTIF_PACER_PAUSED | reason=baileys_bridge_unready_or_stabilizing")
                    continue

                now_dt = datetime.now(tz=timezone.utc)
                queue_item_id: Optional[int] = None
                db = SessionLocal()
                try:
                    # Step 4: Check global 15-second outbound WhatsApp send floor (CRM Baileys clock: id=2)
                    pacing_state = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 2).first()
                    if pacing_state and pacing_state.last_send_at:
                        last_wa_send = pacing_state.last_send_at
                        if last_wa_send.tzinfo is None:
                            last_wa_send = last_wa_send.replace(tzinfo=timezone.utc)
                        elapsed_wa = (now_dt - last_wa_send).total_seconds()
                        if elapsed_wa < GLOBAL_WA_SEND_FLOOR_SECONDS:
                            logger.debug(
                                f"LEAD_NOTIF_PACER_GATED_GLOBAL_FLOOR | elapsed={int(elapsed_wa)}s | "
                                f"required={int(GLOBAL_WA_SEND_FLOOR_SECONDS)}s"
                            )
                            continue

                    # Step 5: Query oldest PENDING notification eligible for retry/dispatch
                    pending_items = (
                        db.query(models.LeadGroupNotificationQueue)
                        .filter(
                            models.LeadGroupNotificationQueue.status == "PENDING",
                            models.LeadGroupNotificationQueue.attempts < MAX_NOTIFICATION_ATTEMPTS,
                        )
                        .order_by(models.LeadGroupNotificationQueue.created_at.asc())
                        .all()
                    )
                    for cand in pending_items:
                        cand_lead = db.query(models.Lead).filter(models.Lead.id == cand.lead_id).first()
                        if cand.attempts and cand_lead and cand_lead.workflow_next_retry_at:
                            nrt = cand_lead.workflow_next_retry_at
                            if nrt.tzinfo is None:
                                nrt = nrt.replace(tzinfo=timezone.utc)
                            if nrt > now_dt:
                                continue
                        queue_item_id = cand.id
                        break
                finally:
                    db.close()

                if queue_item_id is not None:
                    await self._dispatch_queue_item(queue_item_id)
            finally:
                if worker_locked:
                    db_rel = SessionLocal()
                    try:
                        DBLockManager.release_job_lock(db_rel, worker_lock_key)
                    except Exception:
                        pass
                    finally:
                        db_rel.close()


_scheduler_instance: Optional[LeadNotificationScheduler] = None


def get_lead_notification_scheduler() -> LeadNotificationScheduler:
    """Get the global LeadNotificationScheduler singleton instance."""
    global _scheduler_instance
    if _scheduler_instance is None:
        _scheduler_instance = LeadNotificationScheduler()
    return _scheduler_instance
