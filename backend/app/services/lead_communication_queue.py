"""
Lead Communication Queue Service — Production-grade FIFO Outbound Pacing.

Ensures leads fetched from TeleCRM or received via Webhooks are processed
sequentially with a configurable interval (e.g. 5 minutes) between leads to
prevent mass outbound WhatsApp/email bursts.

Architecture & Resilience:
  - Persistent queue table: `lead_communication_queue` (survives restarts)
  - Inter-lead lock: `JobLock`
  - Observability: Structured logging for all queue transitions
"""

from __future__ import annotations

import asyncio
import logging
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from app import crud, models, schemas
from app.config import settings
from app.database import SessionLocal
from app.services.lead_processor import process_new_lead
from app.services.telecrm_service import NormalisedLead
from app.utils.comm_utils import validate_email, mask_phone
from app.utils.lock_manager import DBLockManager


from app.services.whatsapp_client import get_whatsapp_client

logger = logging.getLogger(__name__)


class LeadCommunicationQueueService:
    """
    Service for enqueueing leads and managing the sequential communication worker.
    """

    def __init__(self) -> None:
        self._worker_task: Optional[asyncio.Task] = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self._wake_event: asyncio.Event = asyncio.Event()
        self.max_attempts: int = 3

    async def start(self) -> None:
        """Start the background worker loop."""
        if not settings.COMMUNICATION_QUEUE_ENABLED:
            logger.warning("LEAD_COMMUNICATION_QUEUE_DISABLED | skipping worker start")
            return

        if self._worker_task is not None and not self._worker_task.done():
            logger.warning("LEAD_COMMUNICATION_WORKER_ALREADY_RUNNING")
            return

        logger.info(
            f"LEAD_COMMUNICATION_WORKER_STARTING | "
            f"interval_minutes={settings.COMMUNICATION_INTERVAL_MINUTES} | "
            f"max_parallel={settings.MAX_PARALLEL_COMMUNICATIONS}"
        )

        self._stop_event.clear()
        self._worker_task = asyncio.create_task(self._worker_loop())
        logger.info("LEAD_COMMUNICATION_WORKER_STARTED ✅")

    async def stop(self) -> None:
        """Gracefully stop the background worker loop."""
        if self._worker_task is None or self._worker_task.done():
            return

        logger.info("LEAD_COMMUNICATION_WORKER_STOPPING...")
        self._stop_event.set()
        self._wake_event.set()
        await self._worker_task
        logger.info("LEAD_COMMUNICATION_WORKER_STOPPED ✅")

    def wake(self) -> None:
        self._wake_event.set()

    def enqueue_lead(
        self,
        db_lead_id: int,
        correlation_id: str,
        trigger_source: str = "telecrm_sync",
        next_eligible_send_at: Optional[datetime] = None,
        priority: int = 1,
    ) -> Optional[models.LeadCommunicationQueue]:
        """
        Enqueue a lead into the durable communication queue with Priority Isolation.
        Priority 1 = Fresh Lead (Immediate execution, Highest Priority).
        Priority 2 = Recovery / Historical Task (Low Priority, Time-Gated).
        Idempotent — returns existing entry if already enqueued.
        """
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.warning(
                f"QUEUE_ENQUEUE_SKIPPED | lead_id={db_lead_id} | correlation_id={correlation_id} | "
                f"reason=outbound_automation_disabled | trigger_source={trigger_source}"
            )
            return None

        db = SessionLocal()
        try:
            lead = crud.get_lead(db, db_lead_id)
            if not lead:
                logger.warning(
                    f"QUEUE_ENQUEUE_SKIPPED | lead_id={db_lead_id} | correlation_id={correlation_id} | "
                    f"reason=lead_not_found | trigger_source={trigger_source}"
                )
                return None

            if getattr(lead, "historical_import", False):
                logger.info(
                    f"QUEUE_ENQUEUE_SKIPPED | lead_id={db_lead_id} | correlation_id={correlation_id} | "
                    f"reason=historical_import | trigger_source={trigger_source}"
                )
                return None

            if correlation_id.startswith("notif_greeting_"):
                from app.services.consent_service import resolve_whatsapp_authorization
                wa_consent = resolve_whatsapp_authorization(
                    db,
                    lead,
                    lead_id=db_lead_id,
                    sync_persisted_evidence=True,
                    request_id=correlation_id,
                )
                if not wa_consent.allowed:
                    logger.info(
                        f"QUEUE_ENQUEUE_SKIPPED | lead_id={db_lead_id} | correlation_id={correlation_id} | "
                        f"reason={wa_consent.reason} | trigger_source={trigger_source}"
                    )
                    return None

            entry = crud.enqueue_lead_communication(
                db, db_lead_id, correlation_id,
                next_eligible_send_at=next_eligible_send_at,
                priority=priority,
            )
            depth = crud.get_communication_queue_depth(db)
            now_iso = datetime.now(tz=timezone.utc).isoformat()
            queue_name = "fresh_queue" if priority == 1 else "recovery_queue"

            logger.info(
                f"LEAD_CREATED | lead_id={entry.lead_id} | correlation_id={entry.correlation_id} | "
                f"priority={priority} | trigger_source={trigger_source} | timestamp={now_iso}"
            )
            logger.info(
                f"QUEUE_ADMITTED | lead_id={entry.lead_id} | correlation_id={entry.correlation_id} | "
                f"queue_name={queue_name} | priority={priority} | queue_position={entry.queue_position} | "
                f"worker_id=worker_01 | trigger_source={trigger_source} | queue_depth={depth} | "
                f"next_eligible_send_at={next_eligible_send_at.isoformat() if next_eligible_send_at else 'immediate'} | "
                f"timestamp={now_iso}"
            )

            # Signal worker that a new item is available
            self._wake_event.set()
            return entry

        finally:
            db.close()

    async def _worker_loop(self) -> None:
        """
        Main worker loop — Priority-isolated queue execution:
        Fresh Lead Queue (priority=1) ALWAYS preempts Recovery Queue (priority=2).
        Enforces worker concurrency = 1 via DB lock.
        """
        from app.services.bridge_readiness import get_bridge_readiness_watcher
        from app.services.outbound_pacer import get_outbound_pacer

        now_iso = datetime.now(tz=timezone.utc).isoformat()
        worker_lock_key = "lead_comm_worker_singleton"
        worker_id = "worker_01"
        was_paused_health = False

        # Check for in-flight items that need restart recovery
        db = SessionLocal()
        try:
            processing_items = (
                db.query(models.LeadCommunicationQueue)
                .filter(models.LeadCommunicationQueue.status == "PROCESSING")
                .all()
            )
            for proc_item in processing_items:
                lead = crud.get_lead(db, proc_item.lead_id)
                already_sent = False
                is_uncertain = False
                is_proc_greeting = (proc_item.correlation_id or "").startswith("notif_greeting_") or getattr(proc_item, "task_category", "") == "GREETING"
                if is_proc_greeting:
                    if lead and lead.welcome_whatsapp_sent:
                        already_sent = True
                    else:
                        comm_ev_wa = (
                            db.query(models.CommunicationEvent)
                            .filter(
                                models.CommunicationEvent.lead_id == proc_item.lead_id,
                                models.CommunicationEvent.channel == "whatsapp",
                                models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "WELCOME_MESSAGE", "template"]),
                            )
                            .order_by(models.CommunicationEvent.id.desc())
                            .first()
                        )
                        if comm_ev_wa:
                            st_up = str(comm_ev_wa.delivery_status or "").upper()
                            if comm_ev_wa.wamid or st_up in ("SENT", "DELIVERED", "READ", "COMPLETED", "HELD_FOR_QUALITY_ASSESSMENT"):
                                already_sent = True
                            elif st_up == "UNCERTAIN_TIMEOUT" or (st_up == "PROCESSING" and (proc_item.attempts or 0) > 0):
                                is_uncertain = True

                if already_sent:
                    crud.update_communication_queue_status(db, proc_item.id, status="COMPLETED")
                    logger.info(
                        f"QUEUE_RECOVERED | lead_id={proc_item.lead_id} | correlation_id={proc_item.correlation_id} | "
                        f"comm_event_id=None | retry_count={proc_item.attempts} | queue_position={proc_item.queue_position} | "
                        f"worker_id={worker_id} | action=marked_completed_already_sent | timestamp={now_iso}"
                    )
                elif is_uncertain:
                    crud.update_communication_queue_status(db, proc_item.id, status="UNCERTAIN_TIMEOUT", error="restart_recovery_uncertain_timeout")
                    logger.warning(
                        f"QUEUE_RECOVERED | lead_id={proc_item.lead_id} | correlation_id={proc_item.correlation_id} | "
                        f"comm_event_id=None | retry_count={proc_item.attempts} | queue_position={proc_item.queue_position} | "
                        f"worker_id={worker_id} | action=held_uncertain_timeout_no_resend | timestamp={now_iso}"
                    )
                else:
                    proc_item.status = "PENDING"
                    proc_item.next_eligible_send_at = datetime.now(tz=timezone.utc)
                    db.commit()
                    logger.info(
                        f"QUEUE_RECOVERED | lead_id={proc_item.lead_id} | correlation_id={proc_item.correlation_id} | "
                        f"comm_event_id=None | retry_count={proc_item.attempts} | queue_position={proc_item.queue_position} | "
                        f"worker_id={worker_id} | action=reset_to_pending | timestamp={now_iso}"
                    )
        except Exception as rec_err:
            logger.error(f"QUEUE_RECOVERY_ERROR | error={rec_err}")
        finally:
            db.close()

        while not self._stop_event.is_set():
            # 0. Safety Switch Guard
            if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
                await asyncio.sleep(5.0)
                continue

            # Step 1: Ensure worker concurrency = 1
            db = SessionLocal()
            worker_locked = False
            try:
                worker_locked = await DBLockManager.acquire_job_lock(db, worker_lock_key, ttl_seconds=60, timeout_seconds=1)
                if not worker_locked:
                    logger.debug(f"QUEUE_LOCK_BUSY | worker_id={worker_id} | key={worker_lock_key}")
                    await asyncio.sleep(5.0)
                    continue
            finally:
                db.close()

            try:
                # Step 2: WhatsApp Bridge Status Check (non-blocking for email channel)
                watcher = get_bridge_readiness_watcher()
                if not watcher.is_ready() or not watcher.is_stabilized():
                    if not was_paused_health:
                        remaining_stab = watcher.remaining_stabilization_seconds()
                        logger.info(
                            f"WHATSAPP_BRIDGE_STABILIZING | worker_id={worker_id} | "
                            f"status={watcher.get_status()} | remaining_seconds={int(remaining_stab)} | "
                            "email channel will continue processing independently"
                        )
                        was_paused_health = True
                elif was_paused_health:
                    logger.info(
                        f"WHATSAPP_BRIDGE_READY | worker_id={worker_id} | timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                    )
                    was_paused_health = False

                # Step 3: Fetch next queue item by Priority (Priority 1 = Fresh Lead, Priority 2 = Recovery)
                # Clear wake_event BEFORE querying so concurrent enqueue_lead() calls are never missed.
                self._wake_event.clear()
                db = SessionLocal()
                next_item = None
                earliest_next_eligible = None
                try:
                    next_item = crud.get_next_pending_communication(db)
                    if not next_item:
                        earliest_next_eligible = crud.get_earliest_next_eligible(db)
                finally:
                    db.close()

                if not next_item:
                    if earliest_next_eligible:
                        if earliest_next_eligible.tzinfo is None:
                            earliest_next_eligible = earliest_next_eligible.replace(tzinfo=timezone.utc)
                        wait_secs = max(0.0, (earliest_next_eligible - datetime.now(tz=timezone.utc)).total_seconds())
                        logger.info(
                            f"QUEUE_TIME_GATED | lead_id=None | comm_event_id=None | retry_count=0 | "
                            f"queue_position=0 | worker_id={worker_id} | execution_time=0.0s | "
                            f"next_eligible_send_at={earliest_next_eligible.isoformat()} | "
                            f"waiting_seconds={int(wait_secs)} | timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                        )
                        try:
                            await asyncio.wait_for(self._wake_event.wait(), timeout=min(wait_secs, 15.0))
                        except asyncio.TimeoutError:
                            pass
                    else:
                        logger.info(
                            f"QUEUE_IDLE | lead_id=None | comm_event_id=None | retry_count=0 | "
                            f"queue_position=0 | worker_id={worker_id} | execution_time=0.0s | "
                            f"depth=0 | timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                        )
                        try:
                            await asyncio.wait_for(self._wake_event.wait(), timeout=15.0)
                        except asyncio.TimeoutError:
                            pass
                    continue

                item_priority = getattr(next_item, "priority", 1)
                queue_name = "fresh_queue" if item_priority == 1 else "recovery_queue"

                # Preemption check: If dequeued item is a recovery task, double check if a fresh lead arrived
                if item_priority > 1:
                    db_pre = SessionLocal()
                    try:
                        if crud.has_pending_fresh_leads(db_pre):
                            logger.info(
                                f"RECOVERY_QUEUE_PAUSED | worker_id={worker_id} | reason=fresh_lead_arrived | "
                                f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                            )
                            continue
                    finally:
                        db_pre.close()

                if item_priority == 1:
                    logger.info(
                        f"FRESH_QUEUE_SELECTED | lead_id={next_item.lead_id} | correlation_id={next_item.correlation_id} | "
                        f"comm_event_id=None | priority=1 | retry_count={next_item.attempts} | queue_position={next_item.queue_position} | "
                        f"worker_id={worker_id} | execution_time=0.0s | timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                    )

                logger.info(
                    f"QUEUE_SELECTED | lead_id={next_item.lead_id} | correlation_id={next_item.correlation_id} | "
                    f"queue_name={queue_name} | priority={item_priority} | retry_count={next_item.attempts} | queue_position={next_item.queue_position} | "
                    f"worker_id={worker_id} | execution_time=0.0s | timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                )

                # Step 4: Rate Limiting & Safety Check
                db = SessionLocal()
                allowed = True
                retry_seconds = 60
                try:
                    allowed, reason, retry_seconds = get_outbound_pacer().check_rate_limits(db, next_item.lead_id)
                finally:
                    db.close()

                if not allowed:
                    logger.info(
                        f"QUEUE_PAUSED | lead_id={next_item.lead_id} | correlation_id={next_item.correlation_id} | "
                        f"queue_position={next_item.queue_position} | worker_id={worker_id} | "
                        f"reason=daily_safety_or_rate_limit | retry_in={retry_seconds}s | timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                    )
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=float(retry_seconds or 60))
                    except asyncio.TimeoutError:
                        pass
                    continue

                # Step 5: Process lead item synchronously
                processed_ok = await self._process_queue_item(next_item, worker_id=worker_id)

                db_item_status = "PENDING"
                db_chk = SessionLocal()
                try:
                    chk_entry = db_chk.query(models.LeadCommunicationQueue).filter(
                        models.LeadCommunicationQueue.id == next_item.id
                    ).first()
                    if chk_entry:
                        db_item_status = chk_entry.status
                finally:
                    db_chk.close()

                if processed_ok or db_item_status in ["COMPLETED", "FAILED", "SKIPPED_HISTORICAL", "EXPIRED", "SKIPPED_BRIDGE_RECOVERY"]:
                    # Step 6: SCHED-1 — Cascade eligibility timestamps to remaining recovery queue items (priority > 1)
                    min_delay = max(0, settings.COMMUNICATION_DELAY_MIN)
                    max_delay = max(min_delay, settings.COMMUNICATION_DELAY_MAX)

                    db = SessionLocal()
                    first_eligible = None
                    try:
                        first_eligible = crud.cascade_queue_eligibility(
                            db,
                            completed_lead_id=next_item.lead_id,
                            min_delay_secs=min_delay,
                            max_delay_secs=max_delay,
                        )
                    finally:
                        db.close()

                    if first_eligible and item_priority > 1:
                        wait_secs = max(0.0, (first_eligible - datetime.now(tz=timezone.utc)).total_seconds())
                        logger.info(
                            f"NEXT_TASK_SELECTED | lead_id={next_item.lead_id} | comm_event_id=None | "
                            f"retry_count={next_item.attempts} | queue_position={next_item.queue_position} | "
                            f"worker_id={worker_id} | execution_time=0.0s | "
                            f"next_eligible_send_at={first_eligible.isoformat()} | wait_seconds={int(wait_secs)} | "
                            f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                        )
                        if wait_secs > 0:
                            sleep_end = time.time() + wait_secs
                            while time.time() < sleep_end and not self._stop_event.is_set():
                                # Check if a fresh lead arrived during recovery wait
                                db_chk_fresh = SessionLocal()
                                try:
                                    if crud.has_pending_fresh_leads(db_chk_fresh):
                                        logger.info(
                                            f"RECOVERY_QUEUE_PAUSED | worker_id={worker_id} | reason=fresh_lead_arrived_during_wait | "
                                            f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                                        )
                                        break
                                finally:
                                    db_chk_fresh.close()

                                chunk = min(5.0, sleep_end - time.time())
                                try:
                                    await asyncio.wait_for(self._stop_event.wait(), timeout=chunk)
                                except asyncio.TimeoutError:
                                    pass
                                db_renew = SessionLocal()
                                try:
                                    await DBLockManager.acquire_job_lock(db_renew, worker_lock_key, ttl_seconds=60, timeout_seconds=1)
                                except Exception:
                                    pass
                                finally:
                                    db_renew.close()
                    else:
                        logger.info(
                            f"QUEUE_IDLE | lead_id={next_item.lead_id} | comm_event_id=None | retry_count=0 | "
                            f"queue_position=0 | worker_id={worker_id} | execution_time=0.0s | "
                            f"no_remaining_pending_items=True | timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                        )

            finally:
                if worker_locked:
                    db = SessionLocal()
                    try:
                        DBLockManager.release_job_lock(db, worker_lock_key)
                        logger.debug(f"QUEUE_LOCK_RELEASED | worker_id={worker_id} | key={worker_lock_key}")
                    except Exception:
                        pass
                    finally:
                        db.close()

    def _handle_greeting_failure(
        self,
        db,
        db_lead: models.Lead,
        item: models.LeadCommunicationQueue,
        lock_key: str,
        *,
        error_msg: str,
        correlation_id: str,
        is_permanent: bool = False,
        cooldown_hours: int = 0,
        error_code: Optional[int] = None,
        error_title: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> bool:
        """
        Handle permanent, cooldown, or transient WhatsApp welcome failures without
        affecting email completion state or causing duplicate email sends.
        Returns True if terminal/finished (no immediate worker retry), False if re-queued for backoff retry.
        """
        from app.services.onboarding_workflow import WorkflowStage, log_workflow_event

        fresh_item = db.query(models.LeadCommunicationQueue).filter(
            models.LeadCommunicationQueue.id == item.id
        ).first()
        curr_attempts = fresh_item.attempts if fresh_item else (item.attempts or 1)
        now_utc = datetime.now(tz=timezone.utc)

        comm_ev = db.query(models.CommunicationEvent).filter(
            models.CommunicationEvent.lead_id == db_lead.id,
            models.CommunicationEvent.channel == "whatsapp",
            models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
        ).order_by(models.CommunicationEvent.created_at.desc()).first()

        db_lead.welcome_whatsapp_sent = False
        db_lead.workflow_attempts = max(db_lead.workflow_attempts or 0, curr_attempts)

        if cooldown_hours > 0:
            next_retry_at = now_utc + timedelta(hours=cooldown_hours)
            if fresh_item:
                fresh_item.status = "PENDING"
                fresh_item.next_eligible_send_at = next_retry_at
                fresh_item.last_error = error_msg
            db_lead.whatsapp_status = "RETRY_QUEUED"
            db_lead.workflow_last_error = error_msg
            db_lead.workflow_next_retry_at = next_retry_at
            if comm_ev:
                comm_ev.delivery_status = "RETRY_QUEUED"
                comm_ev.whatsapp_status = "RETRY_QUEUED"
                comm_ev.retry_count = curr_attempts
                comm_ev.failure_reason = error_msg
                comm_ev.failure_timestamp = now_utc
                if not comm_ev.wamid:
                    comm_ev.sent_at = None
                if error_code is not None:
                    comm_ev.provider_error_code = error_code
                if error_title:
                    comm_ev.provider_error_title = error_title
                if error_message:
                    comm_ev.provider_error_message = error_message
            db.commit()
            log_workflow_event(
                "GREETING_META_COOLDOWN_RETRY",
                lead_id=db_lead.id,
                workflow_stage=getattr(db_lead, "workflow_stage", WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value),
                scheduled_time=next_retry_at,
                attempt_count=curr_attempts,
                channel="whatsapp",
                delivery_status="RETRY_QUEUED",
                failure_reason=error_msg,
                request_id=correlation_id,
            )
            DBLockManager.release_job_lock(db, lock_key)
            return False

        if not is_permanent and curr_attempts < self.max_attempts:
            backoff_secs = 30 * (2 ** max(0, curr_attempts - 1))
            next_retry_at = now_utc + timedelta(seconds=backoff_secs)
            if fresh_item:
                fresh_item.status = "PENDING"
                fresh_item.next_eligible_send_at = next_retry_at
                fresh_item.last_error = error_msg
            db_lead.whatsapp_status = "RETRY_QUEUED"
            db_lead.workflow_last_error = error_msg
            db_lead.workflow_next_retry_at = next_retry_at
            if comm_ev:
                comm_ev.delivery_status = "RETRY_QUEUED"
                comm_ev.whatsapp_status = "RETRY_QUEUED"
                comm_ev.retry_count = curr_attempts
                comm_ev.failure_reason = error_msg
                comm_ev.failure_timestamp = now_utc
                if not comm_ev.wamid:
                    comm_ev.sent_at = None
                if error_code is not None:
                    comm_ev.provider_error_code = error_code
                if error_title:
                    comm_ev.provider_error_title = error_title
                if error_message:
                    comm_ev.provider_error_message = error_message
            db.commit()
            log_workflow_event(
                "GREETING_META_RETRY_SCHEDULED",
                lead_id=db_lead.id,
                workflow_stage=getattr(db_lead, "workflow_stage", WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value),
                scheduled_time=next_retry_at,
                attempt_count=curr_attempts,
                channel="whatsapp",
                delivery_status="RETRY_QUEUED",
                failure_reason=error_msg,
                request_id=correlation_id,
            )
            DBLockManager.release_job_lock(db, lock_key)
            return False

        # Permanent error or max retries exceeded -> FAILED
        db_lead.whatsapp_status = "FAILED"
        db_lead.workflow_last_error = error_msg
        db_lead.workflow_next_retry_at = None
        if comm_ev:
            comm_ev.delivery_status = "FAILED"
            comm_ev.whatsapp_status = "FAILED"
            comm_ev.retry_count = curr_attempts
            comm_ev.failure_reason = error_msg
            comm_ev.failure_timestamp = now_utc
            if not comm_ev.wamid:
                comm_ev.sent_at = None
            if error_code is not None:
                comm_ev.provider_error_code = error_code
            if error_title:
                comm_ev.provider_error_title = error_title
            if error_message:
                comm_ev.provider_error_message = error_message
        db.commit()
        crud.update_communication_queue_status(db, item.id, status="FAILED", error=error_msg)
        log_workflow_event(
            "GREETING_META_PERMANENT_FAILURE" if is_permanent else "GREETING_META_MAX_RETRIES_FAILED",
            lead_id=db_lead.id,
            workflow_stage=getattr(db_lead, "workflow_stage", WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value),
            attempt_count=curr_attempts,
            channel="whatsapp",
            delivery_status="FAILED",
            failure_reason=error_msg,
            request_id=correlation_id,
        )
        DBLockManager.release_job_lock(db, lock_key)
        return True

    async def _process_queue_item(self, item: models.LeadCommunicationQueue, worker_id: str = "worker_01") -> bool:
        """
        Process a single queued lead item end-to-end with Post-Send Safety.
        Returns True if completed successfully or safely skipped, False if transient error.
        """
        start_time = time.time()
        lead_id = item.lead_id
        correlation_id = item.correlation_id
        queue_position = item.queue_position
        lock_key = f"lead_comm_lock_{lead_id}"
        now_iso = datetime.now(tz=timezone.utc).isoformat()

        # Step 1: Acquire lead lock
        db = SessionLocal()
        try:
            lock_acquired = await DBLockManager.acquire_job_lock(db, lock_key, ttl_seconds=600, timeout_seconds=2)
            if not lock_acquired:
                logger.warning(
                    f"QUEUE_LOCK_BUSY | lead_id={lead_id} | correlation_id={correlation_id} | "
                    f"comm_event_id=None | retry_count={item.attempts} | queue_position={queue_position} | "
                    f"worker_id={worker_id} | execution_time=0.0s | timestamp={now_iso}"
                )
                return False

            claimed_rows = (
                db.query(models.LeadCommunicationQueue)
                .filter(
                    models.LeadCommunicationQueue.id == item.id,
                    models.LeadCommunicationQueue.status == "PENDING",
                )
                .update(
                    {
                        models.LeadCommunicationQueue.status: "PROCESSING",
                        models.LeadCommunicationQueue.attempts: models.LeadCommunicationQueue.attempts + 1,
                        models.LeadCommunicationQueue.started_at: datetime.now(tz=timezone.utc),
                    },
                    synchronize_session=False,
                )
            )
            db.commit()
            if claimed_rows == 0:
                logger.info(
                    f"WA_JOB_ALREADY_CLAIMED | lead_id={lead_id} | queue_id={item.id} | "
                    f"correlation_id={correlation_id} | worker_id={worker_id}"
                )
                DBLockManager.release_job_lock(db, lock_key)
                return False
            logger.info(
                f"WA_JOB_PICKED_UP | lead_id={lead_id} | queue_id={item.id} | "
                f"correlation_id={correlation_id} | worker_id={worker_id} | attempt={((item.attempts or 0) + 1)}"
            )
            logger.info(
                f"QUEUE_LOCKED | lead_id={lead_id} | correlation_id={correlation_id} | "
                f"comm_event_id=None | retry_count={item.attempts} | queue_position={queue_position} | "
                f"worker_id={worker_id} | execution_time=0.0s | timestamp={now_iso}"
            )
        finally:
            db.close()

        # Step 2: Queue Validation & Historical Lead Check
        db = SessionLocal()
        try:
            exp_at = item.expires_at.replace(tzinfo=timezone.utc) if item.expires_at and item.expires_at.tzinfo is None else item.expires_at
            if exp_at and datetime.now(tz=timezone.utc) >= exp_at:
                crud.update_communication_queue_status(db, item.id, status="EXPIRED", error="QUEUE_TTL_EXPIRED_MANUAL_FOLLOWUP_REQUIRED")
                exec_time = time.time() - start_time
                logger.warning(
                    f"QUEUE_ITEM_EXPIRED | lead_id={lead_id} | correlation_id={correlation_id} | "
                    f"comm_event_id=None | retry_count={item.attempts} | queue_position={queue_position} | "
                    f"worker_id={worker_id} | execution_time={exec_time:.2f}s | expires_at={exp_at.isoformat()} | status=EXPIRED | timestamp={now_iso}"
                )
                DBLockManager.release_job_lock(db, lock_key)
                return True

            db_lead = crud.get_lead(db, lead_id)
            if not db_lead:
                crud.update_communication_queue_status(db, item.id, status="FAILED", error="Lead not found in DB")
                DBLockManager.release_job_lock(db, lock_key)
                return False

            comm_ev = (
                db.query(models.CommunicationEvent)
                .filter(
                    models.CommunicationEvent.lead_id == lead_id,
                    models.CommunicationEvent.channel == "whatsapp",
                )
                .order_by(models.CommunicationEvent.created_at.desc())
                .first()
            )
            if not comm_ev:
                comm_ev = (
                    db.query(models.CommunicationEvent)
                    .filter(models.CommunicationEvent.lead_id == lead_id)
                    .order_by(models.CommunicationEvent.created_at.desc())
                    .first()
                )
            comm_event_id = comm_ev.id if comm_ev else item.id

            norm_lead = NormalisedLead(
                lead_id=db_lead.lead_id,
                name=db_lead.name or "",
                phone=db_lead.phone or "",
                email=db_lead.email or "",
                source=db_lead.source or "",
                status=db_lead.status or "Fresh Lead",
                raw_payload=db_lead.data or {},
            )

            if getattr(db_lead, "historical_import", False):
                crud.update_communication_queue_status(db, item.id, status="SKIPPED_HISTORICAL", error="Historical lead - automated greeting skipped")
                exec_time = time.time() - start_time
                logger.info(
                    f"HISTORICAL_TASK_SKIPPED | lead_id={lead_id} | comm_event_id={comm_event_id} | queue_position={queue_position} | "
                    f"worker_id={worker_id} | execution_time={exec_time:.2f}s | reason=historical_import | timestamp={now_iso}"
                )
                logger.info(
                    f"QUEUE_SKIPPED_HISTORICAL | lead_id={lead_id} | correlation_id={correlation_id} | "
                    f"comm_event_id={comm_event_id} | retry_count={item.attempts} | queue_position={queue_position} | "
                    f"worker_id={worker_id} | execution_time={exec_time:.2f}s | reason=historical_import | timestamp={now_iso}"
                )
                DBLockManager.release_job_lock(db, lock_key)
                return True

            # Recovery Watermark Check: evaluate queue item creation timestamp against recovery watermark
            rec_watermark, rec_gen = crud.get_recovery_watermark(db)
            item_created = item.created_at
            if item_created and item_created.tzinfo is None:
                item_created = item_created.replace(tzinfo=timezone.utc)

            is_before_watermark = False
            if rec_watermark and item_created:
                if item_created < rec_watermark:
                    is_before_watermark = True

            if is_before_watermark:
                is_hist = getattr(db_lead, "historical_import", False) if db_lead else False
                is_opted_out = getattr(db_lead, "opted_out", False) if db_lead else False
                already_sent = getattr(db_lead, "welcome_whatsapp_sent", False) if db_lead else False
                if is_hist or is_opted_out or already_sent:
                    crud.update_communication_queue_status(db, item.id, status="SKIPPED_BRIDGE_RECOVERY", error="Created before recovery watermark - automated WhatsApp onboarding skipped")
                    exec_time = time.time() - start_time
                    delta_to_watermark = (rec_watermark - item_created).total_seconds() if rec_watermark and item_created else 999.0
                    if abs(delta_to_watermark) <= 60.0:
                        logger.warning(
                            f"HISTORICAL_TASK_SKIPPED_NEAR_WATERMARK_WARNING | lead_id={lead_id} | comm_event_id={comm_event_id} | "
                            f"item_created={item_created.isoformat() if item_created else 'none'} | "
                            f"recovery_watermark={rec_watermark.isoformat() if rec_watermark else 'none'} | "
                            f"delta_seconds={delta_to_watermark:.2f}s | action=skipped_historical_near_watermark"
                        )

                    logger.info(
                        f"HISTORICAL_TASK_SKIPPED | lead_id={lead_id} | comm_event_id={comm_event_id} | queue_position={queue_position} | "
                        f"worker_id={worker_id} | recovery_generation={rec_gen} | recovery_watermark={rec_watermark.isoformat() if rec_watermark else 'none'} | "
                        f"execution_time={exec_time:.2f}s | reason=created_before_recovery_watermark | timestamp={now_iso}"
                    )
                    logger.info(
                        f"QUEUE_SKIPPED | lead_id={lead_id} | correlation_id={correlation_id} | "
                        f"comm_event_id={comm_event_id} | retry_count={item.attempts} | queue_position={queue_position} | "
                        f"worker_id={worker_id} | execution_time={exec_time:.2f}s | reason=created_before_recovery_watermark | timestamp={now_iso}"
                    )
                    # Channel isolation: route eligible recovery email strictly through EmailPacingScheduler
                    # after validating explicit opt-out/denial/historical/closed/duplicate-send guards.
                    should_enqueue_recovery_email = False
                    if (
                        db_lead is not None
                        and getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
                        and not getattr(db_lead, "historical_import", False)
                        and not getattr(db_lead, "deleted", False)
                        and not getattr(db_lead, "is_duplicate", False)
                        and not getattr(db_lead, "opted_out", False)
                        and not getattr(db_lead, "marketing_opted_out", False)
                        and norm_lead.email
                        and validate_email(norm_lead.email)
                    ):
                        from app.services.consent_service import evaluate_lead_consent
                        from app.services.onboarding_workflow import OnboardingWorkflow

                        em_consent = evaluate_lead_consent(
                            db, db_lead, "email", lead_id=lead_id, message_purpose="ENQUIRY_RESPONSE"
                        )
                        if (
                            em_consent.allowed
                            and not OnboardingWorkflow.is_closed_or_handoff(db_lead)
                            and not OnboardingWorkflow._has_existing_email_send_or_queue(db, db_lead)
                        ):
                            should_enqueue_recovery_email = True

                    DBLockManager.release_job_lock(db, lock_key)
                    if should_enqueue_recovery_email:
                        try:
                            from app.services.email_pacing_scheduler import get_email_pacing_scheduler
                            get_email_pacing_scheduler().enqueue_lead(lead_id, correlation_id)
                        except Exception as em_err:
                            logger.warning(f"Email recovery pacing enqueue error on recovery skip: {em_err}")
                    return True
                else:
                    logger.info(
                        f"RECOVERY_ELIGIBLE_BUT_OLDER_THAN_WATERMARK | lead_id={lead_id} | "
                        f"comm_event_id={comm_event_id} | item_created={item_created.isoformat() if item_created else 'none'} | "
                        f"recovery_watermark={rec_watermark.isoformat() if rec_watermark else 'none'} | "
                        f"recovery_generation={rec_gen} | action=recover"
                    )
                    logger.info(f"RECOVERY_TASK_RESTORED | lead_id={lead_id} | comm_event_id={comm_event_id}")

            logger.info(
                f"TASK_ELIGIBLE | lead_id={lead_id} | correlation_id={correlation_id} | queue_position={queue_position} | worker_id={worker_id}"
            )
            logger.info(
                f"TASK_PROCESSING | lead_id={lead_id} | correlation_id={correlation_id} | queue_position={queue_position} | worker_id={worker_id}"
            )

            is_greeting_task = correlation_id.startswith("notif_greeting_") or getattr(item, "task_category", "") == "GREETING"

            already_sent = False
            if is_greeting_task:
                already_sent = db_lead.welcome_whatsapp_sent
                if not already_sent:
                    comm_ev_wa = (
                        db.query(models.CommunicationEvent)
                        .filter(
                            models.CommunicationEvent.lead_id == lead_id,
                            models.CommunicationEvent.channel == "whatsapp",
                            models.CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ", "COMPLETED", "HELD_FOR_QUALITY_ASSESSMENT"])
                        )
                        .first()
                    )
                    if comm_ev_wa:
                        already_sent = True

            if already_sent:
                crud.update_communication_queue_status(db, item.id, status="COMPLETED")
                exec_time = time.time() - start_time
                logger.info(
                    f"QUEUE_SKIPPED | lead_id={lead_id} | correlation_id={correlation_id} | "
                    f"comm_event_id={comm_event_id} | retry_count={item.attempts} | queue_position={queue_position} | "
                    f"worker_id={worker_id} | execution_time={exec_time:.2f}s | reason=welcome_whatsapp_already_sent | timestamp={now_iso}"
                )
                DBLockManager.release_job_lock(db, lock_key)
                return True
        finally:
            db.close()

        # Step 3: Execute Task (GREETING vs ONBOARDING)
        try:
            is_greeting_task = correlation_id.startswith("notif_greeting_") or getattr(item, "task_category", "") == "GREETING"

            if is_greeting_task:
                # ── CANDIDATE GREETING TASK (PATH B) via Meta Cloud API ──────────
                db = SessionLocal()
                try:
                    db_lead = crud.get_lead(db, lead_id)
                    if not db_lead or not db_lead.phone:
                        err_msg = "Lead or phone missing for greeting"
                        if db_lead:
                            db_lead.whatsapp_status = "FAILED"
                            db_lead.workflow_last_error = err_msg
                        miss_ev = db.query(models.CommunicationEvent).filter(
                            models.CommunicationEvent.lead_id == lead_id,
                            models.CommunicationEvent.channel == "whatsapp",
                            models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "template"]),
                        ).order_by(models.CommunicationEvent.created_at.desc(), models.CommunicationEvent.id.desc()).first()
                        if miss_ev and str(miss_ev.delivery_status or "").upper() not in ("SENT", "DELIVERED", "READ"):
                            miss_ev.delivery_status = "FAILED"
                            miss_ev.whatsapp_status = "FAILED"
                            miss_ev.failure_reason = err_msg
                            miss_ev.failure_timestamp = datetime.now(tz=timezone.utc)
                        db.commit()
                        crud.update_communication_queue_status(db, item.id, status="FAILED", error=err_msg)
                        DBLockManager.release_job_lock(db, lock_key)
                        return True

                    from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage, log_workflow_event

                    if getattr(db_lead, "historical_import", False):
                        crud.update_communication_queue_status(db, item.id, status="COMPLETED", error="historical_import")
                        DBLockManager.release_job_lock(db, lock_key)
                        return True

                    OnboardingWorkflow.reconcile_lead_workflow_state(
                        db, db_lead, commit=False, cancel_blocked_queues=False, request_id=correlation_id
                    )

                    if OnboardingWorkflow.is_closed_or_handoff(db_lead):
                        crud.update_communication_queue_status(
                            db, item.id, status="COMPLETED", error="suppressed:handoff_or_closed_status"
                        )
                        OnboardingWorkflow.on_followups_stopped_or_completed(
                            db, db_lead, reason="closed_or_handoff", channel="whatsapp", request_id=correlation_id
                        )
                        db.commit()
                        DBLockManager.release_job_lock(db, lock_key)
                        return True

                    has_reply, reply_reason = OnboardingWorkflow.has_incoming_conversation_or_reply(db, db_lead)
                    if has_reply:
                        comm_supp = db.query(models.CommunicationEvent).filter(
                            models.CommunicationEvent.lead_id == lead_id,
                            models.CommunicationEvent.channel == "whatsapp",
                            models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "template"]),
                        ).order_by(models.CommunicationEvent.created_at.desc()).first()
                        if comm_supp and str(comm_supp.delivery_status or "").upper() not in ("SENT", "DELIVERED", "READ"):
                            comm_supp.delivery_status = "SUPPRESSED"
                            comm_supp.whatsapp_status = "SUPPRESSED"
                            comm_supp.suppression_reason = reply_reason or "incoming_conversation_exists"
                            comm_supp.failure_reason = reply_reason or "incoming_conversation_exists"
                            if not comm_supp.wamid:
                                comm_supp.sent_at = None
                        crud.update_communication_queue_status(
                            db, item.id, status="COMPLETED", error=f"suppressed:{reply_reason or 'incoming_conversation_exists'}"
                        )
                        OnboardingWorkflow.on_followups_stopped_or_completed(
                            db,
                            db_lead,
                            reason=reply_reason or "candidate_replied",
                            channel="whatsapp",
                            request_id=correlation_id,
                        )
                        db.commit()
                        logger.info(
                            f"GREETING_SUPPRESSED_INCOMING_CONVERSATION | lead_id={lead_id} | "
                            f"correlation_id={correlation_id} | reason={reply_reason}"
                        )
                        DBLockManager.release_job_lock(db, lock_key)
                        return True

                    # Check full WhatsApp duplicate before email gate (never mark already-sent WA as BLOCKED)
                    existing_sent_wa = (
                        db.query(models.CommunicationEvent)
                        .filter(
                            models.CommunicationEvent.lead_id == lead_id,
                            models.CommunicationEvent.channel == "whatsapp",
                            models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "template"]),
                        )
                        .order_by(models.CommunicationEvent.id.desc())
                        .all()
                    )
                    already_sent_ev = next(
                        (
                            ev for ev in existing_sent_wa
                            if (
                                str(ev.delivery_status or "").upper() in ("SENT", "DELIVERED", "READ", "COMPLETED", "HELD_FOR_QUALITY_ASSESSMENT")
                                or (
                                    ev.wamid is not None
                                    and str(ev.delivery_status or "").upper() not in ("FAILED", "UNCERTAIN_TIMEOUT", "SUPPRESSED", "OPTED_OUT", "BLOCKED", "SKIPPED")
                                )
                            )
                        ),
                        None,
                    )
                    if db_lead.welcome_whatsapp_sent or already_sent_ev is not None:
                        crud.update_communication_queue_status(db, item.id, status="COMPLETED")
                        if already_sent_ev and str(already_sent_ev.delivery_status or "").upper() in ("DELIVERED", "READ"):
                            OnboardingWorkflow.reconcile_lead_workflow_state(
                                db, db_lead, commit=False, request_id=correlation_id
                            )
                        else:
                            OnboardingWorkflow.on_welcome_whatsapp_accepted(
                                db,
                                db_lead,
                                wamid=already_sent_ev.wamid if already_sent_ev else None,
                                provider_status=(already_sent_ev.provider_status if already_sent_ev and already_sent_ev.provider_status else "accepted"),
                                attempt_count=item.attempts or 1,
                                request_id=correlation_id,
                            )
                        db.commit()
                        logger.info(f"GREETING_SKIPPED_ALREADY_SENT | lead_id={lead_id} | correlation_id={correlation_id}")
                        DBLockManager.release_job_lock(db, lock_key)
                        return True

                    uncertain_wa = any(
                        str(ev.delivery_status or "").upper() == "UNCERTAIN_TIMEOUT" for ev in existing_sent_wa
                    )
                    if uncertain_wa:
                        crud.update_communication_queue_status(
                            db, item.id, status="UNCERTAIN_TIMEOUT", error="ambiguous_whatsapp_submission_requires_reconciliation"
                        )
                        db_lead.whatsapp_status = "UNCERTAIN_TIMEOUT"
                        db.commit()
                        logger.warning(f"GREETING_SKIPPED_UNCERTAIN_TIMEOUT | lead_id={lead_id} | correlation_id={correlation_id}")
                        DBLockManager.release_job_lock(db, lock_key)
                        return False

                    # Check sequential email gate ONLY when legacy coupled mode is explicitly enabled
                    email_blocked, email_block_reason = OnboardingWorkflow._is_email_stage_blocking_whatsapp(db, db_lead)
                    if email_blocked and not getattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True):
                        if "failed" in email_block_reason or "dead_letter" in email_block_reason:
                            crud.update_communication_queue_status(db, item.id, status="BLOCKED", error=email_block_reason)
                            db_lead.whatsapp_status = "BLOCKED"
                            db_lead.workflow_last_error = f"whatsapp_blocked:{email_block_reason}"
                            comm_block = db.query(models.CommunicationEvent).filter(
                                models.CommunicationEvent.lead_id == lead_id,
                                models.CommunicationEvent.channel == "whatsapp",
                                models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "WELCOME_MESSAGE", "template"]),
                            ).order_by(models.CommunicationEvent.created_at.desc()).first()
                            if comm_block and comm_block.delivery_status not in ("SENT", "DELIVERED", "READ"):
                                comm_block.delivery_status = "BLOCKED"
                                comm_block.whatsapp_status = "BLOCKED"
                                comm_block.failure_reason = email_block_reason
                            db.commit()
                            log_workflow_event(
                                "GREETING_BLOCKED_BY_FAILED_EMAIL",
                                lead_id=lead_id,
                                workflow_stage=getattr(db_lead, "workflow_stage", WorkflowStage.CRM_RECEIVED.value),
                                channel="whatsapp",
                                delivery_status="BLOCKED",
                                failure_reason=email_block_reason,
                                request_id=correlation_id,
                            )
                            DBLockManager.release_job_lock(db, lock_key)
                            return False
                        else:
                            # Waiting for 3-minute email completion; defer without consuming failure attempt
                            fresh_q = db.query(models.LeadCommunicationQueue).filter(
                                models.LeadCommunicationQueue.id == item.id
                            ).first()
                            if fresh_q:
                                fresh_q.status = "PENDING"
                                fresh_q.attempts = max(0, (fresh_q.attempts or 1) - 1)
                                fresh_q.next_eligible_send_at = datetime.now(tz=timezone.utc) + timedelta(seconds=30)
                                db.commit()
                            log_workflow_event(
                                "GREETING_WAITING_FOR_EMAIL_COMPLETION",
                                lead_id=lead_id,
                                workflow_stage=getattr(db_lead, "workflow_stage", WorkflowStage.CRM_RECEIVED.value),
                                scheduled_time=fresh_q.next_eligible_send_at if fresh_q else None,
                                channel="whatsapp",
                                delivery_status="PENDING",
                                failure_reason=email_block_reason,
                                request_id=correlation_id,
                            )
                            DBLockManager.release_job_lock(db, lock_key)
                            return False

                    # Already-sent check moved earlier; preserve consent & closed/handoff verification right before dispatch
                    # Re-check centralized WhatsApp authorization, opt-outs, and handoff/closed status before greeting send
                    from app.services.consent_service import resolve_whatsapp_authorization
                    from app.services.meta_template_registry import MetaTemplateRegistry

                    consent_res = resolve_whatsapp_authorization(
                        db,
                        db_lead,
                        lead_id=lead_id,
                        sync_persisted_evidence=True,
                        request_id=correlation_id,
                    )
                    logger.info(
                        f"WA_ELIGIBILITY_EVALUATED | lead_id={lead_id} | correlation_id={correlation_id} | "
                        f"allowed={consent_res.allowed} | status={consent_res.status} | reason={consent_res.reason}"
                    )
                    if not consent_res.allowed:
                        supp_status = "OPTED_OUT" if consent_res.status == "OPTED_OUT" else "SUPPRESSED"
                        db_lead.whatsapp_status = supp_status
                        comm_supp = db.query(models.CommunicationEvent).filter(
                            models.CommunicationEvent.lead_id == lead_id,
                            models.CommunicationEvent.channel == "whatsapp",
                            models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "template"]),
                        ).order_by(models.CommunicationEvent.created_at.desc()).first()
                        if comm_supp and comm_supp.delivery_status not in ("SENT", "DELIVERED", "READ"):
                            comm_supp.delivery_status = supp_status
                            comm_supp.whatsapp_status = supp_status
                            comm_supp.suppression_reason = consent_res.reason
                            comm_supp.failure_reason = consent_res.reason
                            if not comm_supp.wamid:
                                comm_supp.sent_at = None
                        crud.update_communication_queue_status(
                            db, item.id, status=supp_status, error=f"suppressed:{consent_res.reason}"
                        )
                        if consent_res.status == "OPTED_OUT" and (
                            getattr(db_lead, "opted_out", False) or getattr(db_lead, "marketing_opted_out", False)
                        ):
                            OnboardingWorkflow.on_followups_stopped_or_completed(
                                db, db_lead, reason=consent_res.reason, channel="whatsapp", request_id=correlation_id
                            )
                        db.commit()
                        logger.info(
                            f"GREETING_SUPPRESSED_BY_CONSENT | lead_id={lead_id} | "
                            f"correlation_id={correlation_id} | reason={consent_res.reason}"
                        )
                        DBLockManager.release_job_lock(db, lock_key)
                        return True

                    if OnboardingWorkflow.is_closed_or_handoff(db_lead):
                        crud.update_communication_queue_status(
                            db, item.id, status="COMPLETED", error="suppressed:handoff_or_closed_status"
                        )
                        OnboardingWorkflow.on_followups_stopped_or_completed(
                            db, db_lead, reason="closed_or_handoff", channel="whatsapp", request_id=correlation_id
                        )
                        db.commit()
                        DBLockManager.release_job_lock(db, lock_key)
                        return True

                    from app.utils.comm_utils import validate_phone_number
                    from app.services.whatsapp_client import (
                        MetaCloudAPIError,
                        MetaRecipientNotAllowlistedError,
                        MetaTemplateNotFoundError,
                    )

                    from app.schemas import GreetingDispatchPayload
                    is_phone_valid, clean_phone, phone_err = validate_phone_number(db_lead.phone)
                    if not is_phone_valid:
                        supp_reason = f"invalid_phone_number:{phone_err or 'invalid'}"
                        db_lead.whatsapp_status = "SUPPRESSED"
                        comm_supp = db.query(models.CommunicationEvent).filter(
                            models.CommunicationEvent.lead_id == lead_id,
                            models.CommunicationEvent.channel == "whatsapp",
                            models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "template"]),
                        ).order_by(models.CommunicationEvent.created_at.desc()).first()
                        if comm_supp and str(comm_supp.delivery_status or "").upper() not in ("SENT", "DELIVERED", "READ"):
                            comm_supp.delivery_status = "SUPPRESSED"
                            comm_supp.whatsapp_status = "SUPPRESSED"
                            comm_supp.suppression_reason = supp_reason
                            comm_supp.failure_reason = supp_reason
                        crud.update_communication_queue_status(
                            db, item.id, status="COMPLETED", error=f"suppressed:{supp_reason}"
                        )
                        db.commit()
                        logger.info(
                            f"GREETING_SUPPRESSED_INVALID_PHONE | lead_id={lead_id} | "
                            f"correlation_id={correlation_id} | reason={supp_reason}"
                        )
                        DBLockManager.release_job_lock(db, lock_key)
                        return True
                    tmpl_name = (
                        getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
                        or "aa_freshlead_welcome_v1"
                    ).strip()
                    spec, resolved_params = MetaTemplateRegistry.extract_parameters_for_template(tmpl_name, db_lead)
                    tmpl_lang = getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", None) or spec.language
                    preflight_ok, preflight_reason = MetaTemplateRegistry.validate_preflight(
                        template_name=tmpl_name,
                        language_code=tmpl_lang,
                        params=resolved_params,
                        stage=spec.stage,
                        lead_id=lead_id,
                        request_id=correlation_id,
                    )
                    if not preflight_ok:
                        db_lead.whatsapp_status = "FAILED"
                        db_lead.workflow_last_error = preflight_reason
                        pf_ev = db.query(models.CommunicationEvent).filter(
                            models.CommunicationEvent.lead_id == lead_id,
                            models.CommunicationEvent.channel == "whatsapp",
                            models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
                        ).order_by(models.CommunicationEvent.created_at.desc(), models.CommunicationEvent.id.desc()).first()
                        if pf_ev and str(pf_ev.delivery_status or "").upper() not in ("SENT", "DELIVERED", "READ"):
                            pf_ev.delivery_status = "FAILED"
                            pf_ev.whatsapp_status = "FAILED"
                            pf_ev.failure_reason = preflight_reason
                            pf_ev.failure_timestamp = datetime.now(tz=timezone.utc)
                        db.commit()
                        crud.update_communication_queue_status(db, item.id, status="FAILED", error=preflight_reason)
                        DBLockManager.release_job_lock(db, lock_key)
                        return True

                    # Find and atomically claim CommunicationEvent
                    comm_ev = db.query(models.CommunicationEvent).filter(
                        models.CommunicationEvent.lead_id == lead_id,
                        models.CommunicationEvent.channel == "whatsapp",
                        models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
                    ).order_by(models.CommunicationEvent.created_at.desc(), models.CommunicationEvent.id.desc()).first()

                    if comm_ev:
                        claimed, comm_ev, claim_reason = crud.claim_communication_event_for_send(db, comm_ev.id, worker_id=correlation_id)
                        if not claimed:
                            if claim_reason == "already_delivered":
                                crud.update_communication_queue_status(db, item.id, status="COMPLETED")
                                logger.info(f"GREETING_DUPLICATE_DISPATCH_BLOCKED | lead_id={lead_id} | event_id={comm_ev.id} | status={comm_ev.delivery_status}")
                                DBLockManager.release_job_lock(db, lock_key)
                                return True
                            elif claim_reason == "concurrent_send_in_progress":
                                logger.warning(f"GREETING_DUPLICATE_DISPATCH_BLOCKED | lead_id={lead_id} | event_id={comm_ev.id} | reason=concurrent_in_flight")
                                DBLockManager.release_job_lock(db, lock_key)
                                return False
                            elif str(claim_reason).startswith("terminal_"):
                                crud.update_communication_queue_status(db, item.id, status="COMPLETED", error=claim_reason)
                                logger.info(f"GREETING_TERMINAL_EVENT_BLOCKED | lead_id={lead_id} | event_id={comm_ev.id} | reason={claim_reason}")
                                DBLockManager.release_job_lock(db, lock_key)
                                return True

                    dispatch_payload = GreetingDispatchPayload(
                        lead_id=lead_id,
                        recipient=clean_phone,
                        template_name=tmpl_name,
                        template_params=resolved_params,
                        language=tmpl_lang,
                        correlation_id=correlation_id,
                        event_id=comm_ev.id if comm_ev else None,
                    )

                    logger.info(
                        f"[{correlation_id}] GREETING_PARAMS_FINAL_DISPATCH | event_id={dispatch_payload.event_id} | "
                        f"lead_id={lead_id} | template={tmpl_name} | params={dispatch_payload.template_params} | "
                        f"params_count={len(dispatch_payload.template_params)}"
                    )
                    logger.info(
                        f"GREETING_META_PRECHECK | lead_id={lead_id} | phone={mask_phone(clean_phone)} | "
                        f"candidate_phone_normalized=true | template={tmpl_name} | language={tmpl_lang}"
                    )
                    logger.info(f"GREETING_ELIGIBLE | lead_id={lead_id} | correlation_id={correlation_id}")
                    logger.info(
                        f"GREETING_META_DISPATCHING | lead_id={lead_id} | phone={mask_phone(clean_phone)} | "
                        f"template={tmpl_name} | language={tmpl_lang} | transport=cloud_api | correlation_id={correlation_id}"
                    )

                    # Final safety switch & reply guard immediately before Meta API call
                    if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
                        fresh_pause = db.query(models.LeadCommunicationQueue).filter(
                            models.LeadCommunicationQueue.id == item.id
                        ).first()
                        if fresh_pause:
                            fresh_pause.status = "PENDING"
                            fresh_pause.attempts = max(0, (fresh_pause.attempts or 1) - 1)
                        if comm_ev and comm_ev.delivery_status == "PROCESSING":
                            comm_ev.delivery_status = "QUEUED"
                        db.commit()
                        logger.warning(
                            f"GREETING_META_ABORTED_OUTBOUND_DISABLED | lead_id={lead_id} | correlation_id={correlation_id}"
                        )
                        DBLockManager.release_job_lock(db, lock_key)
                        return False

                    wa_client = get_whatsapp_client()
                    accepted_by_meta = False
                    accepted_wamid: Optional[str] = None
                    accepted_prov_status: Optional[str] = None
                    accepted_effective_status: Optional[str] = None
                    try:
                        import inspect
                        logger.info(
                            f"META_SEND_STARTED | lead_id={lead_id} | correlation_id={correlation_id} | "
                            f"event_id={dispatch_payload.event_id} | template={dispatch_payload.template_name} | "
                            f"language={dispatch_payload.language} | recipient={mask_phone(dispatch_payload.recipient)} | "
                            f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                        )
                        logger.info(
                            f"WA_PROVIDER_REQUEST | lead_id={lead_id} | correlation_id={correlation_id} | "
                            f"event_id={dispatch_payload.event_id} | template={dispatch_payload.template_name} | "
                            f"language={dispatch_payload.language} | recipient={mask_phone(dispatch_payload.recipient)}"
                        )
                        send_tmpl = getattr(wa_client, "send_template", None)
                        if callable(send_tmpl) and inspect.iscoroutinefunction(send_tmpl):
                            meta_res = await wa_client.send_template(
                                to=dispatch_payload.recipient,
                                template_name=dispatch_payload.template_name,
                                template_params=dispatch_payload.template_params,
                                language_code=dispatch_payload.language,
                                request_id=dispatch_payload.correlation_id,
                                lead_id=lead_id,
                                event_id=dispatch_payload.event_id,
                                message_type="WELCOME_WHATSAPP",
                            )
                        else:
                            meta_res = await wa_client.send_message(
                                to=dispatch_payload.recipient,
                                message="",
                                template_name=dispatch_payload.template_name,
                                template_params=dispatch_payload.template_params,
                                language_code=dispatch_payload.language,
                                request_id=dispatch_payload.correlation_id,
                                lead_id=lead_id,
                                event_id=dispatch_payload.event_id,
                                message_type="WELCOME_WHATSAPP",
                            )
                        if isinstance(meta_res, dict) and (meta_res.get("status") == "skipped" or not meta_res.get("success", True)):
                            skip_reason = meta_res.get("reason") or meta_res.get("error") or "skipped"
                            logger.warning(f"GREETING_META_SKIPPED | lead_id={lead_id} | reason={skip_reason}")
                            db_lead.welcome_whatsapp_sent = False
                            db_lead.whatsapp_status = "SKIPPED"
                            if comm_ev:
                                comm_ev.delivery_status = "SKIPPED"
                                comm_ev.whatsapp_status = "SKIPPED"
                                comm_ev.failure_reason = f"Skipped: {skip_reason}"
                            db.commit()
                            crud.update_communication_queue_status(db, item.id, status="SKIPPED", error=skip_reason)
                            DBLockManager.release_job_lock(db, lock_key)
                            return True

                        wamid = meta_res.get("wamid") if isinstance(meta_res, dict) else getattr(meta_res, "wamid", None)
                        prov_status = (
                            meta_res.get("status", "accepted")
                            if isinstance(meta_res, dict)
                            else (getattr(meta_res, "status", None) or "accepted")
                        )
                        from app.utils.comm_utils import resolve_meta_delivery_status
                        effective_status = resolve_meta_delivery_status(prov_status)
                        is_held = effective_status == "HELD_FOR_QUALITY_ASSESSMENT"
                        accepted_by_meta = True
                        accepted_wamid = wamid
                        accepted_prov_status = prov_status
                        accepted_effective_status = effective_status
                        logger.info(
                            f"WA_PROVIDER_RESPONSE | lead_id={lead_id} | correlation_id={correlation_id} | "
                            f"event_id={dispatch_payload.event_id} | provider_status={prov_status} | "
                            f"delivery_status={effective_status} | wamid={wamid or 'none'}"
                        )
                        now_sent = datetime.now(tz=timezone.utc)
                        db_lead.welcome_whatsapp_sent = True
                        if not is_held:
                            db_lead.welcome_sent_at = now_sent
                            db_lead.greeting_sent_at = now_sent
                            db_lead.last_proactive_message_at = now_sent
                        db_lead.whatsapp_status = effective_status
                        db_lead.conversation_state = "WAITING_FOR_CANDIDATE_REPLY"

                        # Update the exact claimed CommunicationEvent accurately:
                        # - accepted -> SENT (DELIVERED arrives strictly via webhook)
                        # - held_for_quality_assessment -> HELD_FOR_QUALITY_ASSESSMENT (sent_at remains None until webhook)
                        if dispatch_payload.event_id is not None:
                            comm_ev = db.query(models.CommunicationEvent).filter(
                                models.CommunicationEvent.id == dispatch_payload.event_id
                            ).first()
                        else:
                            comm_ev = db.query(models.CommunicationEvent).filter(
                                models.CommunicationEvent.lead_id == lead_id,
                                models.CommunicationEvent.channel == "whatsapp",
                                models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
                            ).order_by(models.CommunicationEvent.created_at.desc(), models.CommunicationEvent.id.desc()).first()
                        if not comm_ev:
                            comm_ev = crud.create_initial_communication_event(
                                db,
                                lead_id=lead_id,
                                channel="whatsapp",
                                message_type="WELCOME_WHATSAPP",
                                recipient=clean_phone,
                                message=f"Template [{tmpl_name}]: {', '.join(str(p) for p in dispatch_payload.template_params)}",
                                delivery_status=effective_status,
                                template_name=tmpl_name,
                                template_params=dispatch_payload.template_params,
                                message_version="1.0",
                                priority=1,
                                queue_lane="CUSTOMER_WHATSAPP_META",
                            )
                        if comm_ev:
                            comm_ev.delivery_status = effective_status
                            comm_ev.whatsapp_status = effective_status
                            comm_ev.provider_status = prov_status
                            comm_ev.wamid = wamid
                            comm_ev.sent_at = None if is_held else now_sent
                            comm_ev.failure_reason = None
                            comm_ev.template_name = tmpl_name
                            comm_ev.template_params = dispatch_payload.template_params
                            if isinstance(meta_res, dict) and meta_res.get("raw") is not None:
                                from app.services.provider_error_classifier import MetaErrorClassifier
                                comm_ev.provider_error_raw_sanitized = MetaErrorClassifier.sanitize_payload(meta_res["raw"])
                            if wamid:
                                logger.info(f"WAMID_STORED | event_id={comm_ev.id} | lead_id={lead_id} | wamid={wamid}")
                            try:
                                from app.services.lead_processor import _build_greeting_whatsapp
                                comm_ev.message = _build_greeting_whatsapp(db_lead.name, lead_id, getattr(db_lead, "source", ""))
                            except Exception:
                                pass

                        OnboardingWorkflow.on_welcome_whatsapp_accepted(
                            db,
                            db_lead,
                            wamid=wamid,
                            provider_status=prov_status,
                            attempt_count=item.attempts or 1,
                            request_id=correlation_id,
                        )
                        db.commit()
                        # Initial follow-ups are strictly scheduled upon confirmed DELIVERED webhook, not HTTP 200

                        if wamid:
                            try:
                                rendered_greeting = comm_ev.message if (comm_ev and comm_ev.message) else f"Template: {tmpl_name}"
                                crud.create_conversation(
                                    db,
                                    schemas.ConversationCreate(
                                        lead_id=lead_id,
                                        message=rendered_greeting,
                                        response=None,
                                        direction="outgoing",
                                        whatsapp_message_id=wamid,
                                        prompt_version="v1-template",
                                    ),
                                )
                                db.commit()
                                logger.info(
                                    f"GREETING_CONVERSATION_SAVED | lead_id={lead_id} | "
                                    f"wamid={wamid} | template={tmpl_name} | length={len(rendered_greeting)}"
                                )
                            except Exception as conv_err:
                                try:
                                    db.rollback()
                                except Exception:
                                    pass
                                logger.warning(
                                    f"GREETING_CONVERSATION_SAVE_WARN | lead_id={lead_id} | "
                                    f"wamid={wamid} | error={conv_err}"
                                )

                        crud.update_communication_queue_status(db, item.id, status="COMPLETED")
                        DBLockManager.release_job_lock(db, lock_key)

                        logger.info(
                            f"{'META_HELD_FOR_QUALITY_ASSESSMENT' if is_held else 'META_ACCEPTED'} | "
                            f"lead_id={lead_id} | correlation_id={correlation_id} | "
                            f"event_id={dispatch_payload.event_id} | wamid={wamid or 'none'} | "
                            f"provider_status={prov_status} | delivery_status={effective_status} | "
                            f"phone={mask_phone(clean_phone)} | timestamp={now_sent.isoformat()}"
                        )
                        logger.info(
                            f"GREETING_META_SUCCESS | lead_id={lead_id} | correlation_id={correlation_id} | "
                            f"wamid={wamid} | phone={mask_phone(clean_phone)}"
                        )
                        logger.info(
                            f"GREETING_META_ACCEPTED | lead_id={lead_id} | correlation_id={correlation_id} | "
                            f"wamid={wamid} | phone={mask_phone(clean_phone)}"
                        )
                        logger.info(f"GREETING_SENT | lead_id={lead_id} | phone={mask_phone(clean_phone)} | transport=cloud_api")
                        logger.info(
                            f"WAITING_FOR_CANDIDATE_REPLY | lead_id={lead_id} | phone={mask_phone(clean_phone)} | "
                            f"state_updated=WAITING_FOR_CANDIDATE_REPLY"
                        )
                        return True

                    except MetaRecipientNotAllowlistedError:
                        return self._handle_greeting_failure(
                            db, db_lead, item, lock_key,
                            error_msg="RECIPIENT_NOT_ALLOWED (131030)",
                            correlation_id=correlation_id,
                            is_permanent=True,
                            error_code=131030,
                            error_title="Recipient Not Allowlisted",
                            error_message="Recipient phone number is not in the Meta Cloud API allowlist.",
                        )
                    except MetaTemplateNotFoundError:
                        return self._handle_greeting_failure(
                            db, db_lead, item, lock_key,
                            error_msg="TEMPLATE_NOT_FOUND (132001)",
                            correlation_id=correlation_id,
                            is_permanent=True,
                            error_code=132001,
                            error_title="Template Not Found",
                            error_message=f"Approved Meta template '{tmpl_name}' was not found for language '{tmpl_lang}'.",
                        )
                    except MetaCloudAPIError as meta_err:
                        err_info = (meta_err.error_data or {}).get("error", {}) if isinstance(meta_err.error_data, dict) else {}
                        err_code = err_info.get("code")
                        from app.services.provider_error_classifier import MetaErrorClassifier
                        classified = MetaErrorClassifier.classify(
                            err_code or meta_err.status_code,
                            title=err_info.get("type") or "",
                            message=err_info.get("message") or str(meta_err),
                        )
                        if comm_ev:
                            comm_ev.provider_error_code = classified.code
                            comm_ev.provider_error_title = classified.title
                            comm_ev.provider_error_message = classified.message
                            comm_ev.provider_error_details = classified.details
                            comm_ev.provider_error_raw_sanitized = MetaErrorClassifier.sanitize_payload(meta_err.error_data)
                        explicit_perm = err_code in (190, 130472, 131026, 131030, 131049, 131051, 132000, 132001)
                        http_transient = getattr(meta_err, "status_code", 0) in (429, 500, 502, 503, 504)
                        is_perm = explicit_perm or (not classified.is_retryable and not http_transient)
                        # Never blindly auto-retry 131049 or 130472; mark provider_retry_blocked with cooldown metadata
                        if err_code == 131049:
                            cooldown_h = int(getattr(settings, "WHATSAPP_131049_RETRY_COOLDOWN_HOURS", 24))
                            db_lead.provider_retry_blocked = True
                            db_lead.last_provider_failure_at = datetime.now(tz=timezone.utc)
                            db_lead.next_retry_at = datetime.now(tz=timezone.utc) + timedelta(hours=cooldown_h)
                        elif err_code == 130472 or "part of an experiment" in str(meta_err).lower():
                            db_lead.provider_retry_blocked = True
                            db_lead.last_provider_failure_at = datetime.now(tz=timezone.utc)
                            db_lead.next_retry_at = None
                        return self._handle_greeting_failure(
                            db, db_lead, item, lock_key,
                            error_msg=classified.user_friendly_summary or str(meta_err),
                            correlation_id=correlation_id,
                            is_permanent=is_perm,
                            cooldown_hours=0,
                        )
                    except Exception as send_err:
                        # CRITICAL: Always rollback a failed/aborted SQLAlchemy transaction before
                        # performing ANY subsequent queries or updates on `db`, preventing
                        # PendingRollbackError / psycopg2.errors.InFailedSqlTransaction.
                        try:
                            db.rollback()
                        except Exception as rb_err:
                            logger.warning(
                                f"GREETING_TX_ROLLBACK_WARN | lead_id={lead_id} | "
                                f"correlation_id={correlation_id} | error={rb_err}"
                            )

                        # CRITICAL: If Meta ALREADY accepted the message (e.g., DB persistence failed
                        # during db.commit()), NEVER treat it as a send failure or re-queue for resend!
                        if accepted_by_meta:
                            persist_note = (
                                f"meta_accepted_db_persist_failed:"
                                f"wamid={accepted_wamid or 'none'}:"
                                f"provider_status={accepted_prov_status or 'accepted'}:"
                                f"delivery_status={accepted_effective_status or 'SENT'}:"
                                f"error={send_err}"
                            )
                            logger.critical(
                                f"META_ACCEPTED_DB_PERSIST_FAILED | lead_id={lead_id} | "
                                f"correlation_id={correlation_id} | event_id={dispatch_payload.event_id} | "
                                f"wamid={accepted_wamid or 'none'} | provider_status={accepted_prov_status} | "
                                f"delivery_status={accepted_effective_status} | error={send_err}",
                                exc_info=True,
                            )
                            try:
                                # Mark queue item COMPLETED (with diagnostic error) so worker NEVER resends
                                crud.update_communication_queue_status(
                                    db,
                                    item.id,
                                    status="COMPLETED",
                                    error=persist_note[:2000],
                                )
                            except Exception as q_upd_err:
                                try:
                                    db.rollback()
                                except Exception:
                                    pass
                                logger.error(
                                    f"META_ACCEPTED_QUEUE_FINALIZE_ERR | lead_id={lead_id} | "
                                    f"queue_id={item.id} | wamid={accepted_wamid} | error={q_upd_err}"
                                )
                            try:
                                DBLockManager.release_job_lock(db, lock_key)
                            except Exception:
                                try:
                                    db.rollback()
                                except Exception:
                                    pass
                            # Return True so queue does NOT retry a message Meta already accepted
                            return True

                        import httpx
                        err_name = type(send_err).__name__.lower()
                        err_text = str(send_err).lower()
                        is_ambiguous_timeout = (
                            isinstance(send_err, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException))
                            or "timeout" in err_name
                            or "timed out" in err_text
                        )
                        if is_ambiguous_timeout:
                            fresh_t = db.query(models.LeadCommunicationQueue).filter(
                                models.LeadCommunicationQueue.id == item.id
                            ).first()
                            if fresh_t:
                                fresh_t.status = "UNCERTAIN_TIMEOUT"
                                fresh_t.last_error = str(send_err)
                            fresh_lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()
                            if fresh_lead:
                                fresh_lead.whatsapp_status = "UNCERTAIN_TIMEOUT"
                                fresh_lead.workflow_last_error = str(send_err)
                            if dispatch_payload.event_id is not None:
                                fresh_ev = db.query(models.CommunicationEvent).filter(
                                    models.CommunicationEvent.id == dispatch_payload.event_id
                                ).first()
                                if fresh_ev:
                                    fresh_ev.delivery_status = "UNCERTAIN_TIMEOUT"
                                    fresh_ev.whatsapp_status = "UNCERTAIN_TIMEOUT"
                                    fresh_ev.failure_reason = str(send_err)
                            db.commit()
                            logger.warning(
                                f"GREETING_AMBIGUOUS_TIMEOUT_RECONCILIATION_REQUIRED | lead_id={lead_id} | "
                                f"correlation_id={correlation_id} | error={send_err}"
                            )
                            DBLockManager.release_job_lock(db, lock_key)
                            return False
                        fresh_lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first() or db_lead
                        return self._handle_greeting_failure(
                            db, fresh_lead, item, lock_key,
                            error_msg=str(send_err),
                            correlation_id=correlation_id,
                            is_permanent=False,
                        )
                finally:
                    db.close()

            else:
                # ── GENERAL ONBOARDING TASK ──────────────────────────────────────
                # Ensure lead is enqueued in EmailPacingScheduler for 3-minute sequential email pacing
                if norm_lead.email and validate_email(norm_lead.email) and not db_lead.welcome_email_sent:
                    try:
                        from app.services.email_pacing_scheduler import get_email_pacing_scheduler
                        get_email_pacing_scheduler().enqueue_lead(lead_id, correlation_id)
                    except Exception as email_sched_err:
                        logger.error(f"EMAIL_PACING_ENQUEUE_ERROR | lead_id={lead_id} | error={email_sched_err}")

                # Execute secondary lead onboarding tasks (WhatsApp greeting, CRM group notification, Awareness init)
                try:
                    item_priority = getattr(item, "priority", 1)
                    logger.info(
                        f"FRESH_QUEUE_DISPATCH_ATTEMPT | lead_id={lead_id} | correlation_id={correlation_id} | "
                        f"priority={item_priority} | trigger_action=process_new_lead | timestamp={now_iso}"
                    )
                    await process_new_lead(norm_lead, lead_id, request_id=correlation_id)
                except Exception as post_proc_err:
                    logger.error(f"POST_SEND_PROCESS_ERROR_IGNORED | lead_id={lead_id} | error={post_proc_err}")

                # Step 5: Mark Queue Item COMPLETED
                db = SessionLocal()
                try:
                    crud.update_communication_queue_status(db, item.id, status="COMPLETED")
                    DBLockManager.release_job_lock(db, lock_key)
                finally:
                    db.close()

                exec_time = time.time() - start_time
                comp_iso = datetime.now(tz=timezone.utc).isoformat()
                logger.info(
                    f"QUEUE_TASK_HANDLED | lead_id={lead_id} | correlation_id={correlation_id} | "
                    f"comm_event_id={comm_event_id} | retry_count={item.attempts} | queue_position={queue_position} | "
                    f"worker_id={worker_id} | execution_time={exec_time:.2f}s | timestamp={comp_iso}"
                )
                return True

        except Exception as exc:
            err_trace = traceback.format_exc()
            exec_time = time.time() - start_time
            db = SessionLocal()
            try:
                fresh_item = db.query(models.LeadCommunicationQueue).filter(
                    models.LeadCommunicationQueue.id == item.id
                ).first()

                curr_attempts = fresh_item.attempts if fresh_item else 1
                if curr_attempts < self.max_attempts:
                    backoff_secs = 10 * (2 ** (curr_attempts - 1))
                    next_retry_at = datetime.now(tz=timezone.utc) + timedelta(seconds=backoff_secs)

                    if fresh_item:
                        fresh_item.status = "PENDING"
                        fresh_item.next_eligible_send_at = next_retry_at
                        fresh_item.last_error = str(exc)
                        db.commit()

                    fail_iso = datetime.now(tz=timezone.utc).isoformat()
                    logger.warning(
                        f"QUEUE_RETRY | lead_id={lead_id} | correlation_id={correlation_id} | "
                        f"comm_event_id={comm_event_id} | queue_position={queue_position} | worker_id={worker_id} | "
                        f"retry_count={curr_attempts}/{self.max_attempts} | error={exc} | "
                        f"next_retry_in={backoff_secs}s | execution_time={exec_time:.2f}s | timestamp={fail_iso}"
                    )
                    DBLockManager.release_job_lock(db, lock_key)
                    return False
                else:
                    crud.update_communication_queue_status(db, item.id, status="FAILED", error=str(exc))
                    fail_iso = datetime.now(tz=timezone.utc).isoformat()
                    logger.error(
                        f"QUEUE_FAILED | lead_id={lead_id} | correlation_id={correlation_id} | "
                        f"comm_event_id={comm_event_id} | retry_count={curr_attempts}/{self.max_attempts} | queue_position={queue_position} | "
                        f"worker_id={worker_id} | execution_time={exec_time:.2f}s | error={exc} | timestamp={fail_iso}\n{err_trace}"
                    )
                    DBLockManager.release_job_lock(db, lock_key)
                    return False
            except Exception as outer_rb_err:
                try:
                    db.rollback()
                except Exception:
                    pass
                logger.error(
                    f"QUEUE_FAILURE_HANDLER_ERROR | lead_id={lead_id} | queue_id={item.id} | error={outer_rb_err}"
                )
                try:
                    DBLockManager.release_job_lock(db, lock_key)
                except Exception:
                    pass
                return False
            finally:
                db.close()


# Global singleton instance
_comm_queue_service: Optional[LeadCommunicationQueueService] = None


def get_lead_comm_queue_service() -> LeadCommunicationQueueService:
    """Get the global LeadCommunicationQueueService singleton."""
    global _comm_queue_service
    if _comm_queue_service is None:
        _comm_queue_service = LeadCommunicationQueueService()
    return _comm_queue_service
