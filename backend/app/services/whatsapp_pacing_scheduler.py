"""
Dedicated WhatsApp Send-Pacing Scheduler & Worker Service.

Guarantees:
- Single global send clock across all backend instances & restarts (`WhatsAppPacingState` table).
- Minimum interval between consecutive WhatsApp sends (default 5 min steady-state, 10 min warmup).
- Hourly volume cap (default 8 sends/hour steady-state, 4 sends/hour warmup).
- Graduated post-relink warm-up mode for 1 hour following a fresh QR scan.
- Bridge readiness & stabilization gate before dispatching any WhatsApp message.
- Worker Lock: Singleton DB job lock `whatsapp_pacing_worker_singleton`.
- Priority-ordered dispatch: AI Replies > Welcome > Group Notifications > Campaigns > Recovery.
- Retries respect pacing: Failed sends are re-queued and retried only through the pacer loop.
"""

from __future__ import annotations

import asyncio
import logging
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple, Dict, Any

from app import crud, models, schemas
from app.config import settings
from app.database import SessionLocal
from app.utils.lock_manager import DBLockManager

logger = logging.getLogger(__name__)


class WhatsAppPacingScheduler:
    """
    Dedicated WhatsApp-Only Pacing Scheduler and Worker.
    Single-threaded execution per cluster via DB JobLock.
    """

    def __init__(self) -> None:
        self._worker_task: Optional[asyncio.Task] = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self._wake_event: asyncio.Event = asyncio.Event()
        self._hourly_suppression_count: int = 0
        self._suppression_window_start: Optional[datetime] = None

    async def start(self) -> None:
        """Start the background WhatsApp worker loop."""
        if self._worker_task is not None and not self._worker_task.done():
            logger.warning("WHATSAPP_PACING_WORKER_ALREADY_RUNNING")
            return

        logger.info(
            f"WHATSAPP_PACING_WORKER_STARTING | "
            f"interval_seconds={settings.WHATSAPP_SEND_INTERVAL_SECONDS} | "
            f"warmup_interval_seconds={settings.WHATSAPP_POST_RELINK_INTERVAL_SECONDS} | "
            f"max_per_hour={settings.WHATSAPP_MAX_SENDS_PER_HOUR}"
        )

        self._stop_event.clear()
        self._worker_task = asyncio.create_task(self._worker_loop())
        logger.info("WHATSAPP_PACING_WORKER_STARTED ✅")

    async def stop(self) -> None:
        """Gracefully stop the WhatsApp worker loop."""
        if self._worker_task is None or self._worker_task.done():
            return

        logger.info("WHATSAPP_PACING_WORKER_STOPPING...")
        self._stop_event.set()
        self._wake_event.set()
        await self._worker_task
        logger.info("WHATSAPP_PACING_WORKER_STOPPED ✅")

    def wake(self) -> None:
        """Wake the worker loop immediately when a new task is pushed."""
        self._wake_event.set()

    def record_fresh_qr_relink(self) -> None:
        """Stamp DB with fresh QR scan timestamp for post-relink warm-up mode."""
        db = SessionLocal()
        try:
            state = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 1).first()
            now_dt = datetime.now(tz=timezone.utc)
            if not state:
                state = models.WhatsAppPacingState(id=1, last_relink_at=now_dt)
                db.add(state)
            else:
                state.last_relink_at = now_dt
            db.commit()
            logger.info(f"WHATSAPP_FRESH_QR_RELINK_RECORDED | timestamp={now_dt.isoformat()} | warmup_mode=ACTIVE (1 hour)")
        except Exception as e:
            logger.error(f"Error recording fresh QR relink in DB: {e}")
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            db.close()

    def _get_or_init_pacing_state(self, db) -> models.WhatsAppPacingState:
        state = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 1).first()
        if not state:
            state = models.WhatsAppPacingState(id=1, hourly_send_count=0)
            db.add(state)
            db.commit()
            db.refresh(state)
        return state

    async def _worker_loop(self) -> None:
        """
        Background worker loop — singleton lock enforcement & scheduled WhatsApp dispatch.
        """
        from app.services.bridge_readiness import get_bridge_readiness_watcher
        from app.services.outbound_queue import get_outbound_queue

        worker_lock_key = "whatsapp_pacing_worker_singleton"
        worker_id = "wa_worker_01"

        while not self._stop_event.is_set():
            # Step 1: Acquire singleton DB lock
            db = SessionLocal()
            worker_locked = False
            try:
                worker_locked = await DBLockManager.acquire_job_lock(
                    db, worker_lock_key, ttl_seconds=60, timeout_seconds=1
                )
                if not worker_locked:
                    logger.debug(f"WHATSAPP_WORKER_LOCK_BUSY | worker_id={worker_id}")
                    await asyncio.sleep(5.0)
                    continue
            finally:
                db.close()

            try:
                # Standby Gate: Under Meta Cloud API, OutboundQueue drains tasks directly
                if getattr(settings, "WHATSAPP_TRANSPORT", "cloud_api").lower() == "cloud_api":
                    self._wake_event.clear()
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=60.0)
                    except asyncio.TimeoutError:
                        pass
                    continue

                # Step 2: Bridge Readiness & Stabilization Gate
                watcher = get_bridge_readiness_watcher()
                if not watcher.is_ready() or not watcher.is_stabilized():
                    rem_stab = watcher.remaining_stabilization_seconds()
                    logger.info(
                        f"WHATSAPP_PACER_PAUSED | reason=bridge_unready_or_stabilizing | "
                        f"remaining_stabilization={int(rem_stab)}s"
                    )
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=10.0)
                    except asyncio.TimeoutError:
                        pass
                    continue

                # Step 3: Check Pacing Interval & Hourly Volume Limit
                now_dt = datetime.now(tz=timezone.utc)
                db = SessionLocal()
                required_delay = 0.0
                is_warmup = False
                try:
                    state = self._get_or_init_pacing_state(db)
                    
                    # Check warm-up state (within 1 hour of fresh QR relink)
                    if state.last_relink_at:
                        relink_at = state.last_relink_at
                        if relink_at.tzinfo is None:
                            relink_at = relink_at.replace(tzinfo=timezone.utc)
                        if (now_dt - relink_at).total_seconds() < 3600.0:
                            is_warmup = True

                    interval_sec = (
                        settings.WHATSAPP_POST_RELINK_INTERVAL_SECONDS
                        if is_warmup
                        else settings.WHATSAPP_SEND_INTERVAL_SECONDS
                    )
                    max_per_hour = (
                        settings.WHATSAPP_WARMUP_MAX_SENDS_PER_HOUR
                        if is_warmup
                        else settings.WHATSAPP_MAX_SENDS_PER_HOUR
                    )

                    # Hourly window check
                    window_start = state.hour_window_start
                    if window_start:
                        if window_start.tzinfo is None:
                            window_start = window_start.replace(tzinfo=timezone.utc)
                        if (now_dt - window_start).total_seconds() >= 3600.0:
                            state.hour_window_start = now_dt
                            state.hourly_send_count = 0
                            db.commit()
                    else:
                        state.hour_window_start = now_dt
                        state.hourly_send_count = 0
                        db.commit()

                    # 1. Volume cap delay check
                    if state.hourly_send_count >= max_per_hour:
                        window_start = state.hour_window_start
                        if window_start and window_start.tzinfo is None:
                            window_start = window_start.replace(tzinfo=timezone.utc)
                        window_age = (now_dt - window_start).total_seconds() if window_start else 3600.0
                        required_delay = max(required_delay, max(0.0, 3600.0 - window_age))
                        logger.warning(
                            f"WHATSAPP_PACER_HOURLY_CAP_REACHED | count={state.hourly_send_count}/{max_per_hour} | "
                            f"warmup={is_warmup} | wait_seconds={int(required_delay)}"
                        )

                    # 2. Inter-send interval delay check
                    if state.last_send_at:
                        last_send = state.last_send_at
                        if last_send.tzinfo is None:
                            last_send = last_send.replace(tzinfo=timezone.utc)
                        elapsed = (now_dt - last_send).total_seconds()
                        if elapsed < interval_sec:
                            inter_delay = interval_sec - elapsed
                            required_delay = max(required_delay, inter_delay)

                finally:
                    db.close()

                if required_delay > 0:
                    logger.info(
                        f"WHATSAPP_PACER_TIME_GATED | warmup_active={is_warmup} | "
                        f"waiting_seconds={int(required_delay)}"
                    )
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=min(required_delay, 15.0))
                    except asyncio.TimeoutError:
                        pass
                    continue

                # Step 4: Dequeue next WhatsApp task from priority queue
                outbound_q = get_outbound_queue()
                task_item = await outbound_q.pop_next_whatsapp_task()
                if not task_item:
                    # Queue is idle for WhatsApp
                    self._wake_event.clear()
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=10.0)
                    except asyncio.TimeoutError:
                        pass
                    continue

                priority, seq, task_type, payload, request_id, task_key = task_item

                # Step 5: Execute WhatsApp Send through pacer
                success, outcome = await self._dispatch_whatsapp_task(
                    outbound_q, payload, request_id, task_key
                )

                # Step 6: ALWAYS stamp Postgres last_send_at (on SUCCESS, SUPPRESSED, or FAILED)
                db = SessionLocal()
                try:
                    state = self._get_or_init_pacing_state(db)
                    now_stamp = datetime.now(tz=timezone.utc)
                    state.last_send_at = now_stamp
                    if success:
                        state.hourly_send_count = (state.hourly_send_count or 0) + 1
                    db.commit()
                    logger.info(
                        f"WHATSAPP_PACER_ATTEMPT_STAMPED | request_id={request_id} | outcome={outcome} | "
                        f"last_send_at={now_stamp.isoformat()} | hourly_count={state.hourly_send_count}"
                    )
                except Exception as st_err:
                    logger.error(f"Error updating WhatsApp pacing state: {st_err}")
                    try:
                        db.rollback()
                    except Exception:
                        pass
                finally:
                    db.close()

                # Step 7: Handle SUPPRESSED outcomes (backoff & canary alerting)
                if outcome == "SUPPRESSED":
                    now_dt = datetime.now(tz=timezone.utc)
                    if not self._suppression_window_start or (now_dt - self._suppression_window_start).total_seconds() >= 3600.0:
                        self._suppression_window_start = now_dt
                        self._hourly_suppression_count = 0
                    self._hourly_suppression_count += 1

                    if self._hourly_suppression_count > 5:
                        logger.critical(
                            f"WHATSAPP_PACER_SUPPRESSION_THRESHOLD_EXCEEDED | "
                            f"count={self._hourly_suppression_count}/5 in 1h | request_id={request_id} | "
                            f"action=escalated_critical_alert"
                        )

                    suppression_backoff = getattr(settings, "WHATSAPP_SUPPRESSION_BACKOFF_SECONDS", 60)
                    logger.warning(
                        f"WHATSAPP_PACER_SUPPRESSION_BACKOFF | request_id={request_id} | "
                        f"sleeping={suppression_backoff}s | reason=policy_rejection_not_transient"
                    )
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=float(suppression_backoff))
                    except asyncio.TimeoutError:
                        pass

            finally:
                if worker_locked:
                    db = SessionLocal()
                    try:
                        DBLockManager.release_job_lock(db, worker_lock_key)
                    except Exception:
                        pass
                    finally:
                        db.close()

    async def _dispatch_whatsapp_task(
        self, outbound_q: Any, payload: Dict[str, Any], request_id: str, task_key: str
    ) -> Tuple[bool, str]:
        """
        Dispatches a single WhatsApp task via outbound_q._send_whatsapp, with retry handling.
        Returns: (success: bool, outcome: str) where outcome in ("SUCCESS", "SUPPRESSED", "FAILED")
        """
        event_id = payload.get("event_id")
        if event_id:
            outbound_q._update_event_status(event_id, "PROCESSING")

        # Validate Outbound Policy
        from app.services.outbound_policy import OutboundPolicyManager
        db = SessionLocal()
        try:
            category = outbound_q.resolve_outbound_category(
                payload,
                priority=payload.get("queue_priority"),
            )
            inbound_wamid = outbound_q._extract_inbound_id(payload)
            has_inbound_ctx = outbound_q._has_inbound_context(payload, db)

            logger.info(
                f"[{request_id}] OUTBOUND_CATEGORY_AFTER_RETRIEVAL | event_id={event_id} | "
                f"lead_id={payload.get('lead_id')} | message_category={category.value} | "
                f"original_message_type={payload.get('original_message_type')} | "
                f"payload_message_type={payload.get('message_type')}"
            )

            recipient = payload.get("phone") or payload.get("group_name") or "unknown"
            valid, reason = OutboundPolicyManager.validate_and_log_outbound(
                db=db,
                to=recipient,
                message=payload.get("message", ""),
                category=category,
                originating_module="whatsapp_pacing_scheduler",
                request_id=request_id,
                lead_id=payload.get("lead_id"),
                trigger_source=payload.get("trigger_source") or "pacer_execution",
                idempotency_key=task_key,
                inbound_wamid=inbound_wamid,
                has_inbound_context=has_inbound_ctx,
            )
            if not valid:
                is_opt_out = "OPTED_OUT" in reason.upper() or "opt_out" in reason.lower()
                supp_status = "OPTED_OUT" if is_opt_out else "SUPPRESSED"
                logger.warning(f"[{request_id}] WHATSAPP_PACER_SUPPRESSED | event_id={event_id} | status={supp_status} | reason={reason}")
                if event_id:
                    outbound_q._update_event_status(
                        event_id,
                        supp_status,
                        error_msg=reason,
                        suppression_reason=reason,
                    )
                outbound_q._pending_tasks.discard(task_key)
                return False, "SUPPRESSED"
        finally:
            try:
                db.close()
            except Exception:
                pass

        try:
            logger.info(f"[{request_id}] WHATSAPP_PACER_DISPATCH | lead_id={payload.get('lead_id')} | recipient={recipient}")
            await outbound_q._send_whatsapp(payload, request_id)

            wamid = payload.get("_last_wamid")
            prov_status = payload.get("_provider_status") or "accepted"
            outbound_q.complete_whatsapp_task(payload, request_id, wamid=wamid, prov_status=prov_status)
            await outbound_q._record_success_in_db("whatsapp", payload, request_id)
            logger.info(f"[{request_id}] WHATSAPP_SEND_SUCCESS | event_id={event_id} | wamid={wamid}")
            outbound_q._pending_tasks.discard(task_key)
            return True, "SUCCESS"

        except Exception as e:
            error_str = str(e)
            from app.services.whatsapp_client import MetaRecipientNotAllowlistedError, MetaTemplateNotFoundError
            is_permanent = isinstance(e, (MetaRecipientNotAllowlistedError, MetaTemplateNotFoundError)) or "131030" in error_str or "132001" in error_str
            logger.error(f"[{request_id}] WHATSAPP_PACER_SEND_FAILED | error={error_str} | permanent={is_permanent}")

            # Re-enqueue for retry through the pacer on a future iteration if not permanent
            attempts = payload.get("_attempts", 0) + 1
            payload["_attempts"] = attempts
            if attempts < 3 and not is_permanent:
                if event_id:
                    outbound_q._update_event_status(event_id, "RETRYING", error_msg=error_str)
                logger.info(f"[{request_id}] WHATSAPP_PACER_REQUEUED | attempt={attempts}/3")
                requeue_prio = payload.get("queue_priority", 1)
                outbound_q.requeue_whatsapp_task(payload, request_id, task_key, priority=requeue_prio)
            else:
                if event_id:
                    outbound_q._update_event_status(event_id, "DEAD_LETTER", error_msg=error_str)
                outbound_q.fail_whatsapp_task(payload, request_id, error_str, is_permanent=is_permanent)
                outbound_q._total_dlq += 1
                outbound_q._total_failed += 1
                outbound_q._pending_tasks.discard(task_key)

            return False, "FAILED"


# Global singleton instance
_whatsapp_pacing_scheduler: Optional[WhatsAppPacingScheduler] = None


def get_whatsapp_pacing_scheduler() -> WhatsAppPacingScheduler:
    """Get the global WhatsAppPacingScheduler singleton instance."""
    global _whatsapp_pacing_scheduler
    if _whatsapp_pacing_scheduler is None:
        _whatsapp_pacing_scheduler = WhatsAppPacingScheduler()
    return _whatsapp_pacing_scheduler
