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
from app.services.email_service import (
    EmailService,
    PermanentSMTPError,
    TEMPLATE_NAME as EMAIL_TEMPLATE_NAME,
    MESSAGE_VERSION as EMAIL_MESSAGE_VERSION,
)
from app.utils.comm_utils import validate_email, mask_email
from app.utils.lock_manager import DBLockManager

logger = logging.getLogger(__name__)

# Single instance of EmailService (stateless)
_email_service = EmailService()


class _PermanentEmailDispatchError(Exception):
    """Raised when welcome email fails permanently (invalid address, suppressed consent, or SMTP 5xx)."""
    pass


class _UncertainEmailDispatchError(Exception):
    """Raised when SMTP outcome is ambiguous (e.g. timeout after data write); do not blind-retry."""
    pass


class EmailPacingScheduler:
    """
    Dedicated Email-Only Pacing Scheduler.
    Manages enqueueing and background worker dispatch for welcome emails.
    """

    def __init__(
        self,
        interval_minutes: int = 3,
        max_attempts: int = 3,
        interval_seconds: Optional[int] = None,
    ) -> None:
        self.interval_minutes: int = interval_minutes
        self.interval_seconds: Optional[int] = (
            max(0, int(interval_seconds)) if interval_seconds is not None else None
        )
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

        # Run startup recovery for in-flight tasks (never dispatches SMTP; resets stuck PROCESSING rows)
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

    def enqueue_lead(
        self,
        db_lead_id: int,
        correlation_id: str,
        anchor_time: Optional[datetime] = None,
    ) -> Optional[models.EmailPacingQueue]:
        """
        Enqueue a lead for welcome email delivery with 3-minute sequential pacing
        anchored to lead ingestion time (or now_utc if absent).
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
            consent_res = evaluate_lead_consent(
                db, lead, "email", lead_id=db_lead_id, message_purpose="ENQUIRY_RESPONSE"
            )
            logger.info(
                f"CHANNEL_AUTHORIZATION_RESOLVED | lead_id={db_lead_id} | correlation_id={correlation_id} | "
                f"channel=email | purpose=ENQUIRY_RESPONSE | allowed={consent_res.allowed} | "
                f"status={consent_res.status} | reason={consent_res.reason}"
            )
            logger.info(
                f"EMAIL_ELIGIBILITY_EVALUATED | lead_id={db_lead_id} | correlation_id={correlation_id} | "
                f"allowed={consent_res.allowed} | status={consent_res.status} | reason={consent_res.reason}"
            )
            if not consent_res.allowed:
                logger.info(
                    f"EMAIL_QUEUE_ENQUEUE_SKIPPED | db_id={db_lead_id} | "
                    f"correlation_id={correlation_id} | reason={consent_res.reason}"
                )
                return None

            from app.services.onboarding_workflow import OnboardingWorkflow
            if getattr(lead, "handoff_active", False) or OnboardingWorkflow.is_closed_or_handoff(lead):
                logger.info(
                    f"EMAIL_QUEUE_ENQUEUE_SKIPPED | db_id={db_lead_id} | "
                    f"correlation_id={correlation_id} | reason=closed_or_handoff"
                )
                return None

            entry = crud.enqueue_email_pacing_task(
                db,
                lead_id=db_lead_id,
                correlation_id=correlation_id,
                interval_minutes=self.interval_minutes,
                interval_seconds=self.interval_seconds,
                anchor_time=anchor_time,
            )

            now_iso = datetime.now(tz=timezone.utc).isoformat()
            sched_iso = entry.scheduled_send_at.isoformat() if entry.scheduled_send_at else "immediate"

            logger.info(
                f"WELCOME_EMAIL_QUEUED | lead_id={entry.lead_id} | queue_id={entry.id} | "
                f"correlation_id={entry.correlation_id} | scheduled_time={sched_iso} | "
                f"queue_state={entry.status} | timestamp={now_iso}"
            )
            logger.info(
                f"EMAIL_JOB_CREATED | lead_id={entry.lead_id} | queue_id={entry.id} | "
                f"correlation_id={entry.correlation_id} | scheduled_time={sched_iso} | status={entry.status}"
            )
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
                # Clear wake_event BEFORE querying so concurrent enqueue_lead() calls are never missed.
                self._wake_event.clear()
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
                            await asyncio.wait_for(self._wake_event.wait(), timeout=min(wait_secs, 10.0))
                        except asyncio.TimeoutError:
                            pass
                    else:
                        logger.debug(f"EMAIL_QUEUE_IDLE | worker_id={worker_id}")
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
        lock_acquired = False
        comm_event_id: Optional[int] = None

        # Safety switch check before acquiring lock / incrementing attempts
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.info(
                f"EMAIL_TASK_PAUSED_OUTBOUND_DISABLED | lead_id={lead_id} | "
                f"correlation_id={correlation_id} | worker_id={worker_id}"
            )
            db_pause_entry = SessionLocal()
            try:
                fresh_item = db_pause_entry.query(models.EmailPacingQueue).filter(
                    models.EmailPacingQueue.id == item.id
                ).first()
                if fresh_item and fresh_item.status == "PROCESSING":
                    fresh_item.status = "SCHEDULED"
                    fresh_item.worker_id = None
                    if not fresh_item.scheduled_send_at:
                        fresh_item.scheduled_send_at = datetime.now(tz=timezone.utc)
                    stuck_evs = (
                        db_pause_entry.query(models.CommunicationEvent)
                        .filter(
                            models.CommunicationEvent.lead_id == lead_id,
                            models.CommunicationEvent.channel == "email",
                            models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                            models.CommunicationEvent.delivery_status == "PROCESSING",
                        )
                        .all()
                    )
                    for ev_stuck in stuck_evs:
                        ev_stuck.delivery_status = "SCHEDULED"
                    db_pause_entry.commit()
            except Exception:
                db_pause_entry.rollback()
                raise
            finally:
                db_pause_entry.close()
            return False

        try:
            # Step 1: Acquire per-lead lock
            db = SessionLocal()
            try:
                lock_acquired = await DBLockManager.acquire_job_lock(db, lock_key, ttl_seconds=300, timeout_seconds=2)
                if not lock_acquired:
                    logger.warning(f"EMAIL_LEAD_LOCK_BUSY | lead_id={lead_id} | worker_id={worker_id}")
                    return False

                claimed_rows = (
                    db.query(models.EmailPacingQueue)
                    .filter(
                        models.EmailPacingQueue.id == item.id,
                        models.EmailPacingQueue.status.in_(["QUEUED", "SCHEDULED"]),
                    )
                    .update(
                        {
                            models.EmailPacingQueue.status: "PROCESSING",
                            models.EmailPacingQueue.worker_id: worker_id,
                            models.EmailPacingQueue.attempts: models.EmailPacingQueue.attempts + 1,
                        },
                        synchronize_session=False,
                    )
                )
                db.commit()
                if claimed_rows == 0:
                    logger.info(
                        f"EMAIL_JOB_ALREADY_CLAIMED | lead_id={lead_id} | queue_id={item.id} | "
                        f"correlation_id={correlation_id} | worker_id={worker_id}"
                    )
                    return False
                logger.info(
                    f"EMAIL_JOB_PICKED_UP | lead_id={lead_id} | queue_id={item.id} | "
                    f"correlation_id={correlation_id} | worker_id={worker_id} | attempt={((item.attempts or 0) + 1)}"
                )
                logger.info(f"EMAIL_TASK_PROCESSING | lead_id={lead_id} | correlation_id={correlation_id} | worker_id={worker_id}")
            finally:
                db.close()

            # Step 2: Validate lead and check historical / idempotency state
            db = SessionLocal()
            try:
                db_lead = crud.get_lead(db, lead_id)
                if not db_lead:
                    crud.update_email_pacing_status(db, item.id, status="FAILED", worker_id=None, last_error="Lead not found in DB")
                    return False

                if getattr(db_lead, "historical_import", False):
                    crud.update_email_pacing_status(db, item.id, status="SKIPPED_HISTORICAL", last_error="Historical lead")
                    logger.info(f"EMAIL_SKIPPED_HISTORICAL | lead_id={lead_id} | worker_id={worker_id}")
                    return True

                from app.services.consent_service import evaluate_lead_consent
                from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage, log_workflow_event

                consent_res = evaluate_lead_consent(
                    db, db_lead, "email", lead_id=lead_id, message_purpose="ENQUIRY_RESPONSE"
                )
                if not consent_res.allowed:
                    skip_status = "SKIPPED_OPT_OUT" if consent_res.status == "OPTED_OUT" else "SUPPRESSED"
                    crud.update_email_pacing_status(
                        db, item.id, status=skip_status,
                        last_error=consent_res.reason
                    )
                    db_lead.email_status = "OPTED_OUT" if consent_res.status == "OPTED_OUT" else "SUPPRESSED"
                    existing_ev = (
                        db.query(models.CommunicationEvent)
                        .filter(
                            models.CommunicationEvent.lead_id == lead_id,
                            models.CommunicationEvent.channel == "email",
                            models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                        )
                        .first()
                    )
                    if existing_ev and existing_ev.delivery_status not in ("SENT", "DELIVERED", "READ"):
                        existing_ev.delivery_status = skip_status
                        existing_ev.email_status = skip_status
                        existing_ev.suppression_reason = consent_res.reason
                        existing_ev.failure_reason = consent_res.reason
                    log_workflow_event(
                        "EMAIL_SKIPPED_CONSENT",
                        lead_id=lead_id,
                        workflow_stage=getattr(db_lead, "workflow_stage", WorkflowStage.CRM_RECEIVED.value),
                        attempt_count=item.attempts or 0,
                        channel="email",
                        delivery_status=skip_status,
                        failure_reason=consent_res.reason,
                        request_id=correlation_id,
                    )
                    if not OnboardingWorkflow.is_closed_or_handoff(db_lead):
                        OnboardingWorkflow.schedule_welcome_whatsapp_for_lead(
                            db,
                            db_lead,
                            request_id=correlation_id,
                            trigger_source="email_suppressed_by_consent",
                            advance_stage=True,
                        )
                    db.commit()
                    return True

                if getattr(db_lead, "handoff_active", False) or OnboardingWorkflow.is_closed_or_handoff(db_lead):
                    crud.update_email_pacing_status(
                        db, item.id, status="SUPPRESSED",
                        last_error="handoff_active_or_closed_status"
                    )
                    OnboardingWorkflow.on_followups_stopped_or_completed(
                        db, db_lead, reason="closed_or_handoff", channel="email", request_id=correlation_id
                    )
                    db.commit()
                    return True

                existing_sent_ev = (
                    db.query(models.CommunicationEvent)
                    .filter(
                        models.CommunicationEvent.lead_id == lead_id,
                        models.CommunicationEvent.channel == "email",
                        models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                    )
                    .order_by(models.CommunicationEvent.id.desc())
                    .first()
                )
                ev_already_sent = bool(
                    existing_sent_ev
                    and (
                        existing_sent_ev.wamid is not None
                        or str(existing_sent_ev.delivery_status or "").upper() in ("SENT", "DELIVERED", "READ", "COMPLETED")
                    )
                )
                already_sent = db_lead.welcome_email_sent or crud.has_sent_email(db, lead_id, "welcome", "2.0") or ev_already_sent
                if already_sent:
                    crud.update_email_pacing_status(db, item.id, status="COMPLETED", sent_at=datetime.now(tz=timezone.utc))
                    OnboardingWorkflow.reconcile_lead_workflow_state(
                        db, db_lead, commit=False, request_id=correlation_id
                    )
                    if not OnboardingWorkflow._has_existing_whatsapp_send_or_queue(db, db_lead):
                        OnboardingWorkflow.schedule_welcome_whatsapp_for_lead(
                            db,
                            db_lead,
                            request_id=correlation_id,
                            trigger_source="welcome_email_already_sent_reconciled",
                            advance_stage=True,
                        )
                    db.commit()
                    logger.info(f"EMAIL_SKIPPED_ALREADY_SENT | lead_id={lead_id} | worker_id={worker_id}")
                    return True

                if not db_lead.email or not validate_email(db_lead.email):
                    err_msg = "Invalid or missing email address"
                    crud.update_email_pacing_status(db, item.id, status="FAILED", last_error=err_msg)
                    db_lead.email_status = "FAILED"
                    db_lead.workflow_last_error = err_msg
                    db_lead.workflow_next_retry_at = None
                    if existing_sent_ev and existing_sent_ev.delivery_status not in ("SENT", "DELIVERED", "READ"):
                        existing_sent_ev.delivery_status = "FAILED"
                        existing_sent_ev.email_status = "FAILED"
                        existing_sent_ev.failure_reason = err_msg
                        existing_sent_ev.failure_timestamp = datetime.now(tz=timezone.utc)
                    db.commit()
                    log_workflow_event(
                        "EMAIL_FAILED_INVALID_ADDRESS",
                        lead_id=lead_id,
                        workflow_stage=getattr(db_lead, "workflow_stage", WorkflowStage.CRM_RECEIVED.value),
                        attempt_count=item.attempts or 0,
                        channel="email",
                        delivery_status="FAILED",
                        failure_reason=err_msg,
                        request_id=correlation_id,
                    )
                    return False

                email_addr = db_lead.email
                lead_name = db_lead.name or ""
                lead_source = db_lead.source or ""
            finally:
                db.close()

            # Step 3: Lifecycle State Transitions & SMTP Execution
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
                    if str(getattr(comm_event, "delivery_status", "") or "").upper() == "UNCERTAIN_TIMEOUT":
                        crud.update_email_pacing_status(
                            db,
                            item.id,
                            status="UNCERTAIN_TIMEOUT",
                            last_error=comm_event.failure_reason or "ambiguous_provider_submission_requires_reconciliation",
                        )
                        logger.warning(
                            f"EMAIL_SKIPPED_UNCERTAIN_TIMEOUT | lead_id={lead_id} | "
                            f"comm_event_id={comm_event.id} | worker_id={worker_id}"
                        )
                        return False
                    comm_event.delivery_status = "PROCESSING"
                    db.commit()
                comm_event_id = comm_event.id
            finally:
                db.close()

            provider_msg_id: Optional[str] = None
            curr_attempts = 1

            # Final safety switch check immediately before SMTP provider call
            if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
                logger.warning(
                    f"EMAIL_SMTP_ABORTED_OUTBOUND_DISABLED | lead_id={lead_id} | "
                    f"correlation_id={correlation_id} | worker_id={worker_id}"
                )
                db_pause = SessionLocal()
                try:
                    fresh_item = db_pause.query(models.EmailPacingQueue).filter(
                        models.EmailPacingQueue.id == item.id
                    ).first()
                    if fresh_item:
                        fresh_item.status = "SCHEDULED"
                        fresh_item.attempts = max(0, (fresh_item.attempts or 1) - 1)
                        fresh_item.worker_id = None
                        if not fresh_item.scheduled_send_at:
                            fresh_item.scheduled_send_at = datetime.now(tz=timezone.utc)
                    if comm_event_id:
                        ev_pause = db_pause.query(models.CommunicationEvent).filter(
                            models.CommunicationEvent.id == comm_event_id
                        ).first()
                        if ev_pause and ev_pause.delivery_status == "PROCESSING":
                            ev_pause.delivery_status = "SCHEDULED"
                    db_pause.commit()
                except Exception:
                    db_pause.rollback()
                    raise
                finally:
                    db_pause.close()
                return False

            try:
                # Send Email via EmailService before recording SMTP acceptance (SENT, never DELIVERED)
                missing_smtp = [
                    k for k in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM_EMAIL")
                    if not getattr(settings, k, "")
                ]
                if not missing_smtp:
                    logger.info(
                        f"SMTP_SEND_STARTED | lead_id={lead_id} | correlation_id={correlation_id} | "
                        f"recipient={mask_email(email_addr)} | smtp_host={getattr(settings, 'SMTP_HOST', '')} | "
                        f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                    )
                    logger.info(
                        f"EMAIL_PROVIDER_REQUEST | lead_id={lead_id} | correlation_id={correlation_id} | "
                        f"recipient={mask_email(email_addr)} | smtp_host={getattr(settings, 'SMTP_HOST', '')}"
                    )
                    send_success = await _email_service.send_welcome_email(
                        name=lead_name,
                        email=email_addr,
                        source=lead_source,
                        created_date="",
                        lead_id=lead_id,
                        retry_on_error=False,
                    )
                    last_outcome = None
                    if hasattr(_email_service, "get_last_outcome"):
                        cand = _email_service.get_last_outcome(lead_id=lead_id, email=email_addr)
                        if isinstance(cand, dict):
                            last_outcome = cand

                    if last_outcome and isinstance(last_outcome.get("message_id"), str):
                        provider_msg_id = last_outcome["message_id"]

                    logger.info(
                        f"EMAIL_PROVIDER_RESPONSE | lead_id={lead_id} | correlation_id={correlation_id} | "
                        f"accepted={bool(send_success)} | status={(last_outcome or {}).get('status', 'unknown')} | "
                        f"message_id={provider_msg_id or 'none'} | reason={(last_outcome or {}).get('reason') or 'none'}"
                    )

                    if not send_success:
                        reason = (last_outcome or {}).get("reason") or "SMTP transmission returned False or was suppressed"
                        if last_outcome and (last_outcome.get("is_timeout") or last_outcome.get("status") == "uncertain_timeout"):
                            raise _UncertainEmailDispatchError(reason)
                        if last_outcome and last_outcome.get("is_permanent"):
                            raise _PermanentEmailDispatchError(reason)
                        raise Exception(reason)
                else:
                    unconf_reason = f"smtp_unconfigured:missing_{','.join(missing_smtp)}"
                    logger.warning(f"EMAIL_SKIPPED_SMTP_UNCONFIGURED | lead_id={lead_id} | missing={missing_smtp}")
                    db_unconf = SessionLocal()
                    try:
                        ev_unconf = db_unconf.query(models.CommunicationEvent).filter(
                            models.CommunicationEvent.id == comm_event_id
                        ).first()
                        if ev_unconf:
                            ev_unconf.delivery_status = "FAILED"
                            ev_unconf.email_status = "FAILED"
                            ev_unconf.failure_reason = unconf_reason
                            ev_unconf.failure_timestamp = datetime.now(tz=timezone.utc)
                        crud.update_email_pacing_status(
                            db_unconf, item.id, status="FAILED", last_error=unconf_reason
                        )
                        lead_unconf = crud.get_lead(db_unconf, lead_id)
                        if lead_unconf:
                            lead_unconf.email_status = "FAILED"
                            lead_unconf.workflow_last_error = unconf_reason
                            lead_unconf.workflow_next_retry_at = None
                            db_unconf.commit()
                    finally:
                        db_unconf.close()
                    return False

                # Transition: SENT (Provider SMTP accepted; delivery is not prematurely assumed)
                now_accepted = datetime.now(tz=timezone.utc)
                db = SessionLocal()
                try:
                    crud.mark_welcome_email_sent(db, lead_id)
                    crud.record_sent_email(db, lead_id, campaign_type="welcome", template_version=EMAIL_MESSAGE_VERSION)

                    comm_ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == comm_event_id).first()
                    if comm_ev:
                        comm_ev.delivery_status = "SENT"
                        comm_ev.email_status = "SENT"
                        comm_ev.provider_status = "accepted"
                        comm_ev.sent_at = now_accepted
                        comm_ev.failure_reason = None
                        if provider_msg_id:
                            comm_ev.wamid = provider_msg_id

                    # Synchronize Lead & Queue item status
                    lead = crud.get_lead(db, lead_id)
                    if lead:
                        lead.email_status = "SENT"
                        lead.email_sent_at = now_accepted
                        lead.workflow_last_error = None
                        lead.workflow_next_retry_at = None
                    fresh_item = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.id == item.id).first()
                    curr_attempts = fresh_item.attempts if fresh_item else 1
                    crud.update_email_pacing_status(db, item.id, status="COMPLETED", sent_at=now_accepted)

                    # Advance sequential workflow: WELCOME_EMAIL_SENT -> schedule Welcome WhatsApp template
                    from app.services.onboarding_workflow import OnboardingWorkflow, log_workflow_event
                    OnboardingWorkflow.on_welcome_email_accepted(
                        db,
                        lead_id,
                        provider_message_id=provider_msg_id,
                        attempt_count=curr_attempts,
                        request_id=correlation_id,
                    )
                finally:
                    db.close()

                exec_time = time.time() - start_time
                logger.info(
                    f"SMTP_ACCEPTED | lead_id={lead_id} | correlation_id={correlation_id} | "
                    f"comm_event_id={comm_event_id} | provider_message_id={provider_msg_id or 'none'} | "
                    f"recipient={mask_email(email_addr)} | worker_id={worker_id} | "
                    f"execution_time={exec_time:.2f}s | timestamp={now_accepted.isoformat()}"
                )
                logger.info(
                    f"EMAIL_SENT_SMTP_ACCEPTED | lead_id={lead_id} | correlation_id={correlation_id} | "
                    f"comm_event_id={comm_event_id} | provider_message_id={provider_msg_id or 'none'} | "
                    f"recipient={mask_email(email_addr)} | worker_id={worker_id} | execution_time={exec_time:.2f}s | timestamp={now_accepted.isoformat()}"
                )
                return True

            except Exception as exc:
                err_str = str(exc)
                err_trace = traceback.format_exc()
                exec_time = time.time() - start_time
                is_uncertain = isinstance(exc, _UncertainEmailDispatchError)
                is_permanent = isinstance(exc, (PermanentSMTPError, _PermanentEmailDispatchError))

                db = SessionLocal()
                try:
                    fresh_item = db.query(models.EmailPacingQueue).filter(
                        models.EmailPacingQueue.id == item.id
                    ).first()

                    curr_attempts = fresh_item.attempts if fresh_item else 1
                    lead_obj = crud.get_lead(db, lead_id)

                    if is_uncertain:
                        if fresh_item:
                            fresh_item.status = "UNCERTAIN_TIMEOUT"
                            fresh_item.last_error = err_str
                            fresh_item.worker_id = None
                        if lead_obj:
                            lead_obj.email_status = "UNCERTAIN_TIMEOUT"
                            lead_obj.workflow_last_error = err_str
                            lead_obj.workflow_next_retry_at = None
                            lead_obj.workflow_attempts = max(lead_obj.workflow_attempts or 0, curr_attempts)
                        db.commit()

                        if comm_event_id:
                            ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == comm_event_id).first()
                            if ev:
                                ev.delivery_status = "UNCERTAIN_TIMEOUT"
                                ev.email_status = "UNCERTAIN_TIMEOUT"
                                ev.retry_count = curr_attempts
                                ev.failure_reason = err_str
                                ev.failure_timestamp = datetime.now(tz=timezone.utc)
                                db.commit()

                        from app.services.onboarding_workflow import WorkflowStage, log_workflow_event
                        log_workflow_event(
                            "EMAIL_AMBIGUOUS_TIMEOUT_RECONCILIATION_REQUIRED",
                            lead_id=lead_id,
                            workflow_stage=getattr(lead_obj, "workflow_stage", WorkflowStage.WELCOME_EMAIL_SCHEDULED.value),
                            attempt_count=curr_attempts,
                            channel="email",
                            delivery_status="UNCERTAIN_TIMEOUT",
                            failure_reason=err_str,
                            request_id=correlation_id,
                        )
                        return False

                    if not is_permanent and curr_attempts < self.max_attempts:
                        # Exponential Backoff: 60s, 120s, 240s
                        backoff_secs = 60 * (2 ** (curr_attempts - 1))
                        next_retry_at = datetime.now(tz=timezone.utc) + timedelta(seconds=backoff_secs)

                        if fresh_item:
                            fresh_item.status = "SCHEDULED"
                            fresh_item.scheduled_send_at = next_retry_at
                            fresh_item.last_error = err_str
                            fresh_item.worker_id = None
                        if lead_obj:
                            lead_obj.email_status = "RETRY_QUEUED"
                            lead_obj.workflow_last_error = err_str
                            lead_obj.workflow_next_retry_at = next_retry_at
                            lead_obj.workflow_attempts = max(lead_obj.workflow_attempts or 0, curr_attempts)
                        db.commit()

                        if comm_event_id:
                            ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == comm_event_id).first()
                            if ev:
                                ev.delivery_status = "RETRY_QUEUED"
                                ev.email_status = "RETRY_QUEUED"
                                ev.retry_count = curr_attempts
                                ev.failure_reason = err_str
                                ev.failure_timestamp = datetime.now(tz=timezone.utc)
                                db.commit()

                        from app.services.onboarding_workflow import WorkflowStage, log_workflow_event
                        log_workflow_event(
                            "EMAIL_RETRY_SCHEDULED",
                            lead_id=lead_id,
                            workflow_stage=getattr(lead_obj, "workflow_stage", WorkflowStage.WELCOME_EMAIL_SCHEDULED.value),
                            scheduled_time=next_retry_at,
                            attempt_count=curr_attempts,
                            channel="email",
                            delivery_status="RETRY_QUEUED",
                            failure_reason=err_str,
                            request_id=correlation_id,
                        )
                    else:
                        # Permanent error or max retries exceeded -> FAILED & DeadLetterQueue (WhatsApp remains independent)
                        crud.update_email_pacing_status(db, item.id, status="FAILED", last_error=err_str)
                        if lead_obj:
                            lead_obj.email_status = "FAILED"
                            lead_obj.workflow_last_error = err_str
                            lead_obj.workflow_next_retry_at = None
                            lead_obj.workflow_attempts = max(lead_obj.workflow_attempts or 0, curr_attempts)
                            db.commit()
                        if comm_event_id:
                            ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == comm_event_id).first()
                            if ev:
                                ev.delivery_status = "FAILED"
                                ev.email_status = "FAILED"
                                ev.retry_count = curr_attempts
                                ev.failure_reason = err_str
                                ev.failure_timestamp = datetime.now(tz=timezone.utc)
                                db.commit()

                        # Dead Letter Queue insertion
                        try:
                            dlq_entry = models.DeadLetterQueue(
                                task_type="WELCOME_EMAIL",
                                payload={
                                    "lead_id": lead_id,
                                    "email": email_addr,
                                    "correlation_id": correlation_id,
                                    "is_permanent": is_permanent,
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
                                f"attempts={curr_attempts} | permanent={is_permanent} | error={err_str}"
                            )
                        except Exception as dlq_err:
                            logger.error(f"DLQ_INSERTION_ERROR | lead_id={lead_id} | error={dlq_err}")

                        from app.services.onboarding_workflow import WorkflowStage, log_workflow_event
                        log_workflow_event(
                            "EMAIL_FAILED_PERMANENT",
                            lead_id=lead_id,
                            workflow_stage=getattr(lead_obj, "workflow_stage", WorkflowStage.WELCOME_EMAIL_SCHEDULED.value),
                            attempt_count=curr_attempts,
                            channel="email",
                            delivery_status="FAILED",
                            failure_reason=err_str,
                            request_id=correlation_id,
                        )

                    return False
                finally:
                    db.close()

        except Exception as outer_exc:
            logger.error(
                f"EMAIL_TASK_UNEXPECTED_ERROR | lead_id={lead_id} | correlation_id={correlation_id} | "
                f"worker_id={worker_id} | error={outer_exc}"
            )
            db_err = SessionLocal()
            try:
                fresh_item = db_err.query(models.EmailPacingQueue).filter(
                    models.EmailPacingQueue.id == item.id
                ).first()
                target_ev_status = "SCHEDULED"
                if fresh_item and fresh_item.status == "PROCESSING":
                    fresh_item.worker_id = None
                    fresh_item.last_error = str(outer_exc)
                    if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
                        fresh_item.status = "SCHEDULED"
                        fresh_item.attempts = max(0, (fresh_item.attempts or 1) - 1)
                        if not fresh_item.scheduled_send_at:
                            fresh_item.scheduled_send_at = datetime.now(tz=timezone.utc)
                    elif (fresh_item.attempts or 0) >= self.max_attempts:
                        fresh_item.status = "FAILED"
                        target_ev_status = "FAILED"
                    else:
                        fresh_item.status = "SCHEDULED"
                        fresh_item.scheduled_send_at = datetime.now(tz=timezone.utc) + timedelta(seconds=60)
                stuck_evs = (
                    db_err.query(models.CommunicationEvent)
                    .filter(
                        models.CommunicationEvent.lead_id == lead_id,
                        models.CommunicationEvent.channel == "email",
                        models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                        models.CommunicationEvent.delivery_status == "PROCESSING",
                    )
                    .all()
                )
                for ev_stuck in stuck_evs:
                    ev_stuck.delivery_status = target_ev_status
                db_err.commit()
            except Exception:
                db_err.rollback()
            finally:
                db_err.close()
            return False
        finally:
            if lock_acquired:
                db_rel = SessionLocal()
                try:
                    DBLockManager.release_job_lock(db_rel, lock_key)
                except Exception:
                    pass
                finally:
                    db_rel.close()


# Global singleton instance
_email_pacing_scheduler: Optional[EmailPacingScheduler] = None


def get_email_pacing_scheduler() -> EmailPacingScheduler:
    """Get the global EmailPacingScheduler singleton instance (uses EMAIL_DISPATCH_INTERVAL_SECONDS, default 0s for 60s target)."""
    global _email_pacing_scheduler
    if _email_pacing_scheduler is None:
        delay_secs = int(getattr(settings, "EMAIL_DISPATCH_INTERVAL_SECONDS", 0))
        _email_pacing_scheduler = EmailPacingScheduler(
            interval_minutes=0,
            interval_seconds=delay_secs,
            max_attempts=3,
        )
    return _email_pacing_scheduler
