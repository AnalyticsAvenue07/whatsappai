"""
followup_scheduler.py — Smart Lead Follow-Up System Scheduler & Worker.

Production-grade, persistent, restart-safe background scheduler for:
1. Initial no-reply follow-ups (30m, 1h, 6h from confirmed greeting)
2. Memory-based personalized follow-ups (after conversation inactivity)
3. Status-driven follow-ups (integrated with StatusAutomationEngine)

Architecture & Guarantees:
- Anchor Guarantee: Initial follow-ups are scheduled ONLY after Meta API returns HTTP 200 / wamid.
- Timing Offsets: 30m, 1h, 6h are strictly relative to the original greeting timestamp.
- Atomic Claim: PENDING -> PROCESSING with row-level locks to prevent multi-worker races.
- Central Arbiter: Every dispatch passes through FollowupArbiter immediately before sending.
- Business Hours: Enforces [09:00:00, 22:00:00) IST at schedule and dispatch time.
- Cancellation on Reply: Immediate atomic cancellation when candidate sends any message.
- Stale-Followup & Restart Replay Protection (T3/T10):
  * Startup Queue Cutoff: Queued items older than FOLLOWUP_MAX_QUEUE_AGE_HOURS (default 2h) are expired on service boot with FOLLOWUP_DISCARDED_STALE_ON_STARTUP.
  * Inbound Quiet Window: If a candidate has sent an inbound message in the last 30m, nurture follow-ups are suppressed (INBOUND_QUIET_PERIOD_ACTIVE).
  * Lock-Aware Suppression: PENDING sends check lock:user:{phone}; if the lock is held, sends are suppressed to avoid pre-empting live AI replies.
  * Window Deferral: Out-of-window follow-ups are deferred to next_business_hour_slot() rather than triggering 5-minute busy loops.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any, Tuple
from sqlalchemy import or_, and_

from app import crud, models, schemas
from app.config import settings
from app.database import SessionLocal
from app.services.business_hours import is_business_hours, next_business_hour_slot, get_ist_now
from app.services.followup_arbiter import FollowupArbiter
from app.services.memory_followup_generator import MemoryFollowupGenerator
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.services.whatsapp_templates import (
    enqueue_pipeline_whatsapp_template,
    validate_template_contract,
    PIPELINE_TEMPLATES,
)
from app.services.metrics import get_metrics_registry

logger = logging.getLogger(__name__)

# T3 / T10: Operational hygiene and restart replay constants
FOLLOWUP_MAX_QUEUE_AGE_HOURS: float = 2.0
FOLLOWUP_INBOUND_QUIET_PERIOD_MINUTES: int = 30


def classify_stop_reason(stop_reason: Optional[str], lead: Optional[models.Lead] = None) -> Tuple[str, bool]:
    """
    Classifies a follow-up sequence stop reason.
    Returns: (normalized_reason: str, is_terminal: bool)

    Terminal stops (is_terminal = True):
      - explicit opt-out: OPTOUT, STOP, UNSUBSCRIBE, candidate_opted_out
      - human handoff: HANDOFF, HANDOFF_ACTIVE, HANDOFF_REQUESTED
      - consultation: CONSULTATION, consultation_requested, consultation_booked
      - terminal business states: ENROLLED, COMPLETED, WON, LOST, NOT_INTERESTED, TERMINAL_STAGE
      - manual stop: MANUAL_STOP
      - candidate active conversation: CANDIDATE_REPLIED

    Recoverable stops (is_terminal = False):
      - provider failures: PROVIDER_131049, PROVIDER_131026, 131049, 131026,
        greeting_failed_*, provider_failure, greeting_delivery_failed, welcome_greeting_not_sent, outbound_failure
      - stale stopped state where greeting has since been delivered and no terminal condition exists.
    """
    raw = str(stop_reason or "").strip()
    raw_lower = raw.lower()

    # 1. Opt-out check (lead flags or string match)
    if lead and (getattr(lead, "opted_out", False) or getattr(lead, "marketing_opted_out", False)):
        return "OPTOUT", True
    if any(tok in raw_lower for tok in ["optout", "opt_out", "stop", "unsubscribe"]):
        return "OPTOUT", True

    # 2. Human handoff check
    if lead and (getattr(lead, "handoff_active", False) or getattr(lead, "conversation_state", "") in ("HANDOFF_ACTIVE", "HANDOFF_REQUESTED", "PAUSED")):
        return "HANDOFF", True
    if "handoff" in raw_lower:
        return "HANDOFF", True

    # 3. Consultation check
    if lead and (getattr(lead, "consultation_requested", False) or getattr(lead, "conversation_state", "") == "CONSULTATION"):
        return "CONSULTATION", True
    if "consultation" in raw_lower:
        return "CONSULTATION", True

    # 4. Terminal CRM status or conversation state
    terminal_statuses = {"won", "payment received", "enrolled", "completed", "lost", "not interested", "dropper"}
    if lead and (str(getattr(lead, "status", "") or "").lower() in terminal_statuses or getattr(lead, "conversation_state", "") in ("ENROLLED", "COMPLETED")):
        return "TERMINAL_STAGE", True
    if any(tok in raw_lower for tok in ["terminal", "enrolled", "completed", "won", "lost", "not_interested"]):
        return "TERMINAL_STAGE", True

    # 5. Manual stop
    if any(tok in raw_lower for tok in ["manual_stop", "user_stop", "admin_stop"]):
        return "MANUAL_STOP", True

    # 6. Candidate reply check (replied leads enter conversational handling, no more initial no-reply followups)
    if any(tok in raw_lower for tok in ["candidate_replied", "candidate_already_replied"]):
        return "CANDIDATE_REPLIED", True

    # 7. Provider failure checks (recoverable)
    if "131049" in raw:
        return "PROVIDER_131049", False
    if "131026" in raw:
        return "PROVIDER_131026", False
    if any(tok in raw_lower for tok in ["greeting_failed", "provider", "greeting_delivery_failed", "welcome_greeting_not_sent", "outbound_failure", "dead_letter"]):
        code_part = ""
        for part in raw.split("_"):
            if part.isdigit():
                code_part = f"_{part}"
                break
        return f"PROVIDER_FAILURE{code_part}" if not raw.startswith("PROVIDER_") else raw, False

    # 8. Check if lead had a provider failure recorded on model
    if lead and (getattr(lead, "last_provider_failure_at", None) or getattr(lead, "whatsapp_status", "") in ("FAILED", "DEAD_LETTER")):
        return "PROVIDER_FAILURE", False

    # 9. Fallback: if raw reason is unknown or empty, but no terminal conditions exist
    if not raw or raw in ("sequence_already_stopped", "initial_sequence_stopped", "unknown", "None"):
        return "PROVIDER_UNKNOWN", False

    return raw, False


class FollowupScheduler:
    """
    Background scheduler for all candidate follow-up sequences.
    Runs periodically (default 5 min) and wakes immediately on new tasks.
    """

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self._wake_event: asyncio.Event = asyncio.Event()
        self._running: bool = False

    async def start(self) -> None:
        """Start the background scheduler loop."""
        if not getattr(settings, "RUN_FOLLOWUP_SCHEDULER", False):
            logger.info("FOLLOWUP_SCHEDULER_DISABLED | Settings RUN_FOLLOWUP_SCHEDULER is False")
            return

        if self._task is not None and not self._task.done():
            logger.warning("FOLLOWUP_SCHEDULER_ALREADY_RUNNING")
            return

        logger.info(
            f"FOLLOWUP_SCHEDULER_STARTING | "
            f"interval={settings.FOLLOWUP_SCHEDULER_INTERVAL_SECONDS}s | "
            f"business_hours={settings.BUSINESS_HOURS_START}:00-{settings.BUSINESS_HOURS_END}:00 IST"
        )

        self._stop_event.clear()
        self._running = True
        self._task = asyncio.create_task(self._scheduler_loop())
        logger.info("FOLLOWUP_SCHEDULER_STARTED ✅")

    async def stop(self) -> None:
        """Gracefully stop the background scheduler."""
        if self._task is None or self._task.done():
            return

        logger.info("FOLLOWUP_SCHEDULER_STOPPING...")
        self._running = False
        self._stop_event.set()
        self._wake_event.set()
        await self._task
        logger.info("FOLLOWUP_SCHEDULER_STOPPED ✅")

    def wake(self) -> None:
        """Wake the scheduler loop immediately when a new task is scheduled."""
        self._wake_event.set()

    # ── Scheduling Entry Points ───────────────────────────────────────────────

    @classmethod
    def reactivate_initial_followups(
        cls,
        db: models.Session,
        lead_id: int,
        request_id: str,
        event_id: Optional[int] = None,
    ) -> bool:
        """
        Re-evaluates and reactivates initial follow-up sequence when a greeting reaches DELIVERED.
        Distinguishes provider failures from terminal stops.
        """
        lead = crud.get_lead(db, lead_id)
        if not lead:
            logger.warning(f"[{request_id}] FOLLOWUP_REACTIVATION_SKIPPED | lead_id={lead_id} | reason=lead_not_found")
            return False

        from app.services.onboarding_workflow import OnboardingWorkflow
        if OnboardingWorkflow.is_closed_or_handoff(lead):
            logger.info(
                f"[{request_id}] FOLLOWUP_REACTIVATION_BLOCKED | lead_id={lead_id} | "
                f"event_id={event_id} | reason=closed_or_handoff"
            )
            return False

        has_reply, reply_reason = OnboardingWorkflow.has_incoming_conversation_or_reply(db, lead)
        if has_reply:
            logger.info(
                f"[{request_id}] FOLLOWUP_REACTIVATION_BLOCKED | lead_id={lead_id} | "
                f"event_id={event_id} | reason={reply_reason}"
            )
            return False

        if not getattr(lead, "initial_followup_sequence_stopped", False):
            return True

        stop_reason_raw = getattr(lead, "sequence_stop_reason", None)
        normalized_reason, is_terminal = classify_stop_reason(stop_reason_raw, lead)

        if is_terminal:
            logger.info(
                f"[{request_id}] FOLLOWUP_REACTIVATION_BLOCKED | lead_id={lead_id} | "
                f"event_id={event_id} | reason={normalized_reason}"
            )
            return False

        previous_stop_reason = stop_reason_raw or normalized_reason
        lead.initial_followup_sequence_stopped = False
        lead.sequence_stop_reason = None
        db.commit()

        logger.info(
            f"[{request_id}] INITIAL_FOLLOWUP_SEQUENCE_REACTIVATED | lead_id={lead_id} | "
            f"event_id={event_id} | previous_stop_reason={previous_stop_reason} | "
            f"new_sequence_state=active | reason=successful_greeting_resend"
        )
        return True

    @classmethod
    def schedule_initial_followups(
        cls,
        db: models.Session,
        lead_id: int,
        greeting_sent_at: datetime,
        request_id: str,
        *,
        commit: bool = True,
    ) -> int:
        """
        P0-1, P0-2, P0-3: Schedules/reconciles the initial 4-step no-reply follow-up sequence.
        Call after webhook or audited recipient confirmation of delivery.

        Anchor: greeting_sent_at
        Offsets:
          - Step 1 (5m):  greeting_sent_at + FOLLOWUP_5M_DELAY_MINUTES
          - Step 2 (30m): greeting_sent_at + FOLLOWUP_30M_DELAY_MINUTES
          - Step 3 (1h):  greeting_sent_at + FOLLOWUP_1H_DELAY_MINUTES
          - Step 4 (6h):  greeting_sent_at + FOLLOWUP_6H_DELAY_MINUTES

        Returns count of rows scheduled.
        """
        if greeting_sent_at.tzinfo is None:
            greeting_sent_at = greeting_sent_at.replace(tzinfo=timezone.utc)

        db.flush()
        lead = (
            db.query(models.Lead)
            .filter(models.Lead.id == lead_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not lead:
            logger.warning(f"[{request_id}] FOLLOWUP_SCHEDULE_FAILED | reason=lead_not_found | lead_id={lead_id}")
            return 0

        # Safety Switch: block follow-up scheduling when outbound automation is disabled
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.info(f"[{request_id}] FOLLOWUP_SCHEDULE_SKIPPED | reason=outbound_automation_disabled | lead_id={lead_id}")
            return 0

        # Pre-check: do not schedule if lead already opted out, historical
        if getattr(lead, "marketing_opted_out", False) or getattr(lead, "opted_out", False):
            logger.info(f"[{request_id}] FOLLOWUP_SCHEDULE_SKIPPED | reason=opted_out | lead_id={lead_id}")
            return 0

        if getattr(lead, "historical_import", False):
            logger.info(f"[{request_id}] FOLLOWUP_SCHEDULE_SKIPPED | reason=historical_lead | lead_id={lead_id}")
            return 0

        from app.services.onboarding_workflow import OnboardingWorkflow
        if OnboardingWorkflow.is_closed_or_handoff(lead):
            logger.info(f"[{request_id}] FOLLOWUP_SCHEDULE_SKIPPED | reason=closed_or_handoff | lead_id={lead_id}")
            return 0

        has_reply, reply_reason = OnboardingWorkflow.has_incoming_conversation_or_reply(db, lead)
        if has_reply:
            logger.info(f"[{request_id}] FOLLOWUP_SCHEDULE_SKIPPED | reason={reply_reason} | lead_id={lead_id}")
            return 0

        from app.services.consent_service import resolve_whatsapp_authorization
        consent_res = resolve_whatsapp_authorization(
            db, lead, message_purpose="MARKETING", request_id=request_id
        )
        if not consent_res.allowed:
            logger.info(f"[{request_id}] FOLLOWUP_SCHEDULE_SKIPPED | reason={consent_res.reason} | lead_id={lead_id}")
            return 0

        # Re-evaluate stopped state using classify_stop_reason
        if getattr(lead, "initial_followup_sequence_stopped", False):
            stop_reason_raw = getattr(lead, "sequence_stop_reason", None)
            normalized_reason, is_terminal = classify_stop_reason(stop_reason_raw, lead)
            if not is_terminal and (getattr(lead, "greeting_delivered_at", None) or getattr(lead, "welcome_whatsapp_sent", False)):
                lead.initial_followup_sequence_stopped = False
                lead.sequence_stop_reason = None
                logger.info(
                    f"[{request_id}] INITIAL_FOLLOWUP_SEQUENCE_REACTIVATED | lead_id={lead_id} | "
                    f"previous_stop_reason={stop_reason_raw or normalized_reason} | new_sequence_state=active | "
                    f"reason=successful_greeting_resend"
                )
            else:
                logger.info(
                    f"[{request_id}] FOLLOWUP_REACTIVATION_BLOCKED | lead_id={lead_id} | "
                    f"reason={normalized_reason}"
                )
                logger.info(f"[{request_id}] FOLLOWUP_SCHEDULE_SKIPPED | reason=sequence_already_stopped | lead_id={lead_id}")
                return 0

        # Audit previous INITIAL_* records for reconciliation
        existing_schedules = (
            db.query(models.LeadFollowupSchedule)
            .filter(
                models.LeadFollowupSchedule.lead_id == lead_id,
                models.LeadFollowupSchedule.followup_type.in_(["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]),
            )
            .all()
        )
        old_schedule_count = len(existing_schedules)
        active_initial = [
            s for s in existing_schedules
            if s.status in ("PENDING", "PROCESSING", "DEFERRED", "DEFERRED_WINDOW_CLOSED")
        ]
        if len(active_initial) >= 4:
            logger.info(f"[{request_id}] FOLLOWUP_SCHEDULE_SKIPPED | reason=already_active | lead_id={lead_id}")
            return 0

        scheduled_count = 0
        reactivated_count = 0
        superseded_count = 0
        created_count = 0
        sequences = []
        cycle_id = getattr(lead, "conversation_cycle_id", "cycle_0") or "cycle_0"

        # Step 1: 5m Follow-up Step
        if getattr(settings, "FOLLOWUP_5M_ENABLED", True):
            target_5m = greeting_sent_at + timedelta(minutes=getattr(settings, "FOLLOWUP_5M_DELAY_MINUTES", 5))
            slot_5m = next_business_hour_slot(target_5m)
            idemp_5m = f"lead:{lead_id}:{cycle_id}:initial_followup:5m"
            sequences.append(("INITIAL_5M", target_5m, slot_5m, idemp_5m, None))

        # Step 2: 30m Follow-up Step
        if getattr(settings, "FOLLOWUP_30M_ENABLED", True):
            target_30m = greeting_sent_at + timedelta(minutes=getattr(settings, "FOLLOWUP_30M_DELAY_MINUTES", 30))
            slot_30m = next_business_hour_slot(target_30m)
            idemp_30m = f"lead:{lead_id}:{cycle_id}:initial_followup:30m"
            sequences.append(("INITIAL_30M", target_30m, slot_30m, idemp_30m, None))

        # Step 3: 1h Follow-up Step
        if getattr(settings, "FOLLOWUP_1H_ENABLED", True):
            target_1h = greeting_sent_at + timedelta(minutes=getattr(settings, "FOLLOWUP_1H_DELAY_MINUTES", 60))
            slot_1h = next_business_hour_slot(target_1h)
            idemp_1h = f"lead:{lead_id}:{cycle_id}:initial_followup:1h"
            sequences.append(("INITIAL_1H", target_1h, slot_1h, idemp_1h, None))

        # Step 4: 6h Follow-up Step
        if getattr(settings, "FOLLOWUP_6H_ENABLED", True):
            target_6h = greeting_sent_at + timedelta(minutes=getattr(settings, "FOLLOWUP_6H_DELAY_MINUTES", 360))
            slot_6h = next_business_hour_slot(target_6h)
            idemp_6h = f"lead:{lead_id}:{cycle_id}:initial_followup:6h"
            sequences.append(("INITIAL_6H", target_6h, slot_6h, idemp_6h, None))

        cycle_num = 1
        if str(cycle_id).startswith("cycle_") and str(cycle_id)[6:].isdigit():
            cycle_num = int(str(cycle_id)[6:]) + 1

        for f_type, target_dt, slot_dt, idemp_key, tmpl_key in sequences:
            if slot_dt != target_dt:
                logger.info(
                    f"[{request_id}] FOLLOWUP_TIME_NORMALIZED | type={f_type} | "
                    f"intended_at={target_dt.isoformat()} | normalized_at={slot_dt.isoformat()} | "
                    f"reason=OUTSIDE_BUSINESS_HOURS"
                )

            # Check if this stage already has an active schedule
            active_sch = next(
                (s for s in existing_schedules if s.followup_type == f_type and s.status in ("PENDING", "PROCESSING", "DEFERRED", "DEFERRED_WINDOW_CLOSED")),
                None
            )
            if active_sch:
                continue

            # Check if this stage was already sent in this cycle
            sent_sch = next(
                (s for s in existing_schedules if s.followup_type == f_type and s.status in ("SENT", "DELIVERED", "COMPLETED", "SKIPPED") and s.cycle == cycle_num),
                None
            )
            if sent_sch:
                continue

            # Check if there is an existing schedule that can be reactivated
            existing_sch = next(
                (s for s in existing_schedules if s.followup_type == f_type),
                None
            )
            if existing_sch and existing_sch.status in ("CANCELLED", "FAILED", "DEAD_LETTER", "SUPERSEDED") and existing_sch.idempotency_key == idemp_key:
                existing_sch.status = "PENDING"
                existing_sch.scheduled_at = slot_dt
                existing_sch.intended_at = target_dt
                existing_sch.cycle = cycle_num
                existing_sch.cancel_reason = None
                existing_sch.last_error = None
                existing_sch.attempt_count = 0
                existing_sch.locked_until = None
                existing_sch.worker_id = None
                db.flush()
                reactivated_count += 1
                scheduled_count += 1
                logger.info(
                    f"[{request_id}] FOLLOWUP_SCHEDULE_CREATED | lead_id={lead_id} | "
                    f"schedule_id={existing_sch.id} | type={f_type} | "
                    f"scheduled_at={slot_dt.isoformat()} | idemp_key={existing_sch.idempotency_key}"
                )
                get_metrics_registry().increment("followups_scheduled_count")
            else:
                # If an obsolete schedule existed, mark it superseded and ensure replacement is created
                if existing_sch:
                    superseded_count += 1
                    if existing_sch.status in ("CANCELLED", "FAILED", "DEAD_LETTER"):
                        existing_sch.status = "SUPERSEDED"
                        existing_sch.cancel_reason = f"superseded_by_replacement_{cycle_id}"
                row = crud.create_followup_schedule(
                    db=db,
                    lead_id=lead_id,
                    followup_type=f_type,
                    scheduled_at=slot_dt,
                    idempotency_key=idemp_key,
                    template_key=tmpl_key,
                    intended_at=target_dt,
                    cycle=cycle_num,
                    commit=False,
                )
                if row:
                    created_count += 1
                    scheduled_count += 1
                    logger.info(
                        f"[{request_id}] FOLLOWUP_SCHEDULE_CREATED | lead_id={lead_id} | "
                        f"schedule_id={row.id} | type={f_type} | "
                        f"scheduled_at={slot_dt.isoformat()} | idemp_key={idemp_key}"
                    )
                    logger.info(
                        f"[{request_id}] FOLLOWUP_SCHEDULED | lead_id={lead_id} | cycle={cycle_id} | type={f_type} | "
                        f"scheduled_at={slot_dt.isoformat()} | idemp_key={idemp_key}"
                    )
                    get_metrics_registry().increment("followups_scheduled_count")

        logger.info(
            f"[{request_id}] FOLLOWUP_SCHEDULE_RECONCILED | lead_id={lead_id} | "
            f"old_schedule_count={old_schedule_count} | reactivated_count={reactivated_count} | "
            f"superseded_count={superseded_count} | created_count={created_count}"
        )

        if commit:
            db.commit()
        return scheduled_count

    @classmethod
    def cancel_initial_followups(
        cls,
        db: models.Session,
        lead_id: int,
        reason: str = "candidate_replied",
    ) -> int:
        """
        P0-5: Cancels all pending initial follow-ups when candidate replies, opts out, or initiates handoff.
        Stamps initial_followup_sequence_stopped = True on Lead.
        """
        cancelled_count = crud.cancel_lead_followups(
            db=db,
            lead_id=lead_id,
            followup_types=["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"],
            reason=reason,
        )
        crud.set_initial_followup_stopped(db, lead_id, reason=reason)
        if cancelled_count > 0:
            logger.info(
                f"FOLLOWUP_SEQUENCE_CANCELLED | lead_id={lead_id} | "
                f"cancelled_rows={cancelled_count} | reason={reason}"
            )
            get_metrics_registry().increment("followups_cancelled_count")
        return cancelled_count

    @classmethod
    def schedule_memory_followup(
        cls,
        db: models.Session,
        lead_id: int,
        request_id: str,
    ) -> Optional[models.LeadFollowupSchedule]:
        """
        Schedules a memory-grounded follow-up after conversation inactivity (e.g. 4 hours).
        """
        if not getattr(settings, "CONVERSATION_FOLLOWUP_ENABLED", True):
            return None

        lead = crud.get_lead(db, lead_id)
        if not lead:
            return None

        # Check max memory follow-ups per lead
        current_count = getattr(lead, "memory_followup_count", 0) or 0
        max_allowed = getattr(settings, "CONVERSATION_FOLLOWUP_MAX_PER_LEAD", 2)
        if current_count >= max_allowed:
            logger.info(f"[{request_id}] MEMORY_FOLLOWUP_MAX_REACHED | lead_id={lead_id} | count={current_count}")
            return None

        # Arbiter preliminary check
        arb_res = FollowupArbiter.evaluate(db, lead_id, "MEMORY")
        if not arb_res.allowed and arb_res.status != "DEFER":
            logger.info(f"[{request_id}] MEMORY_FOLLOWUP_INELIGIBLE | lead_id={lead_id} | reason={arb_res.reason}")
            return None

        now = datetime.now(timezone.utc)
        inactivity_hours = getattr(settings, "CONVERSATION_FOLLOWUP_INACTIVITY_HOURS", 4)
        target_time = now + timedelta(hours=inactivity_hours)
        slot_time = next_business_hour_slot(target_time)
        idemp_key = f"lead:{lead_id}:memory_followup:{current_count + 1}"

        row = crud.create_followup_schedule(
            db=db,
            lead_id=lead_id,
            followup_type="MEMORY",
            scheduled_at=slot_time,
            idempotency_key=idemp_key,
            template_key="memory_followup",
        )
        if row:
            logger.info(
                f"[{request_id}] MEMORY_FOLLOWUP_SCHEDULED | lead_id={lead_id} | "
                f"scheduled_at={slot_time.isoformat()} | idemp_key={idemp_key}"
            )
            get_metrics_registry().increment("followups_scheduled_count")
        return row

    @classmethod
    def cancel_memory_followup(
        cls,
        db: models.Session,
        lead_id: int,
        reason: str = "candidate_active",
    ) -> int:
        """Cancels any pending memory follow-ups for a lead."""
        return crud.cancel_lead_followups(
            db=db,
            lead_id=lead_id,
            followup_types=["MEMORY"],
            reason=reason,
        )

    @classmethod
    def schedule_post_conversation_followups(
        cls,
        db: models.Session,
        lead_id: int,
        conversation_stopped_at: datetime,
        request_id: str,
    ) -> int:
        """
        Schedules the 2-step post-conversation consultant re-engagement sequence:
          - Step 1 (15m): conversation_stopped_at + POST_CONVERSATION_15M_DELAY_MINUTES
          - Step 2 (1h):  conversation_stopped_at + POST_CONVERSATION_1H_DELAY_MINUTES

        ONLY FOR LEADS WITH GENUINE PRIOR INTERACTION WHOSE CONVERSATION STOPPED.
        """
        if not getattr(settings, "POST_CONVERSATION_FOLLOWUP_ENABLED", True):
            return 0

        if conversation_stopped_at.tzinfo is None:
            conversation_stopped_at = conversation_stopped_at.replace(tzinfo=timezone.utc)

        lead = crud.get_lead(db, lead_id)
        if not lead:
            logger.warning(f"[{request_id}] POST_CONV_SCHEDULE_FAILED | reason=lead_not_found | lead_id={lead_id}")
            return 0

        # Pre-check: do not schedule if opted out, historical, active handoff, or consultation requested
        if getattr(lead, "marketing_opted_out", False) or getattr(lead, "opted_out", False):
            logger.info(f"[{request_id}] POST_CONV_SCHEDULE_SKIPPED | reason=opted_out | lead_id={lead_id}")
            return 0

        if getattr(lead, "historical_import", False):
            logger.info(f"[{request_id}] POST_CONV_SCHEDULE_SKIPPED | reason=historical_lead | lead_id={lead_id}")
            return 0

        from app.services.consent_service import evaluate_lead_consent
        consent_res = evaluate_lead_consent(db, lead, "whatsapp", lead_id=lead_id)
        if not consent_res.allowed:
            logger.info(f"[{request_id}] POST_CONV_SCHEDULE_SKIPPED | reason={consent_res.reason} | lead_id={lead_id}")
            return 0

        if (
            getattr(lead, "handoff_active", False)
            or getattr(lead, "consultation_requested", False)
            or lead.conversation_state in ("HANDOFF_ACTIVE", "HANDOFF_REQUESTED", "CONSULTATION")
        ):
            logger.info(f"[{request_id}] POST_CONV_SCHEDULE_SKIPPED | reason=handoff_or_consultation_active | lead_id={lead_id}")
            return 0

        # Require genuine prior candidate interaction
        has_prior_interaction = (
            lead.last_customer_message_at is not None
            or db.query(models.Conversation).filter(
                models.Conversation.lead_id == lead.id,
                models.Conversation.direction == "incoming"
            ).first() is not None
        )
        if not has_prior_interaction:
            logger.info(f"[{request_id}] POST_CONV_SCHEDULE_SKIPPED | reason=no_prior_candidate_interaction | lead_id={lead_id}")
            return 0

        conv_version = getattr(lead, "conversation_version", 1) or 1
        scheduled_count = 0
        sequences = []

        # 15M Follow-up
        delay_15m = getattr(settings, "POST_CONVERSATION_15M_DELAY_MINUTES", 15)
        target_15m = conversation_stopped_at + timedelta(minutes=delay_15m)
        slot_15m = next_business_hour_slot(target_15m)
        idemp_15m = f"lead:{lead_id}:conversation:{conv_version}:consultant_followup:15m:{conv_version}"
        sequences.append(("POST_CONVERSATION_15M", slot_15m, idemp_15m, "post_conversation_15m"))

        # 1H Follow-up
        delay_1h = getattr(settings, "POST_CONVERSATION_1H_DELAY_MINUTES", 60)
        target_1h = conversation_stopped_at + timedelta(minutes=delay_1h)
        slot_1h = next_business_hour_slot(target_1h)
        idemp_1h = f"lead:{lead_id}:conversation:{conv_version}:consultant_followup:1h:{conv_version}"
        sequences.append(("POST_CONVERSATION_1H", slot_1h, idemp_1h, "post_conversation_1h"))

        for f_type, slot_dt, idemp_key, tmpl_key in sequences:
            row = crud.create_followup_schedule(
                db=db,
                lead_id=lead_id,
                followup_type=f_type,
                scheduled_at=slot_dt,
                idempotency_key=idemp_key,
                template_key=tmpl_key,
            )
            if row:
                scheduled_count += 1
                logger.info(
                    f"[{request_id}] POST_CONVERSATION_FOLLOWUP_SCHEDULED | lead_id={lead_id} | "
                    f"conv_version={conv_version} | type={f_type} | scheduled_at={slot_dt.isoformat()} | idemp_key={idemp_key}"
                )
                get_metrics_registry().increment("followups_scheduled_count")

        return scheduled_count

    @classmethod
    def cancel_post_conversation_followups(
        cls,
        db: models.Session,
        lead_id: int,
        reason: str = "candidate_replied",
    ) -> int:
        """
        Cancels all pending post-conversation follow-ups when candidate replies, opts out, or initiates handoff.
        """
        cancelled_count = crud.cancel_lead_followups(
            db=db,
            lead_id=lead_id,
            followup_types=["POST_CONVERSATION_15M", "POST_CONVERSATION_1H"],
            reason=reason,
        )
        if cancelled_count > 0:
            logger.info(
                f"POST_CONVERSATION_FOLLOWUP_CANCELLED | lead_id={lead_id} | "
                f"cancelled_rows={cancelled_count} | reason={reason}"
            )
            get_metrics_registry().increment("followups_cancelled_count")
        return cancelled_count

    @classmethod
    def check_followup_delivery_health(
        cls,
        db: models.Session,
        threshold_minutes: int = 15,
        lookback_hours: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Monitors leads with delivered WhatsApp greetings where initial followups may have failed to fire.
        Logs high-severity alerts and auto-heals by scheduling initial follow-ups.
        """
        now_utc = datetime.now(timezone.utc)
        cutoff_min = now_utc - timedelta(minutes=threshold_minutes)

        effective_lookback = lookback_hours if lookback_hours is not None else getattr(settings, "FOLLOWUP_HEALTH_LOOKBACK_HOURS", None)

        query = (
            db.query(models.Lead)
            .filter(
                models.Lead.greeting_delivered_at.isnot(None),
                models.Lead.greeting_delivered_at <= cutoff_min,
                models.Lead.opted_out == False,
                models.Lead.marketing_opted_out == False,
                models.Lead.historical_import == False,
                models.Lead.provider_retry_blocked == False,
            )
        )
        if effective_lookback:
            cutoff_max = now_utc - timedelta(hours=effective_lookback)
            query = query.filter(models.Lead.greeting_delivered_at >= cutoff_max)

        candidates = query.all()

        alerts = []
        for lead in candidates:
            # Skip if lead sequence stopped or opted out
            if (
                getattr(lead, "initial_followup_sequence_stopped", False)
                or getattr(lead, "initial_followup_stopped", False)
                or getattr(lead, "opted_out", False)
                or getattr(lead, "marketing_opted_out", False)
            ):
                continue

            # Skip if candidate replied
            if lead.last_customer_message_at and lead.last_customer_message_at > lead.greeting_delivered_at:
                continue

            lead_stage = str(lead.status or getattr(lead, "stage", None) or "").lower()
            if lead_stage in ("won", "lost", "enrolled", "not interested") or getattr(lead, "handoff_active", False):
                continue

            schedules = (
                db.query(models.LeadFollowupSchedule)
                .filter(
                    models.LeadFollowupSchedule.lead_id == lead.id,
                    models.LeadFollowupSchedule.followup_type.in_(["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]),
                )
                .all()
            )

            # Check existing schedules in ALL states:
            # SENT, DELIVERED, READ -> sequence is progressing or completed
            # PENDING, PROCESSING -> active
            # DEFERRED, DEFERRED_WINDOW_CLOSED -> validly delayed, NOT an SLA breach
            # CANCELLED, SKIPPED -> intentionally stopped, NEVER auto-heal
            # DEAD_LETTER -> failed after retries, handled by DLQ
            has_existing = any(
                s.status in (
                    "SENT", "DELIVERED", "READ",
                    "PENDING", "PROCESSING",
                    "DEFERRED", "DEFERRED_WINDOW_CLOSED",
                    "CANCELLED", "SKIPPED",
                    "DEAD_LETTER", "FAILED"
                )
                for s in schedules
            )

            if not has_existing:
                deliv_dt = lead.greeting_delivered_at if lead.greeting_delivered_at.tzinfo else lead.greeting_delivered_at.replace(tzinfo=timezone.utc)
                elapsed_mins = int((now_utc - deliv_dt).total_seconds() / 60)
                alert_info = {
                    "lead_id": lead.id,
                    "lead_name": lead.name,
                    "greeting_delivered_at": deliv_dt.isoformat(),
                    "elapsed_minutes": elapsed_mins,
                    "reason": "no_initial_followups_scheduled_or_pending",
                }
                logger.error(
                    f"FOLLOWUP_SLA_BREACH_ALERT | lead_id={lead.id} | "
                    f"greeting_delivered_at={alert_info['greeting_delivered_at']} | "
                    f"elapsed_minutes={elapsed_mins} | action=auto_heal_reschedule"
                )
                get_metrics_registry().increment("followups_sla_breach_count")

                # Auto-heal: schedule initial followups
                cls.schedule_initial_followups(db, lead.id, lead.greeting_delivered_at, f"sla_heal_{lead.id}")
                alerts.append(alert_info)

        return alerts

    # ── Background Worker Loop ────────────────────────────────────────────────

    async def _scheduler_loop(self) -> None:
        """Main background scheduling loop."""
        interval = getattr(settings, "FOLLOWUP_SCHEDULER_INTERVAL_SECONDS", 300)

        # Run startup recovery for any in-flight items that got stuck during process restart
        db_rec = SessionLocal()
        try:
            rec_count = crud.recover_stale_processing_followups(db_rec)
            if rec_count > 0:
                logger.info(f"FOLLOWUP_RECOVERY_ON_STARTUP | recovered_stale_items={rec_count}")
            # Count and log eligible deferred follow-ups on startup
            now_rec = datetime.now(timezone.utc)
            deferred_count = (
                db_rec.query(models.LeadFollowupSchedule)
                .filter(
                    models.LeadFollowupSchedule.status == "DEFERRED_WINDOW_CLOSED",
                    or_(
                        models.LeadFollowupSchedule.next_eligible_check_at <= now_rec,
                        models.LeadFollowupSchedule.next_eligible_check_at.is_(None),
                    ),
                )
                .count()
            )
            logger.info(f"FOLLOWUP_STARTUP_DEFERRED_RELOAD | eligible_deferred_count={deferred_count}")
        except Exception as e:
            logger.error(f"Error during followup startup recovery: {e}")
        finally:
            db_rec.close()

        while self._running and not self._stop_event.is_set():
            try:
                await self._run_cycle()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"FOLLOWUP_SCHEDULER_CYCLE_ERROR | error={exc}", exc_info=True)

            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

        logger.info("FOLLOWUP_SCHEDULER_LOOP_EXITED")

    async def _run_cycle(self) -> None:
        """Single polling cycle: fetches and processes due follow-up tasks."""
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.debug("FOLLOWUP_CYCLE_SKIPPED | outbound_automation_disabled")
            return

        now_utc = datetime.now(timezone.utc)
        db = SessionLocal()
        try:
            # Health & SLA check for stalled initial followups
            try:
                self.check_followup_delivery_health(db, threshold_minutes=15)
            except Exception as health_err:
                logger.warning(f"FOLLOWUP_HEALTH_CHECK_ERROR | error={health_err}")

            due_items = crud.get_pending_due_followups(db, now_utc, limit=20)
            if not due_items:
                return

            logger.info(f"FOLLOWUP_CYCLE_START | due_items_count={len(due_items)} | timestamp={now_utc.isoformat()}")

            # Track which leads had an INITIAL_* follow-up processed in this cycle to preserve staged cadence
            processed_initial_leads = set()

            for item in due_items:
                if item.followup_type.startswith("INITIAL_"):
                    if item.lead_id in processed_initial_leads:
                        continue
                    processed_initial_leads.add(item.lead_id)

                # P0-4: Atomic claim
                worker_id = f"worker_followup_{int(time.time())}"
                claimed = crud.claim_followup_for_processing(db, item.id, worker_id=worker_id, lock_ttl_seconds=60)
                if not claimed:
                    # Claimed by another concurrent process
                    continue

                await self._process_single_followup(item.id, worker_id)

        finally:
            db.close()

    async def _process_single_followup(self, schedule_id: int, worker_id: str) -> None:
        """
        Evaluates, validates, and dispatches a claimed follow-up item.
        """
        db = SessionLocal()
        try:
            item = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.id == schedule_id).first()
            if not item:
                return

            lead = crud.get_lead(db, item.lead_id)
            if not lead:
                crud.mark_followup_skipped(db, item.id, reason="lead_not_found")
                return

            request_id = item.idempotency_key or f"fu_{item.id}_{int(time.time())}"
            cycle_val = getattr(item, "cycle", 1) or 1

            # ── 1. Central Arbiter Evaluation ─────────────────────────────────
            decision = FollowupArbiter.evaluate(
                db=db,
                lead_id=item.lead_id,
                followup_type=item.followup_type,
                schedule_id=item.id,
            )

            if decision.status == "DEFER":
                new_slot = decision.next_eligible_at or next_business_hour_slot(datetime.now(timezone.utc))
                if decision.reason == "whatsapp_session_window_closed":
                    crud.mark_followup_deferred_window_closed(db, item.id, reason=decision.reason, next_check_at=new_slot)
                    logger.info(
                        f"[{request_id}] FOLLOWUP_DEFERRED_WINDOW_CLOSED | lead_id={item.lead_id} | "
                        f"followup_type={item.followup_type} | cycle={cycle_val} | "
                        f"schedule_id={item.id} | correlation_id={request_id} | next_attempt_at={new_slot.isoformat()}"
                    )
                    logger.info(
                        f"[{request_id}] FOLLOWUP_RECHECK_SCHEDULED | lead_id={item.lead_id} | "
                        f"followup_type={item.followup_type} | cycle={cycle_val} | "
                        f"schedule_id={item.id} | correlation_id={request_id} | next_attempt_at={new_slot.isoformat()}"
                    )
                else:
                    crud.mark_followup_deferred(db, item.id, new_slot, reason=decision.reason)
                    logger.info(
                        f"[{request_id}] FOLLOWUP_DEFERRED | lead_id={item.lead_id} | "
                        f"type={item.followup_type} | new_slot={new_slot.isoformat()} | reason={decision.reason}"
                    )
                get_metrics_registry().increment("followups_deferred_count")
                return

            if decision.status in ("SUPPRESS", "CANCEL"):
                crud.mark_followup_skipped(db, item.id, reason=decision.reason)
                if decision.reason.startswith("candidate_already_replied") or decision.reason == "candidate_opted_out":
                    crud.set_initial_followup_stopped(db, item.lead_id, reason=decision.reason)
                logger.info(
                    f"[{request_id}] FOLLOWUP_SUPPRESSED | lead_id={item.lead_id} | "
                    f"type={item.followup_type} | reason={decision.reason}"
                )
                get_metrics_registry().increment("followups_suppressed_count")
                return

            # ── 2. Dispatch Path ──────────────────────────────────────────────
            if item.followup_type.startswith("INITIAL_"):
                await self._dispatch_initial_followup(db, item, lead, request_id)
            elif item.followup_type.startswith("POST_CONVERSATION_"):
                await self._dispatch_post_conversation_followup(db, item, lead, request_id)
            elif item.followup_type == "MEMORY":
                await self._dispatch_memory_followup(db, item, lead, request_id)
            elif item.followup_type.startswith("STATUS_EMAIL"):
                await self._dispatch_status_email_followup(db, item, lead, request_id)
            else:
                # Custom / Status-based follow-up
                await self._dispatch_status_followup(db, item, lead, request_id)

        except Exception as exc:
            logger.error(f"FOLLOWUP_PROCESS_ERROR | schedule_id={schedule_id} | error={exc}", exc_info=True)
            try:
                crud.mark_followup_failed(db, schedule_id, error=str(exc))
            except Exception:
                pass
        finally:
            db.close()

    async def _dispatch_initial_followup(
        self,
        db: models.Session,
        item: models.LeadFollowupSchedule,
        lead: models.Lead,
        request_id: str,
    ) -> None:
        """
        Dispatches an initial no-reply follow-up using dynamic plain-text messaging
        when Meta 24h conversation window is open.
        CRITICAL: INITIAL FOLLOW-UPS MUST NOT USE META TEMPLATES.
        If customer service window is closed, defers without template fallback or failure.
        """
        from app.services.whatsapp_client import get_whatsapp_client
        from app.services.outbound_queue import get_outbound_queue, QueuePriority

        wa_client = get_whatsapp_client()
        is_window_open = wa_client.is_session_window_open(lead)

        logger.info(
            f"[{request_id}] FOLLOWUP_WINDOW_CHECK | lead_id={lead.id} | "
            f"type={item.followup_type} | is_window_open={is_window_open}"
        )

        cycle_val = getattr(item, "cycle", 1) or 1

        if not is_window_open:
            origin_dt = item.intended_at or item.scheduled_at or getattr(item, "created_at", None)
            now_curr = datetime.now(timezone.utc)
            if origin_dt and origin_dt.tzinfo is None:
                origin_dt = origin_dt.replace(tzinfo=timezone.utc)
            age_hours = ((now_curr - origin_dt).total_seconds() / 3600.0) if origin_dt else 0.0
            max_defer_h = getattr(settings, "FOLLOWUP_MAX_DEFER_HOURS", 72)

            if age_hours > max_defer_h:
                crud.mark_followup_skipped(db, item.id, reason=f"window_closed_expired_{age_hours:.1f}h")
                logger.warning(
                    f"[{request_id}] FOLLOWUP_EXPIRED_WINDOW_CLOSED | lead_id={lead.id} | "
                    f"followup_type={item.followup_type} | age_hours={age_hours:.1f} | action=expire"
                )
                return

            defer_hours = getattr(settings, "FOLLOWUP_WINDOW_CLOSED_DEFER_HOURS", 6)
            recheck_slot = next_business_hour_slot(now_curr + timedelta(hours=defer_hours))
            crud.mark_followup_deferred_window_closed(db, item.id, reason="whatsapp_session_window_closed", next_check_at=recheck_slot)
            logger.info(
                f"[{request_id}] FOLLOWUP_DEFERRED_WINDOW_CLOSED | lead_id={lead.id} | "
                f"followup_type={item.followup_type} | cycle={cycle_val} | "
                f"schedule_id={item.id} | correlation_id={request_id} | next_attempt_at={recheck_slot.isoformat()}"
            )
            return

        logger.info(
            f"[{request_id}] FOLLOWUP_ELIGIBLE | lead_id={lead.id} | "
            f"followup_type={item.followup_type} | cycle={cycle_val} | "
            f"schedule_id={item.id} | correlation_id={request_id}"
        )

        logger.info(
            f"[{request_id}] FOLLOWUP_MESSAGE_GENERATED | lead_id={lead.id} | "
            f"followup_type={item.followup_type} | cycle={cycle_val} | "
            f"schedule_id={item.id} | correlation_id={request_id} | transport=text"
        )

        content_dict = await InitialFollowupMessageGenerator.generate_message(
            lead=lead,
            followup_type=item.followup_type,
            request_id=request_id,
            is_window_open=True,
        )

        # HARD INVARIANT LAYER 1: Scheduler Layer
        if (
            item.template_key is not None
            or content_dict.get("transport_mode") != "text"
            or content_dict.get("template_name") is not None
        ):
            err_msg = (
                f"Scheduler invariant violated for {item.followup_type}: "
                f"template_key={item.template_key}, transport={content_dict.get('transport_mode')}, "
                f"template_name={content_dict.get('template_name')}"
            )
            logger.error(
                f"[{request_id}] FOLLOWUP_INVARIANT_VIOLATION | layer=scheduler | "
                f"followup_type={item.followup_type} | lead_id={lead.id} | error={err_msg}"
            )
            raise ValueError(err_msg)

        message_body = content_dict.get("message") or ""
        msg_type = f"{item.followup_type}_TEXT"

        # Pre-create and persist CommunicationEvent in this session to guarantee a non-null event_id
        comm_event = crud.create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=lead.id,
                channel="whatsapp",
                message_type=msg_type,
                recipient=lead.phone,
                subject=None,
                message=message_body,
                delivery_status="QUEUED",
                template_name=None,
                template_params=None,
                message_version="1.0",
                priority=QueuePriority.CAMPAIGN,
                queue_lane="CUSTOMER_WHATSAPP_META",
            ),
        )
        db.commit()
        db.refresh(comm_event)

        logger.info(
            f"[{request_id}] FOLLOWUP_COMMUNICATION_EVENT_PERSISTED | lead_id={lead.id} | "
            f"followup_type={item.followup_type} | cycle={cycle_val} | "
            f"schedule_id={item.id} | event_id={comm_event.id} | correlation_id={request_id} | channel=whatsapp"
        )

        logger.info(
            f"[{request_id}] FOLLOWUP_TEXT_ENQUEUED | lead_id={lead.id} | "
            f"followup_type={item.followup_type} | cycle={cycle_val} | schedule_id={item.id} | "
            f"event_id={comm_event.id} | correlation_id={request_id} | "
            f"scheduled_at={item.scheduled_at.isoformat() if item.scheduled_at else None} | "
            f"body_length={len(message_body)}"
        )

        payload = {
            "phone": lead.phone,
            "message": message_body,
            "lead_id": lead.id,
            "schedule_id": item.id,
            "cycle": cycle_val,
            "event_id": comm_event.id,
            "followup_type": item.followup_type,
            "message_type": "text",
            "transport": "text",
            "template_name": None,
            "template_params": None,
            "queue_lane": "CUSTOMER_WHATSAPP_META",
            "trigger_source": f"initial_followup_{item.followup_type.lower()}_text",
            "correlation_id": request_id,
        }

        outbound_q = get_outbound_queue()
        pushed = outbound_q.push("whatsapp", payload, request_id, priority=QueuePriority.CAMPAIGN)

        if pushed:
            logger.info(
                f"[{request_id}] CUSTOMER_META_QUEUE_ENQUEUED | lead_id={lead.id} | "
                f"schedule_id={item.id} | event_id={comm_event.id} | transport=text"
            )
            # Set to PROCESSING; outbound_queue will mark SENT strictly upon Meta transport confirmation
            item.status = "PROCESSING"
            item.last_attempt_at = datetime.now(timezone.utc)
            db.commit()
            logger.info(
                f"[{request_id}] FOLLOWUP_STATUS_UPDATED | schedule_id={item.id} | "
                f"lead_id={lead.id} | status=PROCESSING"
            )
            logger.info(
                f"[{request_id}] FOLLOWUP_QUEUED | lead_id={lead.id} | "
                f"type={item.followup_type} | transport=text | status=PROCESSING"
            )
            get_metrics_registry().increment("followups_queued_count")

            # Recalculate subsequent stages to preserve staged cadence
            remaining_offsets = {}
            if item.followup_type == "INITIAL_5M":
                remaining_offsets = {
                    "INITIAL_30M": max(1, getattr(settings, "FOLLOWUP_30M_DELAY_MINUTES", 30) - 5),
                    "INITIAL_1H": max(1, getattr(settings, "FOLLOWUP_1H_DELAY_MINUTES", 60) - 5),
                    "INITIAL_6H": max(1, getattr(settings, "FOLLOWUP_6H_DELAY_MINUTES", 360) - 5),
                }
            elif item.followup_type == "INITIAL_30M":
                remaining_offsets = {
                    "INITIAL_1H": max(1, getattr(settings, "FOLLOWUP_1H_DELAY_MINUTES", 60) - 30),
                    "INITIAL_6H": max(1, getattr(settings, "FOLLOWUP_6H_DELAY_MINUTES", 360) - 30),
                }
            elif item.followup_type == "INITIAL_1H":
                remaining_offsets = {
                    "INITIAL_6H": max(1, getattr(settings, "FOLLOWUP_6H_DELAY_MINUTES", 360) - 60),
                }

            if remaining_offsets:
                now_act = datetime.now(timezone.utc)
                later_schedules = (
                    db.query(models.LeadFollowupSchedule)
                    .filter(
                        models.LeadFollowupSchedule.lead_id == lead.id,
                        models.LeadFollowupSchedule.followup_type.in_(list(remaining_offsets.keys())),
                        models.LeadFollowupSchedule.status.in_(["PENDING", "DEFERRED", "DEFERRED_WINDOW_CLOSED"]),
                    )
                    .all()
                )
                for later_item in later_schedules:
                    offset_mins = remaining_offsets.get(later_item.followup_type, 30)
                    intended_dt = now_act + timedelta(minutes=offset_mins)
                    new_slot = next_business_hour_slot(intended_dt)
                    later_item.intended_at = intended_dt
                    later_item.scheduled_at = new_slot
                    later_item.next_eligible_check_at = new_slot
                    later_item.status = "PENDING"
                    logger.info(
                        f"[{request_id}] FOLLOWUP_SCHEDULE_CADENCE_RECALCULATED | lead_id={lead.id} | "
                        f"trigger_stage={item.followup_type} | stage={later_item.followup_type} | "
                        f"intended_at={intended_dt.isoformat()} | new_scheduled_at={new_slot.isoformat()}"
                    )
                db.commit()
        else:
            crud.mark_followup_failed(db, item.id, error="outbound_queue_rejected")
            logger.warning(
                f"[{request_id}] FOLLOWUP_QUEUE_REJECTED | lead_id={lead.id} | "
                f"type={item.followup_type} | reason=outbound_queue_rejected"
            )

    async def _dispatch_post_conversation_followup(
        self,
        db: models.Session,
        item: models.LeadFollowupSchedule,
        lead: models.Lead,
        request_id: str,
    ) -> None:
        """
        Dispatches a post-conversation consultant follow-up message:
        Uses contextual Chief Data Scientist availability check if 24h window is open;
        falls back to approved Meta template if closed.
        """
        from app.services.whatsapp_client import get_whatsapp_client
        from app.services.outbound_queue import get_outbound_queue, QueuePriority
        from app.services.post_conversation_followup_generator import PostConversationFollowupGenerator

        wa_client = get_whatsapp_client()
        is_window_open = wa_client.is_session_window_open(lead)

        content_dict = PostConversationFollowupGenerator.generate_message(
            lead=lead,
            followup_type=item.followup_type,
            request_id=request_id,
            is_window_open=is_window_open,
        )

        outbound_q = get_outbound_queue()

        if content_dict.get("transport_mode") == "text":
            logger.info(
                f"[{request_id}] POST_CONVERSATION_FOLLOWUP_DISPATCHING | lead_id={lead.id} | "
                f"type={item.followup_type} | transport=text | window_open=True"
            )
            payload = {
                "phone": lead.phone,
                "message": content_dict["message"],
                "lead_id": lead.id,
                "schedule_id": item.id,
                "followup_type": item.followup_type,
                "message_type": "text",
                "trigger_source": f"post_conversation_{item.followup_type.lower()}_open_window",
            }
            pushed = outbound_q.push("whatsapp", payload, request_id, priority=QueuePriority.CAMPAIGN)
            success = bool(pushed)
            reason = "" if success else "outbound_queue_rejected"
        else:
            from app.services.meta_template_registry import MetaTemplateRegistry
            tmpl_name = content_dict.get("template_name") or getattr(settings, "META_POST_CONVERSATION_15M_TEMPLATE", "aa_freshlead_day1_followup")
            spec = MetaTemplateRegistry.get_spec_by_meta_name(tmpl_name)
            tmpl_lang = getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", None) or (spec.language if spec else "en_US")
            tmpl_params = content_dict.get("template_params")
            if spec and tmpl_params is None:
                _, tmpl_params = MetaTemplateRegistry.extract_parameters_for_template(tmpl_name, lead)
            preflight_ok, preflight_reason = MetaTemplateRegistry.validate_preflight(
                template_name=tmpl_name,
                language_code=tmpl_lang,
                params=tmpl_params,
                lead_id=lead.id,
                request_id=request_id,
            )
            if not preflight_ok:
                crud.mark_followup_failed(db, item.id, error=f"template_preflight_failed:{preflight_reason}")
                return
            logger.info(
                f"[{request_id}] POST_CONVERSATION_FOLLOWUP_DISPATCHING | lead_id={lead.id} | "
                f"type={item.followup_type} | transport=template | template={tmpl_name}"
            )
            payload = {
                "phone": lead.phone,
                "message": content_dict.get("message") or f"Meta Template: {tmpl_name}",
                "template_name": tmpl_name,
                "template_params": tmpl_params,
                "language_code": tmpl_lang,
                "lead_id": lead.id,
                "schedule_id": item.id,
                "followup_type": item.followup_type,
                "message_type": "template",
                "trigger_source": f"post_conversation_{item.followup_type.lower()}_closed_window",
            }
            pushed = outbound_q.push("whatsapp", payload, request_id, priority=QueuePriority.CAMPAIGN)
            success = bool(pushed)
            reason = "" if success else "outbound_queue_rejected"

        if success:
            now_sent = datetime.now(timezone.utc)
            crud.mark_followup_sent(db, item.id, sent_at=now_sent)
            crud.update_lead_last_proactive_message_at(db, lead.id, sent_at=now_sent)

            # Record specific post-conversation follow-up timestamp on Lead
            if item.followup_type == "POST_CONVERSATION_15M":
                lead.post_conv_followup_15m_sent_at = now_sent
            elif item.followup_type == "POST_CONVERSATION_1H":
                lead.post_conv_followup_1h_sent_at = now_sent
                # Final post-conversation follow-up completed -> mark sequence stopped
                crud.set_post_conversation_followup_stopped(db, lead.id, reason="all_post_conversation_followups_sent")
            db.commit()

            # Record in multi-level memory that consultant follow-up was sent so dialogue state recognizes affirmative responses
            try:
                from app.services.memory_manager import MultiLevelMemoryManager
                memory_mgr = MultiLevelMemoryManager.from_lead(lead)
                memory_mgr.set_pending_state(
                    action="consultation",
                    topic="consultation",
                    cta_type="CONSULTANT_REQUEST",
                    question=content_dict.get("message") or "Shall I check availability for you?",
                    expected_action_if_yes="consultation",
                    last_ai_question_type="consultant_reengagement",
                    last_ai_message_text=content_dict.get("message", "")[:200]
                )
                lead.memory_v2 = memory_mgr.to_dict()
                db.commit()
            except Exception as mem_err:
                logger.warning(f"[{request_id}] Memory manager dialogue state update warning: {mem_err}")

            logger.info(
                f"[{request_id}] POST_CONVERSATION_FOLLOWUP_SENT | lead_id={lead.id} | "
                f"type={item.followup_type} | transport={content_dict.get('transport_mode')} | status=SENT"
            )
            get_metrics_registry().increment("followups_sent_count")
        else:
            logger.warning(
                f"[{request_id}] POST_CONVERSATION_QUEUE_REJECTED | lead_id={lead.id} | "
                f"type={item.followup_type} | reason={reason}"
            )
            crud.mark_followup_failed(db, item.id, error=reason)

    async def _dispatch_memory_followup(
        self,
        db: models.Session,
        item: models.LeadFollowupSchedule,
        lead: models.Lead,
        request_id: str,
    ) -> None:
        """
        Dispatches a memory-grounded follow-up respecting 24h Meta session window.
        """
        from app.services.whatsapp_client import get_whatsapp_client
        wa_client = get_whatsapp_client()
        is_window_open = wa_client.is_session_window_open(lead)

        content_dict = await MemoryFollowupGenerator.generate_message(
            lead=lead,
            request_id=request_id,
            is_window_open=is_window_open,
        )

        from app.services.outbound_queue import get_outbound_queue
        outbound_q = get_outbound_queue()

        if content_dict.get("transport_mode") == "text":
            payload = {
                "phone": lead.phone,
                "message": content_dict["message"],
                "lead_id": lead.id,
                "message_type": "text",
                "trigger_source": "memory_followup_open_window",
            }
        else:
            from app.services.meta_template_registry import MetaTemplateRegistry
            tmpl_name = content_dict.get("template_name") or getattr(settings, "META_MEMORY_FOLLOWUP_TEMPLATE", "aa_freshlead_day2_followup")
            spec = MetaTemplateRegistry.get_spec_by_meta_name(tmpl_name)
            tmpl_lang = spec.language if spec else "en_US"
            tmpl_params = content_dict.get("template_params")
            if spec and tmpl_params is None:
                _, tmpl_params = MetaTemplateRegistry.extract_parameters_for_template(tmpl_name, lead)
            preflight_ok, preflight_reason = MetaTemplateRegistry.validate_preflight(
                template_name=tmpl_name,
                language_code=tmpl_lang,
                params=tmpl_params,
                lead_id=lead.id,
                request_id=request_id,
            )
            if not preflight_ok:
                crud.mark_followup_failed(db, item.id, error=f"template_preflight_failed:{preflight_reason}")
                return
            payload = {
                "phone": lead.phone,
                "message": f"Meta Template: {tmpl_name}",
                "template_name": tmpl_name,
                "template_params": tmpl_params,
                "language_code": tmpl_lang,
                "lead_id": lead.id,
                "message_type": "template",
                "trigger_source": "memory_followup_closed_window",
            }

        pushed = outbound_q.push("whatsapp", payload, request_id, priority=4)
        if pushed:
            now_sent = datetime.now(timezone.utc)
            crud.mark_followup_sent(db, item.id, sent_at=now_sent)
            crud.update_lead_memory_followup_stats(db, lead.id, sent_at=now_sent)
            logger.info(f"[{request_id}] MEMORY_FOLLOWUP_SENT | lead_id={lead.id} | transport={content_dict['transport_mode']}")
            get_metrics_registry().increment("followups_sent_count")
        else:
            crud.mark_followup_failed(db, item.id, error="outbound_queue_rejected")

    async def _dispatch_status_email_followup(
        self,
        db: models.Session,
        item: models.LeadFollowupSchedule,
        lead: models.Lead,
        request_id: str,
    ) -> None:
        """
        Dispatches Day 1, Day 2, Day 3 status email follow-ups.
        Checks status constancy, compiles email template, sends via SMTP,
        and logs timeline events and SentEmail idempotency ledger.
        """
        from app.services.email_service import EmailService
        from app.services.status_automation_engine import STATUS_AUTOMATION_RULES, normalize_status_key, _jinja_env

        if not lead.email:
            crud.mark_followup_skipped(db, item.id, reason="missing_email_address")
            return

        # Status consistency check: Ensure lead is still in the expected status
        scheduled_status = None
        day_num = 1
        if item.idempotency_key and ":status:" in item.idempotency_key:
            parts = item.idempotency_key.split(":")
            if len(parts) >= 4:
                scheduled_status = parts[3].replace("_", " ")
            if len(parts) >= 5 and parts[4].startswith("day_"):
                try:
                    day_num = int(parts[4].replace("day_", ""))
                except Exception:
                    pass

        current_norm_status = normalize_status_key(lead.status)
        if scheduled_status and current_norm_status != normalize_status_key(scheduled_status):
            crud.mark_followup_skipped(
                db, item.id, reason=f"status_changed_from_{scheduled_status}_to_{lead.status}"
            )
            logger.info(
                f"[{request_id}] STATUS_EMAIL_FOLLOWUP_SKIPPED | lead_id={lead.id} | "
                f"scheduled_status={scheduled_status} | current_status={lead.status} | reason=status_mismatch"
            )
            return

        rule = STATUS_AUTOMATION_RULES.get(current_norm_status)
        if not rule:
            crud.mark_followup_skipped(db, item.id, reason=f"no_rule_for_status_{current_norm_status}")
            return

        # Check if already sent
        campaign_tag = f"status_{current_norm_status.replace(' ', '_')}_day_{day_num}"
        if crud.has_sent_email(db, lead.id, campaign_type=campaign_tag, template_version="1.0"):
            crud.mark_followup_skipped(db, item.id, reason="already_sent_idempotent")
            logger.info(f"[{request_id}] STATUS_EMAIL_FOLLOWUP_SKIPPED | lead_id={lead.id} | reason=already_sent")
            return

        template_filename = item.template_key or rule.followup_templates.get(day_num, rule.email_template)
        subject_template_str = rule.followup_subjects.get(day_num, rule.email_subject)

        lead_name = lead.name or "Learner"
        first_name = lead_name.split()[0] if lead_name and lead_name.strip() else "Learner"

        # Render subject
        try:
            subj_tmpl = _jinja_env.from_string(subject_template_str)
            rendered_subject = subj_tmpl.render(candidate_name=lead_name, first_name=first_name)
        except Exception:
            rendered_subject = subject_template_str.replace("{{ candidate_name }}", lead_name).replace("{{ first_name }}", first_name)

        # Context for Jinja template
        extra_data = lead.data or {} if isinstance(lead.data, dict) else {}
        context = {
            "candidate_name": lead_name,
            "first_name": first_name,
            "program_name": "Data Engineering & Generative AI Program",
            "cta_text": rule.cta_text,
            "cta_url": rule.cta_url,
            "subject": rendered_subject,
            "presentation_datetime": (
                extra_data.get("presentation_time")
                or extra_data.get("presentation_datetime")
                or extra_data.get("scheduled_time")
            ),
        }

        template_rel_path = f"status/{template_filename}"
        try:
            template = _jinja_env.get_template(template_rel_path)
            full_html = template.render(**context)
        except Exception as tmpl_err:
            logger.error(
                f"[{request_id}] JINJA_STATUS_FOLLOWUP_RENDER_ERROR | template={template_rel_path} | error={tmpl_err}"
            )
            full_html = (
                f"<p>Hello {first_name},</p>"
                f"<p>Following up on your interest in Analytics Avenue. Your profile status is <strong>{rule.display_name}</strong>.</p>"
                f"<p><a href='{rule.cta_url}'>{rule.cta_text}</a></p>"
            )

        plain_text = (
            f"Hello {lead_name},\n\n"
            f"Following up on your enquiry at Analytics Avenue. Current status: {rule.display_name}.\n\n"
            f"Visit: {rule.cta_url}\n\n"
            f"Best Regards,\nAnalytics Avenue Team"
        )

        from app.services.consent_service import evaluate_lead_consent
        email_consent = evaluate_lead_consent(db, lead, "email", lead_id=lead.id)
        if not email_consent.allowed:
            crud.mark_followup_skipped(db, item.id, reason=f"consent_suppressed:{email_consent.reason}")
            return

        email_svc = EmailService()
        outcome_out: dict = {}
        success = await email_svc._send_with_retry(
            to_email=lead.email,
            to_name=lead_name,
            subject=rendered_subject,
            plain_text=plain_text,
            html=full_html,
            event_tag=f"STATUS_EMAIL_DAY_{day_num}_{current_norm_status.upper().replace(' ', '_')}",
            template_name=template_filename,
            template_version="1.0",
            lead_id=lead.id,
            outcome_out=outcome_out,
        )

        if success:
            now_sent = datetime.now(timezone.utc)
            crud.mark_followup_sent(db, item.id, sent_at=now_sent)
            crud.update_or_record_sent_email(db, lead.id, campaign_type=campaign_tag, template_version="1.0")

            # Timeline event
            crud.create_initial_communication_event(
                db,
                lead_id=lead.id,
                channel="email",
                message_type="STATUS_EMAIL_SENT",
                recipient=lead.email,
                subject=rendered_subject,
                message=f"Sent Day {day_num} follow-up email for status '{rule.display_name}'",
                delivery_status="SENT",
                template_name=template_filename,
                message_version="1.0",
                priority=2,
            )
            logger.info(
                f"[{request_id}] STATUS_EMAIL_FOLLOWUP_SENT | lead_id={lead.id} | "
                f"status={rule.display_name} | day={day_num} | recipient={lead.email}"
            )
            get_metrics_registry().increment("followups_sent_count")
        elif outcome_out.get("is_timeout"):
            reason = str(outcome_out.get("reason") or "smtp_uncertain_timeout")[:500]
            sched = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.id == item.id).first()
            if sched and sched.status not in ("SENT", "DELIVERED", "COMPLETED"):
                sched.status = "UNCERTAIN_TIMEOUT"
                sched.last_error = reason
                db.commit()
            crud.create_initial_communication_event(
                db,
                lead_id=lead.id,
                channel="email",
                message_type="STATUS_EMAIL",
                recipient=lead.email,
                subject=rendered_subject,
                message=f"Status follow-up Day {day_num} ended in uncertain SMTP timeout",
                delivery_status="UNCERTAIN_TIMEOUT",
                template_name=template_filename,
                message_version="1.0",
                priority=2,
            )
            logger.warning(
                f"[{request_id}] STATUS_EMAIL_UNCERTAIN_TIMEOUT | lead_id={lead.id} | "
                f"schedule_id={item.id} | reason={reason} | action=halt_no_auto_resend"
            )
        else:
            crud.mark_followup_failed(db, item.id, error=str(outcome_out.get("reason") or "email_send_failed")[:500])

    async def _dispatch_status_followup(
        self,
        db: models.Session,
        item: models.LeadFollowupSchedule,
        lead: models.Lead,
        request_id: str,
    ) -> None:
        """Dispatches status-driven follow-ups through existing template registry."""
        template_key = item.template_key or "fresh_lead_day_2"
        success, reason = enqueue_pipeline_whatsapp_template(
            db=db,
            lead=lead,
            template_key=template_key,
            request_id=request_id,
            priority=4,
        )
        if success:
            crud.mark_followup_sent(db, item.id)
            crud.update_lead_last_proactive_message_at(db, lead.id)
            get_metrics_registry().increment("followups_sent_count")
        else:
            crud.mark_followup_failed(db, item.id, error=reason)

    @classmethod
    async def recover_single_failed_followup(
        cls,
        db: models.Session,
        schedule_id: int,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Safely recovers a single failed follow-up task with all 12 safety checks:
        - Lead existence, opt-out, terminal CRM status
        - Candidate reply check (cancels initial sequence if replied)
        - Newer follow-up check (cancels older if newer already succeeded)
        - Business hours check (09:00 - 22:00 IST)
        - Stage-specific compliant template (or dynamic text if window open)
        - Status protection (SENT stamped strictly on Meta confirmation)
        """
        req_id = request_id or f"fu_rec_{schedule_id}_{int(time.time())}"
        item = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.id == schedule_id).first()
        if not item:
            logger.warning(f"[{req_id}] FOLLOWUP_RECOVERY_SKIPPED | schedule_id={schedule_id} | reason=item_not_found")
            return {"status": "SKIPPED", "reason": "item_not_found", "schedule_id": schedule_id}

        if item.status not in ("FAILED", "DEAD_LETTER"):
            logger.info(f"[{req_id}] FOLLOWUP_RECOVERY_SKIPPED | schedule_id={schedule_id} | current_status={item.status} | reason=not_in_failed_state")
            return {"status": "SKIPPED", "reason": f"status_is_{item.status}", "schedule_id": schedule_id}

        lead = crud.get_lead(db, item.lead_id)
        if not lead:
            crud.mark_followup_skipped(db, item.id, reason="lead_not_found")
            logger.warning(f"[{req_id}] FOLLOWUP_RECOVERY_SKIPPED | schedule_id={schedule_id} | reason=lead_not_found")
            return {"status": "SKIPPED", "reason": "lead_not_found", "schedule_id": schedule_id}

        # 1. Centralized consent, opt-out & terminal CRM status checks
        from app.services.consent_service import evaluate_lead_consent, resolve_whatsapp_authorization
        if item.followup_type.startswith("STATUS_EMAIL"):
            consent_res = evaluate_lead_consent(db, lead, "email")
        else:
            consent_res = resolve_whatsapp_authorization(db, lead, message_purpose="MARKETING")
        if not consent_res.allowed:
            crud.mark_followup_skipped(db, item.id, reason=f"consent_suppressed:{consent_res.reason}")
            logger.info(f"[{req_id}] FOLLOWUP_RECOVERY_SKIPPED | schedule_id={schedule_id} | lead_id={lead.id} | reason={consent_res.reason}")
            return {"status": "SKIPPED", "reason": consent_res.reason, "schedule_id": schedule_id}

        # 2. Stopped sequence check
        if getattr(lead, "initial_followup_stopped", False) or getattr(lead, "initial_followup_sequence_stopped", False):
            crud.mark_followup_skipped(db, item.id, reason="initial_sequence_stopped")
            logger.info(f"[{req_id}] FOLLOWUP_RECOVERY_SKIPPED | schedule_id={schedule_id} | lead_id={lead.id} | reason=initial_sequence_stopped")
            return {"status": "SKIPPED", "reason": "initial_sequence_stopped", "schedule_id": schedule_id}

        # 4. Check if a newer follow-up already succeeded
        followup_order = ["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]
        if item.followup_type in followup_order:
            curr_idx = followup_order.index(item.followup_type)
            newer_types = followup_order[curr_idx + 1:]
            newer_sent = db.query(models.LeadFollowupSchedule).filter(
                models.LeadFollowupSchedule.lead_id == lead.id,
                models.LeadFollowupSchedule.followup_type.in_(newer_types),
                models.LeadFollowupSchedule.status == "SENT"
            ).first()
            if newer_sent:
                crud.mark_followup_skipped(db, item.id, reason=f"newer_followup_{newer_sent.followup_type}_already_sent")
                logger.info(
                    f"[{req_id}] FOLLOWUP_RECOVERY_SKIPPED | schedule_id={schedule_id} | lead_id={lead.id} | "
                    f"reason=newer_followup_already_sent | newer_type={newer_sent.followup_type}"
                )
                return {"status": "SKIPPED", "reason": "newer_followup_already_sent", "schedule_id": schedule_id}

        # 5. Business hours check (09:00 - 22:00 IST)
        now_utc = datetime.now(timezone.utc)
        if not is_business_hours(now_utc):
            next_slot = next_business_hour_slot(now_utc)
            crud.mark_followup_deferred(db, item.id, next_slot, reason="outside_business_hours")
            logger.info(
                f"[{req_id}] FOLLOWUP_RECOVERY_DEFERRED | schedule_id={schedule_id} | lead_id={lead.id} | "
                f"next_slot={next_slot.isoformat()} | reason=outside_business_hours"
            )
            return {"status": "DEFERRED", "next_slot": next_slot.isoformat(), "schedule_id": schedule_id}

        # 6. Central Arbiter evaluation
        decision = FollowupArbiter.evaluate(
            db=db,
            lead_id=lead.id,
            followup_type=item.followup_type,
            schedule_id=item.id,
        )
        if decision.status == "DEFER":
            new_slot = decision.next_eligible_at or next_business_hour_slot(now_utc)
            crud.mark_followup_deferred(db, item.id, new_slot, reason=decision.reason)
            logger.info(f"[{req_id}] FOLLOWUP_RECOVERY_DEFERRED | schedule_id={schedule_id} | reason={decision.reason}")
            return {"status": "DEFERRED", "reason": decision.reason, "schedule_id": schedule_id}

        if decision.status in ("SUPPRESS", "CANCEL"):
            crud.mark_followup_skipped(db, item.id, reason=decision.reason)
            logger.info(f"[{req_id}] FOLLOWUP_RECOVERY_SKIPPED | schedule_id={schedule_id} | reason={decision.reason}")
            return {"status": "SKIPPED", "reason": decision.reason, "schedule_id": schedule_id}

        # 7. Eligible for recovery dispatch
        logger.info(
            f"[{req_id}] FOLLOWUP_RECOVERY_ELIGIBLE | schedule_id={schedule_id} | "
            f"lead_id={lead.id} | type={item.followup_type}"
        )

        scheduler = get_followup_scheduler()
        await scheduler._dispatch_initial_followup(db, item, lead, req_id)
        return {"status": "DISPATCHED", "schedule_id": schedule_id, "lead_id": lead.id, "type": item.followup_type}

    @classmethod
    async def recover_failed_followup_tasks(
        cls,
        db: models.Session,
        max_items: int = 50,
        pacing_delay_seconds: float = 5.0,
    ) -> Dict[str, Any]:
        """
        Performs safe, serialized, one-by-one recovery of genuinely valid failed tasks.
        Never performs bulk replaying. Enforces candidate reply cancellation, business hours,
        stage-specific templates, and inter-task pacing delay.
        """
        logger.info(f"FOLLOWUP_RECOVERY_STARTED | max_items={max_items} | pacing_delay={pacing_delay_seconds}s")
        failed_items = (
            db.query(models.LeadFollowupSchedule)
            .filter(
                models.LeadFollowupSchedule.status.in_(["FAILED", "DEAD_LETTER"]),
                models.LeadFollowupSchedule.followup_type.in_(["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"])
            )
            .order_by(models.LeadFollowupSchedule.scheduled_at.asc())
            .limit(max_items)
            .all()
        )

        results: Dict[str, Any] = {
            "total_candidates": len(failed_items),
            "dispatched": 0,
            "skipped": 0,
            "deferred": 0,
            "errors": 0,
            "details": [],
        }

        for idx, item in enumerate(failed_items):
            try:
                rec_res = await cls.recover_single_failed_followup(db, item.id)
                status = rec_res.get("status")
                results["details"].append(rec_res)
                if status == "DISPATCHED":
                    results["dispatched"] += 1
                elif status == "DEFERRED":
                    results["deferred"] += 1
                elif status == "SKIPPED":
                    results["skipped"] += 1

                # Inter-message serialized pacing delay
                if idx < len(failed_items) - 1 and pacing_delay_seconds > 0:
                    await asyncio.sleep(pacing_delay_seconds)

            except Exception as e:
                logger.error(f"FOLLOWUP_RECOVERY_FAILED | schedule_id={item.id} | error={e}")
                results["errors"] += 1
                results["details"].append({"status": "ERROR", "schedule_id": item.id, "error": str(e)})

        logger.info(
            f"FOLLOWUP_RECOVERY_COMPLETED | candidates={results['total_candidates']} | "
            f"dispatched={results['dispatched']} | skipped={results['skipped']} | "
            f"deferred={results['deferred']} | errors={results['errors']}"
        )
        return results

    @classmethod
    async def evaluate_lead_followups(cls, lead_id: int, allow_nurture: bool = True) -> int:
        """
        Immediately evaluates and processes any due or deferred follow-ups for a specific lead.
        Called when session window opens or on urgent trigger without waiting for the 5m cycle.
        Guarantees:
          - Queries DEFERRED, DEFERRED_WINDOW_CLOSED, and due PENDING follow-ups.
          - Enforces FOLLOWUP_MAX_DEFER_HOURS = 72 expiry guard.
          - Dispatches oldest eligible task immediately via plain-text send.
          - When allow_nurture=False (e.g. on inbound message wake), suppresses nurture follow-ups.
        """
        now_utc = datetime.now(timezone.utc)
        db = SessionLocal()
        try:
            items = (
                db.query(models.LeadFollowupSchedule)
                .filter(
                    models.LeadFollowupSchedule.lead_id == lead_id,
                    or_(
                        and_(
                            models.LeadFollowupSchedule.status == "PENDING",
                            models.LeadFollowupSchedule.scheduled_at <= now_utc,
                        ),
                        models.LeadFollowupSchedule.status.in_(["DEFERRED", "DEFERRED_WINDOW_CLOSED"]),
                    ),
                )
                .order_by(models.LeadFollowupSchedule.scheduled_at.asc())
                .all()
            )
            if not items:
                return 0

            max_defer_hours = getattr(settings, "FOLLOWUP_MAX_DEFER_HOURS", 72)
            eligible_item = None

            for it in items:
                # Task T3: Suppress nurture follow-ups on inbound wake
                if not allow_nurture and it.followup_type.startswith("INITIAL_"):
                    logger.info(
                        f"FOLLOWUP_NURTURE_EVAL_SUPPRESSED_ON_INBOUND | lead_id={lead_id} | "
                        f"schedule_id={it.id} | type={it.followup_type} | reason=inbound_trigger"
                    )
                    continue

                origin_dt = it.intended_at or it.scheduled_at
                if origin_dt:
                    if origin_dt.tzinfo is None:
                        origin_dt = origin_dt.replace(tzinfo=timezone.utc)
                    age_hours = (now_utc - origin_dt).total_seconds() / 3600.0
                    if age_hours > max_defer_hours:
                        logger.warning(
                            f"FOLLOWUP_DEFERRED_TOO_LONG | schedule_id={it.id} | lead_id={lead_id} | "
                            f"type={it.followup_type} | age_hours={age_hours:.1f} | max_hours={max_defer_hours} | action=expire"
                        )
                        crud.mark_followup_skipped(db, it.id, reason=f"deferred_exceeded_{max_defer_hours}h")
                        continue

                if eligible_item is None:
                    eligible_item = it

            if not eligible_item:
                return 0

            scheduler = get_followup_scheduler()
            worker_id = f"worker_eval_{int(time.time())}"
            claimed = crud.claim_followup_for_processing(db, eligible_item.id, worker_id=worker_id, lock_ttl_seconds=60)
            if claimed:
                await scheduler._process_single_followup(eligible_item.id, worker_id)
                return 1
            return 0
        finally:
            db.close()


# Module-level singleton
_followup_scheduler_instance = FollowupScheduler()


def get_followup_scheduler() -> FollowupScheduler:
    """Returns the singleton FollowupScheduler instance."""
    return _followup_scheduler_instance
