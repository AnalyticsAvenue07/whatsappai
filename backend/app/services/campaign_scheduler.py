"""
campaign_scheduler.py — Unified CRM Pipeline Follow-up & Drip Scheduler.

Automates scheduled follow-up sequences for:
1. Fresh Leads:
   - Day 1: aa_freshlead_day1_followup (Sent at intake / Day 1)
   - Day 2: aa_freshlead_day2_followup (Sent after >= 1 day / 24 hrs)
   - Day 4: aa_freshlead_day4_followup (Sent after >= 3 days / 4 days)

2. Presentation Scheduled Leads:
   - Day 1: aa_pres_sched_day1_followup (Sent on status update)
   - Day 2: aa_pres_sched_day2_followup (2 days before / Day 2 follow-up)
   - Day 3: aa_pres_sched_day3_followup (24 hours before / Day 3 follow-up)
   - Day 4: aa_pres_done_day4_followup (Presentation day reminder)

3. Fee Pending Leads:
   - Day 1: aa_fee_pending_reminder (Sent on status update)
   - Day 2: aa_fee_pending_day2_followup (2 weeks pending follow-up)
   - Day 4: aa_fee_pending_day4_followup (4 weeks / 1 month pending follow-up)

All follow-ups strictly exclude historical/past leads (created_at < FOLLOWUP_ACTIVATION_CUTOFF or historical_import = True).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from sqlalchemy import or_
from app import crud, models
from app.config import settings
from app.database import SessionLocal
from app.models import Lead
from app.services.knowledge_base import AvyKnowledgeProvider
from app.services.whatsapp_templates import (
    enqueue_pipeline_whatsapp_template,
    is_lead_eligible_for_automated_followup,
    PIPELINE_TEMPLATES,
)
from app.utils.comm_utils import normalize_name

logger = logging.getLogger(__name__)

# How often (seconds) the scheduler checks for leads due for follow-ups
_CAMPAIGN_CHECK_INTERVAL = int(os.getenv("CAMPAIGN_CHECK_INTERVAL_SECONDS", "1800"))  # every 30 mins

# Skip leads who have already replied (in an active conversational thread)
_CAMPAIGN_SKIP_REPLIED = os.getenv("CAMPAIGN_SKIP_REPLIED", "true").lower() == "true"

# Stages where fresh lead campaign messages should NOT be sent
_FRESH_LEAD_SKIP_STAGES = {
    "enrolled",
    "enrollment",
    "handoff_requested",
    "won",
    "payment received",
    "presentation scheduled",
    "presentation done",
    "fee pending",
    "not interested",
    "lost",
}

# Fresh lead campaign day -> minimum days since campaign_started_at
_FRESH_LEAD_SCHEDULE = {
    2: 1,  # Day 2 message after >= 1 day (24 hrs) -> aa_freshlead_day2_followup
    4: 3,  # Day 4 message after >= 3 days -> aa_freshlead_day4_followup
}


def check_prior_permanent_provider_failure(db, lead: Lead) -> Tuple[bool, Optional[int]]:
    """
    Checks if the lead has any prior permanent provider rejection (e.g. 131049, 131026, 131030).
    Guarantees err_code is NEVER None if permanent failure is detected.
    Backfills provider_error_code on CommunicationEvent if missing.
    """
    import re
    from app.services.provider_error_classifier import MetaErrorClassifier

    # 1. First check if lead is flagged as provider retry blocked
    if getattr(lead, "provider_retry_blocked", False):
        return True, 131049

    prior_perm_failure = (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.lead_id == lead.id,
            or_(
                models.CommunicationEvent.provider_error_code.in_([131049, 131026, 131030]),
                models.CommunicationEvent.delivery_status == "DEAD_LETTER",
            ),
        )
        .order_by(
            models.CommunicationEvent.provider_error_code.desc().nullslast(),
            models.CommunicationEvent.created_at.desc(),
        )
        .first()
    )

    if not prior_perm_failure:
        return False, None

    err_code = prior_perm_failure.provider_error_code
    if err_code is None:
        any_code_ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.provider_error_code.isnot(None),
            )
            .order_by(models.CommunicationEvent.created_at.desc())
            .first()
        )
        if any_code_ev:
            err_code = any_code_ev.provider_error_code
        elif prior_perm_failure.failure_reason:
            code_match = re.search(r"\b(13\d{4}|429|401|403|500|502|503|504)\b", str(prior_perm_failure.failure_reason))
            if code_match:
                err_code = int(code_match.group(1))
            else:
                cls_res = MetaErrorClassifier.classify(message=prior_perm_failure.failure_reason)
                err_code = cls_res.code

    if err_code is None:
        err_code = 131049

    if prior_perm_failure.provider_error_code is None and err_code is not None:
        try:
            prior_perm_failure.provider_error_code = err_code
            db.commit()
        except Exception:
            pass

    return True, err_code


class CampaignScheduler:
    """
    Unified Pipeline Follow-up Scheduler for active new leads.
    """

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self._stats = {
            "running": False,
            "last_check": None,
            "total_sent": 0,
            "errors": [],
        }

    async def start(self) -> None:
        """Start the background campaign loop."""
        if self._task is not None and not self._task.done():
            logger.warning("CAMPAIGN_SCHEDULER_ALREADY_RUNNING | skipping start()")
            return

        logger.info(
            f"CAMPAIGN_SCHEDULER_STARTING | "
            f"check_interval={_CAMPAIGN_CHECK_INTERVAL}s | "
            f"cutoff={settings.FOLLOWUP_ACTIVATION_CUTOFF}"
        )
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop())
        self._stats["running"] = True
        logger.info("CAMPAIGN_SCHEDULER_STARTED ✅")

    async def stop(self) -> None:
        """Gracefully stop the campaign loop."""
        if self._task is None or self._task.done():
            return

        logger.info("CAMPAIGN_SCHEDULER_STOPPING...")
        self._stop_event.set()
        await self._task
        self._stats["running"] = False
        logger.info("CAMPAIGN_SCHEDULER_STOPPED ✅")

    async def _loop(self) -> None:
        """Main loop."""
        # Prevent campaign startup burst from starving fresh leads and candidate conversations
        startup_delay = int(os.getenv("CAMPAIGN_STARTUP_DELAY_SECONDS", "60"))
        if startup_delay > 0:
            logger.info(f"CAMPAIGN_SCHEDULER_STARTUP_DELAY | waiting {startup_delay}s before first cycle to protect fresh leads")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=startup_delay)
                if self._stop_event.is_set():
                    return
            except asyncio.TimeoutError:
                pass

        while not self._stop_event.is_set():
            try:
                await self._run_cycle()
            except Exception:
                logger.error("CAMPAIGN_SCHEDULER_CYCLE_ERROR:\n" + traceback.format_exc())
                self._stats["errors"].append({
                    "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                    "error": traceback.format_exc()[:500],
                })

            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=_CAMPAIGN_CHECK_INTERVAL,
                )
            except asyncio.TimeoutError:
                pass

        logger.info("CAMPAIGN_SCHEDULER_LOOP_EXITED")

    async def _run_cycle(self) -> None:
        """Single check cycle across pipeline follow-up stages."""
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.debug("CAMPAIGN_CYCLE_SKIPPED | outbound_automation_disabled")
            return

        now = datetime.now(tz=timezone.utc)
        self._stats["last_check"] = now.isoformat()

        db = SessionLocal()
        try:
            # 1. Fresh Lead Drip
            fresh_leads = crud.get_leads_for_campaign(db)
            # 2. Presentation Follow-ups
            pres_leads = crud.get_leads_for_presentation_followup(db)
            # 3. Fee Pending Follow-ups
            fee_leads = crud.get_leads_for_fee_pending_followup(db)
        finally:
            db.close()

        sent_count = 0

        # Process Fresh Lead Drips
        for lead in fresh_leads:
            try:
                if await self._process_fresh_lead_drip(lead):
                    sent_count += 1
            except Exception as e:
                logger.error(f"FRESH_LEAD_DRIP_ERROR | lead_id={lead.id} | error={e}")

        # Process Presentation Scheduled Reminders
        for lead in pres_leads:
            try:
                if await self._process_presentation_drip(lead):
                    sent_count += 1
            except Exception as e:
                logger.error(f"PRES_DRIP_ERROR | lead_id={lead.id} | error={e}")

        # Process Fee Pending Reminders
        for lead in fee_leads:
            try:
                if await self._process_fee_pending_drip(lead):
                    sent_count += 1
            except Exception as e:
                logger.error(f"FEE_DRIP_ERROR | lead_id={lead.id} | error={e}")

        if sent_count:
            logger.info(f"CAMPAIGN_CYCLE_COMPLETE | messages_queued={sent_count}")
            self._stats["total_sent"] += sent_count
        else:
            logger.debug("CAMPAIGN_CYCLE_COMPLETE | no drip messages due")

    async def _process_fresh_lead_drip(self, lead: Lead) -> bool:
        """Evaluate Fresh Lead Day 2 and Day 4 follow-ups."""
        eligible, reason = is_lead_eligible_for_automated_followup(lead)
        if not eligible:
            return False

        stage = (lead.status or lead.conversation_state or "").strip().lower()
        if any(s in stage for s in _FRESH_LEAD_SKIP_STAGES):
            return False

        if _CAMPAIGN_SKIP_REPLIED and lead.last_message_time is not None:
            return False

        if not lead.campaign_started_at or not lead.phone:
            return False

        now = datetime.now(tz=timezone.utc)
        started_at = lead.campaign_started_at
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=timezone.utc)
        days_elapsed = (now - started_at).days
        current_day = lead.campaign_day_sent or 1

        next_day: Optional[int] = None
        for day, min_days in sorted(_FRESH_LEAD_SCHEDULE.items()):
            if current_day < day and days_elapsed >= min_days:
                next_day = day
                break

        if next_day is None:
            return False

        template_key = f"fresh_lead_day_{next_day}"
        lock_key = f"camp_{lead.id}_fresh_day_{next_day}"
        req_id = f"camp_fresh_{lead.id}_{next_day}_{int(time.time())}"

        db = SessionLocal()
        try:
            has_failure, err_code = check_prior_permanent_provider_failure(db, lead)
            if has_failure:
                logger.info(
                    f"CAMPAIGN_SUPPRESSED_PROVIDER_FAILURE | lead_id={lead.id} | "
                    f"template={template_key} | error_code={err_code} | "
                    f"reason=prior_permanent_provider_rejection"
                )
                return False

            acquired = crud.acquire_job_lock(db, lock_key, ttl_seconds=600)
            if not acquired:
                return False

            enqueued, msg_reason = enqueue_pipeline_whatsapp_template(
                db=db,
                lead=lead,
                template_key=template_key,
                extra_data=lead.data if isinstance(lead.data, dict) else {},
                request_id=req_id,
                priority=4,
            )

            if enqueued:
                crud.update_lead_campaign_day(db, lead.id, day=next_day)
                logger.info(
                    f"[{req_id}] FRESH_LEAD_DRIP_QUEUED | lead_id={lead.id} | "
                    f"day={next_day} | template={template_key}"
                )
                return True
            else:
                crud.release_job_lock(db, lock_key)
                return False
        finally:
            db.close()

    async def _process_presentation_drip(self, lead: Lead) -> bool:
        """Evaluate Presentation Schedule sequence reminders (Day 2, Day 3, Day 4)."""
        eligible, reason = is_lead_eligible_for_automated_followup(lead)
        if not eligible:
            return False

        # Presentation follow-ups are tied to presentation scheduled date
        # Check if presentation date exists in lead data
        raw_data = lead.data if isinstance(lead.data, dict) else {}
        fields = raw_data.get("fields", {}) if isinstance(raw_data.get("fields"), dict) else {}
        pres_date_str = fields.get("presentation_date") or raw_data.get("presentation_date")

        # Fallback to status update time if exact presentation datetime not parsed
        status_time = lead.status_updated_at or lead.created_at or datetime.now(tz=timezone.utc)
        if status_time.tzinfo is None:
            status_time = status_time.replace(tzinfo=timezone.utc)
        now = datetime.now(tz=timezone.utc)
        days_in_stage = (now - status_time).days

        # Determine target presentation follow-up day
        # Day 2 follow-up (after 2 days in stage or 2 days prior)
        # Day 3 follow-up (after 3 days in stage or 24h prior)
        target_step: Optional[int] = None
        target_key: Optional[str] = None

        if days_in_stage >= 3:
            target_step = 3
            target_key = "presentation_schedule_day_3"
        elif days_in_stage >= 2:
            target_step = 2
            target_key = "presentation_schedule_day_2"

        if not target_step or not target_key:
            return False

        # Idempotency check: has this step already been sent?
        db = SessionLocal()
        try:
            config = PIPELINE_TEMPLATES.get(target_key, {})
            meta_tmpl = config.get("meta_template_name", target_key)
            existing = db.query(models.CommunicationEvent).filter(
                models.CommunicationEvent.lead_id == lead.id,
                or_(
                    models.CommunicationEvent.template_name == target_key,
                    models.CommunicationEvent.template_name == meta_tmpl,
                    models.CommunicationEvent.message_type == f"TEMPLATE_{target_key.upper()}",
                )
            ).first()
            if existing:
                return False

            # Check if this lead has any prior permanent provider failures (e.g. 131049 ecosystem rejection)
            has_failure, err_code = check_prior_permanent_provider_failure(db, lead)
            if has_failure:
                logger.info(
                    f"CAMPAIGN_SUPPRESSED_PROVIDER_FAILURE | lead_id={lead.id} | "
                    f"template={target_key} | error_code={err_code} | "
                    f"reason=prior_permanent_provider_rejection"
                )
                return False

            lock_key = f"camp_{lead.id}_pres_step_{target_step}"
            if not crud.acquire_job_lock(db, lock_key, ttl_seconds=600):
                return False

            req_id = f"camp_pres_{lead.id}_{target_step}_{int(time.time())}"
            enqueued, _ = enqueue_pipeline_whatsapp_template(
                db=db,
                lead=lead,
                template_key=target_key,
                extra_data=raw_data,
                request_id=req_id,
                priority=4,
            )
            return enqueued
        finally:
            db.close()

    async def _process_fee_pending_drip(self, lead: Lead) -> bool:
        """Evaluate Fee Pending follow-ups (Day 2: 2 weeks, Day 4: 4 weeks)."""
        eligible, reason = is_lead_eligible_for_automated_followup(lead)
        if not eligible:
            return False

        status_time = lead.status_updated_at or lead.created_at or datetime.now(tz=timezone.utc)
        if status_time.tzinfo is None:
            status_time = status_time.replace(tzinfo=timezone.utc)
        now = datetime.now(tz=timezone.utc)
        days_in_stage = (now - status_time).days

        target_step: Optional[int] = None
        target_key: Optional[str] = None

        if days_in_stage >= 28:
            target_step = 4
            target_key = "fee_pending_day_4"
        elif days_in_stage >= 14:
            target_step = 2
            target_key = "fee_pending_day_2"

        if not target_step or not target_key:
            return False

        db = SessionLocal()
        try:
            config = PIPELINE_TEMPLATES.get(target_key, {})
            meta_tmpl = config.get("meta_template_name", target_key)
            existing = db.query(models.CommunicationEvent).filter(
                models.CommunicationEvent.lead_id == lead.id,
                or_(
                    models.CommunicationEvent.template_name == target_key,
                    models.CommunicationEvent.template_name == meta_tmpl,
                    models.CommunicationEvent.message_type == f"TEMPLATE_{target_key.upper()}",
                )
            ).first()
            if existing:
                return False

            has_failure, err_code = check_prior_permanent_provider_failure(db, lead)
            if has_failure:
                logger.info(
                    f"CAMPAIGN_SUPPRESSED_PROVIDER_FAILURE | lead_id={lead.id} | "
                    f"template={target_key} | error_code={err_code} | "
                    f"reason=prior_permanent_provider_rejection"
                )
                return False

            lock_key = f"camp_{lead.id}_fee_step_{target_step}"
            if not crud.acquire_job_lock(db, lock_key, ttl_seconds=600):
                return False

            req_id = f"camp_fee_{lead.id}_{target_step}_{int(time.time())}"
            enqueued, _ = enqueue_pipeline_whatsapp_template(
                db=db,
                lead=lead,
                template_key=target_key,
                extra_data=lead.data if isinstance(lead.data, dict) else {},
                request_id=req_id,
                priority=4,
            )
            return enqueued
        finally:
            db.close()


_campaign_scheduler: Optional[CampaignScheduler] = None


def get_campaign_scheduler() -> CampaignScheduler:
    """Return the global CampaignScheduler singleton."""
    global _campaign_scheduler
    if _campaign_scheduler is None:
        _campaign_scheduler = CampaignScheduler()
    return _campaign_scheduler


def reconcile_failed_whatsapp_campaigns(
    db: Session,
    dry_run: bool = False,
    batch_size: int = 50,
) -> Dict[str, Any]:
    """
    Production Campaign Self-Healing & Reconciliation Engine.
    Scans for failed campaign events (132001, missing template_name, or param mismatches),
    preserves original failed events as immutable records, resolves canonical templates
    via MetaTemplateRegistry, and creates valid replacement events for eligible leads.
    """
    from app.services.meta_template_registry import MetaTemplateRegistry

    stats = {
        "total_scanned": 0,
        "failed_campaign_events_identified": 0,
        "repaired_original_template_names": 0,
        "replacement_events_created": 0,
        "skipped_ineligible": 0,
        "dry_run": dry_run,
        "details": [],
    }

    # Query all failed campaign template events
    failed_events = (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.delivery_status.in_(["FAILED", "DEAD_LETTER"]),
            or_(
                models.CommunicationEvent.provider_error_code == 132001,
                models.CommunicationEvent.message_type.like("TEMPLATE_%"),
                models.CommunicationEvent.message_type.like("CAMPAIGN_%"),
            ),
        )
        .order_by(models.CommunicationEvent.created_at.desc())
        .limit(batch_size)
        .all()
    )

    stats["total_scanned"] = len(failed_events)

    stage_from_msg_type = {
        "TEMPLATE_FRESH_LEAD_DAY_1": "fresh_lead_day_1",
        "TEMPLATE_FRESH_LEAD_DAY_2": "fresh_lead_day_2",
        "TEMPLATE_FRESH_LEAD_DAY_4": "fresh_lead_day_4",
        "TEMPLATE_PRESENTATION_SCHEDULE_DAY_1": "presentation_schedule_day_1",
        "TEMPLATE_PRESENTATION_SCHEDULE_DAY_2": "presentation_schedule_day_2",
        "TEMPLATE_PRESENTATION_SCHEDULE_DAY_3": "presentation_schedule_day_3",
        "TEMPLATE_PRESENTATION_DONE_DAY_4": "presentation_done_day_4",
        "TEMPLATE_FEE_PENDING_REMINDER": "fee_pending_reminder",
        "TEMPLATE_FEE_PENDING_DAY_2": "fee_pending_day_2",
        "TEMPLATE_FEE_PENDING_DAY_4": "fee_pending_day_4",
        "TEMPLATE_CALL_NOT_PICKED": "call_not_picked",
        "TEMPLATE_WON_ONBOARDING": "won_onboarding",
    }

    for ev in failed_events:
        stats["failed_campaign_events_identified"] += 1
        msg_t = ev.message_type or ""
        canonical_stage = stage_from_msg_type.get(msg_t.upper())

        if not canonical_stage:
            # Check by template_name
            spec = MetaTemplateRegistry.get_spec_by_meta_name(ev.template_name or "")
            if spec:
                canonical_stage = spec.stage

        if not canonical_stage:
            stats["skipped_ineligible"] += 1
            stats["details"].append({
                "event_id": ev.id,
                "lead_id": ev.lead_id,
                "action": "skipped_unknown_stage",
                "message_type": msg_t,
            })
            continue

        spec = MetaTemplateRegistry.get_spec_for_stage(canonical_stage)
        if not spec:
            stats["skipped_ineligible"] += 1
            continue

        # Backfill template_name on original failed record if it was None
        if not ev.template_name:
            if not dry_run:
                ev.template_name = spec.meta_template_name
                db.commit()
            stats["repaired_original_template_names"] += 1


        # Check lead eligibility and centralized WhatsApp consent
        lead = db.query(models.Lead).filter(models.Lead.id == ev.lead_id).first()
        if not lead or not lead.phone:
            stats["skipped_ineligible"] += 1
            continue

        from app.services.consent_service import evaluate_lead_consent
        consent_res = evaluate_lead_consent(db, lead, "whatsapp", lead_id=lead.id)
        if not consent_res.allowed or getattr(lead, "handoff_active", False):
            stats["skipped_ineligible"] += 1
            continue

        # Check for existing delivered or active replacement event
        existing_active = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.message_type == ev.message_type,
                models.CommunicationEvent.delivery_status.in_(["QUEUED", "SENT", "DELIVERED", "READ"]),
                models.CommunicationEvent.id != ev.id,
            )
            .first()
        )
        if existing_active:
            stats["skipped_ineligible"] += 1
            stats["details"].append({
                "event_id": ev.id,
                "lead_id": lead.id,
                "action": "skipped_active_replacement_exists",
                "active_event_id": existing_active.id,
            })
            continue

        # Check prior permanent failure (like 131026 unregistered phone)
        has_perm, perm_code = check_prior_permanent_provider_failure(db, lead)
        if has_perm and perm_code in (131026, 131030):
            stats["skipped_ineligible"] += 1
            stats["details"].append({
                "event_id": ev.id,
                "lead_id": lead.id,
                "action": "skipped_permanent_failure",
                "code": perm_code,
            })
            continue

        # Extract parameters and run preflight validation
        params = MetaTemplateRegistry.extract_parameters_for_stage(canonical_stage, lead)
        valid, reason = MetaTemplateRegistry.validate_preflight(
            template_name=spec.meta_template_name,
            language_code=spec.language,
            params=params,
            stage=canonical_stage,
            lead_id=lead.id,
        )

        if not valid:
            stats["skipped_ineligible"] += 1
            stats["details"].append({
                "event_id": ev.id,
                "lead_id": lead.id,
                "action": "preflight_failed",
                "reason": reason,
            })
            continue

        if not dry_run:
            req_id = f"reconcile_{canonical_stage}_{lead.id}_{int(time.time())}"
            enqueued, msg_reason = enqueue_pipeline_whatsapp_template(
                db=db,
                lead=lead,
                template_key=canonical_stage,
                extra_data=lead.data if isinstance(lead.data, dict) else {},
                request_id=req_id,
                priority=4,
                force_bypass_cutoff=True,
            )
            if enqueued:
                stats["replacement_events_created"] += 1
                stats["details"].append({
                    "original_event_id": ev.id,
                    "lead_id": lead.id,
                    "action": "replacement_enqueued",
                    "template": spec.meta_template_name,
                    "params": params,
                    "request_id": req_id,
                })
        else:
            stats["replacement_events_created"] += 1
            stats["details"].append({
                "original_event_id": ev.id,
                "lead_id": lead.id,
                "action": "dry_run_eligible",
                "template": spec.meta_template_name,
                "params": params,
            })

    return stats

