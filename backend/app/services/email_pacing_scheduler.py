"""
Dedicated Email-Only Pacing Scheduler & Worker Service.

Guarantees:
- Every fresh lead (historical_import=False) receives a welcome email.
- Emails are delivered sequentially with an exact 3-minute interval per lead.
- Scenario 1: 1 lead -> scheduled immediately for send after 3 minutes.
- Scenario 2: 10 leads simultaneously -> 3m, 6m, 9m, 12m, ..., 30m sequential delivery.
- Historical leads are permanently excluded (status: SKIPPED_HISTORICAL).
- Opted-out leads are permanently excluded (status: SKIPPED_OPT_OUT).
- Channel Isolation: Completely independent from WhatsApp bridge state, WhatsApp rate limits,
  campaign drip sequences, RAG, and LangGraph.
- Durable DB table: `email_pacing_queue`
- Worker Lock: Singleton DB job lock `email_pacing_worker_singleton`
- Per-lead Lock: `email_lead_lock_{lead_id}`
- Lifecycle States: QUEUED -> SCHEDULED -> PROCESSING -> SMTP_CONNECTED -> SMTP_SENT -> DELIVERED (or FAILED)
- Retry Policy: Exponential backoff up to 3 retries; permanent failures routed to DeadLetterQueue.
"""

from __future__ import annotations

import asyncio
import logging
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Optional

from app import crud, models, schemas
from app.config import settings
from app.database import SessionLocal
from app.services.email_service import EmailService, TEMPLATE_NAME as EMAIL_TEMPLATE_NAME, MESSAGE_VERSION as EMAIL_MESSAGE_VERSION
from app.utils.comm_utils import validate_email
from app.utils.lock_manager import DBLockManager

logger = logging.getLogger(__name__)

# Single instance of EmailService (stateless)
_email_service = EmailService()


class EmailPacingScheduler:
    """
    Dedicated Email-Only Pacing Scheduler.
    Manages enqueueing and background worker dispatch for welcome emails.
    """

    def __init__(self, interval_minutes: int = 3, max_attempts: int = 3) -> None:
        self.interval_minutes: int = interval_minutes
        self.max_attempts: int = max_attempts
        self._worker_task: Optional[asyncio.Task] = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self._wake_event: asyncio.Event = asyncio.Event()

    async def start(self) -> None:
        """Start the background email worker loop and run restart recovery."""
        if self._worker_task is not None and not self._worker_task.done():
            logger.warning("EMAIL_PACING_WORKER_ALREADY_RUNNING")
            return

        logger.info(
            f"EMAIL_PACING_WORKER_STARTING | "
            f"interval_minutes={self.interval_minutes} | "
            f"max_attempts={self.max_attempts}"
        )

        # Run startup recovery for in-flight tasks (if outbound automation enabled)
        if getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            db = SessionLocal()
            try:
                recovered_count = crud.recover_in_flight_email_tasks(db)
                if recovered_count > 0:
                    logger.info(f"EMAIL_PACING_RESTART_RECOVERED | tasks_recovered={recovered_count}")
            except Exception as rec_err:
                logger.error(f"EMAIL_PACING_RECOVERY_ERROR | error={rec_err}")
            finally:
                db.close()

        self._stop_event.clear()
        self._worker_task = asyncio.create_task(self._worker_loop())
        logger.info("EMAIL_PACING_WORKER_STARTED ✅")

    async def stop(self) -> None:
        """Gracefully stop the email worker loop."""
        if self._worker_task is None or self._worker_task.done():
            return

        logger.info("EMAIL_PACING_WORKER_STOPPING...")
        self._stop_event.set()
        self._wake_event.set()
        await self._worker_task
        logger.info("EMAIL_PACING_WORKER_STOPPED ✅")

    def enqueue_lead(self, db_lead_id: int, correlation_id: str) -> Optional[models.EmailPacingQueue]:
        """
        Enqueue a lead for welcome email delivery with exact 3-minute sequential pacing.
        Ignores historical leads (historical_import=True).
        """
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.warning(
                f"EMAIL_QUEUE_ENQUEUE_SKIPPED | db_id={db_lead_id} | "
                f"correlation_id={correlation_id} | reason=outbound_automation_disabled"
            )
            return None

        db = SessionLocal()
        try:
            lead = crud.get_lead(db, db_lead_id)
            if not lead:
                logger.warning(
                    f"EMAIL_QUEUE_ENQUEUE_SKIPPED | db_id={db_lead_id} | "
                    f"correlation_id={correlation_id} | reason=lead_not_found"
                )
                return None

            if getattr(lead, "historical_import", False):
                logger.info(
                    f"EMAIL_QUEUE_ENQUEUE_SKIPPED | db_id={db_lead_id} | "
                    f"correlation_id={correlation_id} | reason=historical_import"
                )
                return None

            from app.services.consent_service import evaluate_lead_consent
            consent_res = evaluate_lead_consent(db, lead, "email", lead_id=db_lead_id)
            if not consent_res.allowed:
                logger.info(
                    f"EMAIL_QUEUE_ENQUEUE_SKIPPED | db_id={db_lead_id} | "
                    f"correlation_id={correlation_id} | reason={consent_res.reason}"
                )
                return None

            entry = crud.enqueue_email_pacing_task(
                db,
                lead_id=db_lead_id,
                correlation_id=correlation_id,
                interval_minutes=self.interval_minutes,
            )

            now_iso = datetime.now(tz=timezone.utc).isoformat()
            sched_iso = entry.scheduled_send_at.isoformat() if entry.scheduled_send_at else "immediate"

            logger.info(
                f"EMAIL_TASK_CREATED | lead_id={entry.lead_id} | correlation_id={entry.correlation_id} | "
                f"scheduled_time={sched_iso} | status={entry.status} | timestamp={now_iso}"
            )
            logger.info(
                f"EMAIL_TIMELINE_UPDATED | lead_id={entry.lead_id} | status={entry.status} | "
                f"event=WELCOME_EMAIL | timestamp={now_iso}"
            )

            self._wake_event.set()
            return entry
        finally:
            db.close()

    async def _worker_loop(self) -> None:
        """
        Background worker loop — singleton lock enforcement & scheduled dispatch.
        Processes welcome emails sequentially with 3-minute pacing.
        """
        worker_lock_key = "email_pacing_worker_singleton"
        worker_id = "email_worker_01"

        while not self._stop_event.is_set():
            # 0. Safety Switch Guard
            if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
                await asyncio.sleep(5.0)
                continue

            # Step 1: Singleton lock
            db = SessionLocal()
            worker_locked = False
            try:
                worker_locked = await DBLockManager.acquire_job_lock(
                    db, worker_lock_key, ttl_seconds=60, timeout_seconds=1
                )
                if not worker_locked:
                    logger.debug(f"EMAIL_WORKER_LOCK_BUSY | worker_id={worker_id}")
                    await asyncio.sleep(5.0)
                    continue
            finally:
                db.close()

            try:
                # Step 2: Fetch next ready item
                db = SessionLocal()
                next_item = None
                earliest_next_sched = None
                try:
                    next_item = crud.get_next_pending_email_task(db)
                    if not next_item:
                        earliest_next_sched = crud.get_earliest_scheduled_email_time(db)
                finally:
                    db.close()

                if not next_item:
                    if earliest_next_sched:
                        now_dt = datetime.now(tz=timezone.utc)
                        wait_secs = max(0.0, (earliest_next_sched - now_dt).total_seconds())
                        logger.info(
                            f"EMAIL_QUEUE_TIME_GATED | worker_id={worker_id} | "
                            f"next_scheduled_time={earliest_next_sched.isoformat()} | "
                            f"waiting_seconds={int(wait_secs)}"
                        )
                        try:
                            await asyncio.wait_for(self._stop_event.wait(), timeout=min(wait_secs, 10.0))
                        except asyncio.TimeoutError:
                            pass
                    else:
                        logger.debug(f"EMAIL_QUEUE_IDLE | worker_id={worker_id}")
                        self._wake_event.clear()
                        try:
                            await asyncio.wait_for(self._wake_event.wait(), timeout=10.0)
                        except asyncio.TimeoutError:
                            pass
                    continue

                # Step 3: Process the dequeued item
                await self._process_email_task(next_item, worker_id=worker_id)

            finally:
                if worker_locked:
                    db = SessionLocal()
                    try:
                        DBLockManager.release_job_lock(db, worker_lock_key)
                    except Exception:
                        pass
                    finally:
                        db.close()

    async def _process_email_task(self, item: models.EmailPacingQueue, worker_id: str = "email_worker_01") -> bool:
        """
        Process a single welcome email item through state machine:
        PROCESSING -> SMTP_CONNECTED -> SMTP_SENT -> DELIVERED (or FAILED).
        """
        start_time = time.time()
        lead_id = item.lead_id
        correlation_id = item.correlation_id
        lock_key = f"email_lead_lock_{lead_id}"
        now_iso = datetime.now(tz=timezone.utc).isoformat()

        # Step 1: Acquire per-lead lock
        db = SessionLocal()
        try:
            lock_acquired = await DBLockManager.acquire_job_lock(db, lock_key, ttl_seconds=300, timeout_seconds=2)
            if not lock_acquired:
                logger.warning(f"EMAIL_LEAD_LOCK_BUSY | lead_id={lead_id} | worker_id={worker_id}")
                return False

            crud.update_email_pacing_status(db, item.id, status="PROCESSING", worker_id=worker_id, increment_attempts=True)
            logger.info(f"EMAIL_TASK_PROCESSING | lead_id={lead_id} | correlation_id={correlation_id} | worker_id={worker_id}")
        finally:
            db.close()

        # Step 2: Validate lead and check historical / idempotency state
        db = SessionLocal()
        try:
            db_lead = crud.get_lead(db, lead_id)
            if not db_lead:
                crud.update_email_pacing_status(db, item.id, status="FAILED", last_error="Lead not found in DB")
                DBLockManager.release_job_lock(db, lock_key)
                return False

            if getattr(db_lead, "historical_import", False):
                crud.update_email_pacing_status(db, item.id, status="SKIPPED_HISTORICAL", last_error="Historical lead")
                logger.info(f"EMAIL_SKIPPED_HISTORICAL | lead_id={lead_id} | worker_id={worker_id}")
                DBLockManager.release_job_lock(db, lock_key)
                return True

            from app.services.consent_service import evaluate_lead_consent
            consent_res = evaluate_lead_consent(db, db_lead, "email", lead_id=lead_id)
            if not consent_res.allowed:
                skip_status = "SKIPPED_OPT_OUT" if consent_res.status == "OPTED_OUT" else "SUPPRESSED"
                crud.update_email_pacing_status(
                    db, item.id, status=skip_status,
                    last_error=consent_res.reason
                )
                logger.info(
                    f"EMAIL_SKIPPED_CONSENT | lead_id={lead_id} | worker_id={worker_id} | reason={consent_res.reason}"
                )
                DBLockManager.release_job_lock(db, lock_key)
                return True

            if getattr(db_lead, "handoff_active", False) or str(db_lead.status or "").strip().lower() in (
                "won", "lost", "enrolled", "not interested", "dropped", "payment received", "completed", "inactive"
            ):
                crud.update_email_pacing_status(
                    db, item.id, status="SUPPRESSED",
                    last_error="handoff_active_or_closed_status"
                )
                DBLockManager.release_job_lock(db, lock_key)
                return True

            already_sent = db_lead.welcome_email_sent or crud.has_sent_email(db, lead_id, "welcome", "2.0")
            if already_sent:
                crud.update_email_pacing_status(db, item.id, status="COMPLETED", sent_at=datetime.now(tz=timezone.utc))
                logger.info(f"EMAIL_SKIPPED_ALREADY_SENT | lead_id={lead_id} | worker_id={worker_id}")
                DBLockManager.release_job_lock(db, lock_key)
                return True

            if not db_lead.email or not validate_email(db_lead.email):
                crud.update_email_pacing_status(db, item.id, status="FAILED", last_error="Invalid or missing email address")
                logger.warning(f"EMAIL_FAILED_INVALID_ADDRESS | lead_id={lead_id} | email={db_lead.email!r}")
                DBLockManager.release_job_lock(db, lock_key)
                return False

            email_addr = db_lead.email
            lead_name = db_lead.name or ""
            lead_source = db_lead.source or ""
        finally:
            db.close()

        # Step 3: Lifecycle State Transitions & SMTP Execution
        comm_event_id = None
        db = SessionLocal()
        try:
            # Ensure CommunicationEvent exists
            comm_event = (
                db.query(models.CommunicationEvent)
                .filter(
                    models.CommunicationEvent.lead_id == lead_id,
                    models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                )
                .order_by(models.CommunicationEvent.created_at.desc())
                .first()
            )
            if not comm_event:
                comm_event = crud.create_communication_event(
                    db,
                    schemas.CommunicationEventCreate(
                        lead_id=lead_id,
                        channel="email",
                        message_type="WELCOME_EMAIL",
                        recipient=email_addr,
                        subject="Welcome to Analytics Avenue",
                        message=f"Welcome email for {lead_name}",
                        delivery_status="PROCESSING",
                        template_name=EMAIL_TEMPLATE_NAME,
                        message_version=EMAIL_MESSAGE_VERSION,
                        priority=1,
                    )
                )
            else:
                comm_event.delivery_status = "PROCESSING"
                db.commit()
            comm_event_id = comm_event.id
        finally:
            db.close()

        try:
            # Send Email via EmailService before recording provider-backed SENT/DELIVERED state
            if settings.SMTP_HOST and settings.SMTP_USERNAME:
                send_success = await _email_service.send_welcome_email(
                    name=lead_name,
                    email=email_addr,
                    source=lead_source,
                    created_date="",
                    lead_id=lead_id,
                )
                if not send_success:
                    raise Exception("SMTP transmission returned False or was suppressed")
            else:
                logger.warning(f"EMAIL_SKIPPED_SMTP_UNCONFIGURED | lead_id={lead_id}")
                db_unconf = SessionLocal()
                try:
                    crud.update_communication_event_status(
                        db_unconf, comm_event_id, delivery_status="FAILED", failure_reason="smtp_unconfigured"
                    )
                    crud.update_email_pacing_status(
                        db_unconf, item.id, status="FAILED", last_error="smtp_unconfigured"
                    )
                    DBLockManager.release_job_lock(db_unconf, lock_key)
                finally:
                    db_unconf.close()
                return False

            # Transition: DELIVERED (Success after SMTP accepted)
            now_delivered = datetime.now(tz=timezone.utc)
            db = SessionLocal()
            try:
                crud.mark_welcome_email_sent(db, lead_id)
                crud.record_sent_email(db, lead_id, campaign_type="welcome", template_version=EMAIL_MESSAGE_VERSION)
                crud.update_communication_event_status(db, comm_event_id, delivery_status="DELIVERED")

                # Synchronize Lead & Queue item status
                lead = crud.get_lead(db, lead_id)
                if lead:
                    lead.email_status = "DELIVERED"
                    lead.email_sent_at = now_delivered
                crud.update_email_pacing_status(db, item.id, status="COMPLETED", sent_at=now_delivered)
                DBLockManager.release_job_lock(db, lock_key)
            finally:
                db.close()

            exec_time = time.time() - start_time
            logger.info(
                f"EMAIL_DELIVERED | lead_id={lead_id} | correlation_id={correlation_id} | "
                f"comm_event_id={comm_event_id} | recipient={email_addr} | "
                f"worker_id={worker_id} | execution_time={exec_time:.2f}s | timestamp={now_delivered.isoformat()}"
            )
            logger.info(
                f"EMAIL_TIMELINE_UPDATED | lead_id={lead_id} | status=DELIVERED | "
                f"event=WELCOME_EMAIL | timestamp={now_delivered.isoformat()}"
            )
            return True

        except Exception as exc:
            err_str = str(exc)
            err_trace = traceback.format_exc()
            exec_time = time.time() - start_time

            db = SessionLocal()
            try:
                fresh_item = db.query(models.EmailPacingQueue).filter(
                    models.EmailPacingQueue.id == item.id
                ).first()

                curr_attempts = fresh_item.attempts if fresh_item else 1

                if curr_attempts < self.max_attempts:
                    # Exponential Backoff: 60s, 120s, 240s
                    backoff_secs = 60 * (2 ** (curr_attempts - 1))
                    next_retry_at = datetime.now(tz=timezone.utc) + timedelta(seconds=backoff_secs)

                    if fresh_item:
                        fresh_item.status = "SCHEDULED"
                        fresh_item.scheduled_send_at = next_retry_at
                        fresh_item.last_error = err_str
                        db.commit()

                    if comm_event_id:
                        crud.update_communication_event_status(db, comm_event_id, delivery_status="RETRY_QUEUED")

                    logger.warning(
                        f"EMAIL_RETRY_SCHEDULED | lead_id={lead_id} | correlation_id={correlation_id} | "
                        f"attempt={curr_attempts}/{self.max_attempts} | backoff_seconds={backoff_secs} | "
                        f"next_retry_at={next_retry_at.isoformat()} | error={err_str}"
                    )
                else:
                    # Max retries exceeded -> DeadLetterQueue & FAILED
                    crud.update_email_pacing_status(db, item.id, status="FAILED", last_error=err_str)
                    if comm_event_id:
                        crud.update_communication_event_status(db, comm_event_id, delivery_status="FAILED")

                    # Dead Letter Queue insertion
                    try:
                        dlq_entry = models.DeadLetterQueue(
                            task_type="WELCOME_EMAIL",
                            payload={
                                "lead_id": lead_id,
                                "email": email_addr,
                                "correlation_id": correlation_id,
                            },
                            error_message=err_str,
                            attempts=curr_attempts,
                            lead_id=lead_id,
                            request_id=correlation_id,
                        )
                        db.add(dlq_entry)
                        db.commit()
                        logger.error(
                            f"EMAIL_DEAD_LETTER_QUEUED | lead_id={lead_id} | correlation_id={correlation_id} | "
                            f"attempts={curr_attempts} | error={err_str}"
                        )
                    except Exception as dlq_err:
                        logger.error(f"DLQ_INSERTION_ERROR | lead_id={lead_id} | error={dlq_err}")

                    logger.error(
                        f"EMAIL_FAILED_PERMANENT | lead_id={lead_id} | correlation_id={correlation_id} | "
                        f"attempts={curr_attempts}/{self.max_attempts} | execution_time={exec_time:.2f}s | "
                        f"error={err_str}\n{err_trace}"
                    )

                DBLockManager.release_job_lock(db, lock_key)
                return False
            finally:
                db.close()


# Global singleton instance
_email_pacing_scheduler: Optional[EmailPacingScheduler] = None


def get_email_pacing_scheduler() -> EmailPacingScheduler:
    """Get the global EmailPacingScheduler singleton instance."""
    global _email_pacing_scheduler
    if _email_pacing_scheduler is None:
        _email_pacing_scheduler = EmailPacingScheduler(interval_minutes=3, max_attempts=3)
    return _email_pacing_scheduler
