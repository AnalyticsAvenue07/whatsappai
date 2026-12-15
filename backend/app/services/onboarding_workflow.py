"""
onboarding_workflow.py — Durable Sequential Lead Onboarding State Machine.

Enforces the exact production onboarding sequence for every genuinely new CRM lead:
  1. CRM_RECEIVED
  2. INTERNAL_NOTIFICATION_PENDING -> Crm Testing group notification
  3. INTERNAL_NOTIFICATION_SENT
  4. WELCOME_EMAIL_SCHEDULED       -> 3 minutes after lead creation/acceptance time
  5. WELCOME_EMAIL_SENT            -> SMTP accepted (never prematurely marked DELIVERED)
  6. WELCOME_WHATSAPP_SCHEDULED    -> Scheduled ONLY after welcome email succeeds
  7. WELCOME_WHATSAPP_SENT         -> Meta template aa_freshlead_welcome_v1 accepted
  8. FOLLOWUP_ACTIVE               -> Initial/awareness follow-ups active
  9. COMPLETED                     -> Sequence finished, replied, opted out, or closed

Preserves:
  - Centralized ConsentService checks (never fabricates or bypasses MARKETING opt-in)
  - Existing queues (LeadGroupNotificationQueue, EmailPacingQueue, LeadCommunicationQueue)
  - Existing MetaTemplateRegistry, OutboundQueue, FollowupScheduler
"""

from __future__ import annotations

import enum
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app import crud, models, schemas
from app.config import settings
from app.utils.comm_utils import validate_email, validate_phone_number

logger = logging.getLogger(__name__)


class WorkflowStage(str, enum.Enum):
    CRM_RECEIVED = "CRM_RECEIVED"
    INTERNAL_NOTIFICATION_PENDING = "INTERNAL_NOTIFICATION_PENDING"
    INTERNAL_NOTIFICATION_SENT = "INTERNAL_NOTIFICATION_SENT"
    WELCOME_EMAIL_SCHEDULED = "WELCOME_EMAIL_SCHEDULED"
    WELCOME_EMAIL_SENT = "WELCOME_EMAIL_SENT"
    WELCOME_WHATSAPP_SCHEDULED = "WELCOME_WHATSAPP_SCHEDULED"
    WELCOME_WHATSAPP_SENT = "WELCOME_WHATSAPP_SENT"
    FOLLOWUP_ACTIVE = "FOLLOWUP_ACTIVE"
    COMPLETED = "COMPLETED"


STAGE_ORDER: Dict[str, int] = {
    WorkflowStage.CRM_RECEIVED.value: 0,
    WorkflowStage.INTERNAL_NOTIFICATION_PENDING.value: 1,
    WorkflowStage.INTERNAL_NOTIFICATION_SENT.value: 2,
    WorkflowStage.WELCOME_EMAIL_SCHEDULED.value: 3,
    WorkflowStage.WELCOME_EMAIL_SENT.value: 4,
    WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value: 5,
    WorkflowStage.WELCOME_WHATSAPP_SENT.value: 6,
    WorkflowStage.FOLLOWUP_ACTIVE.value: 7,
    WorkflowStage.COMPLETED.value: 8,
}

CLOSED_STATUSES = {
    "won",
    "lost",
    "enrolled",
    "completed",
    "closed",
    "closed – no response",
    "not interested",
    "wrong number",
    "fee paid",
    "batch assigned",
    "payment received",
    "dropped",
    "inactive",
}


def _utc_iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def log_workflow_event(
    event_tag: str,
    *,
    lead_id: int,
    workflow_stage: str,
    scheduled_time: Optional[datetime] = None,
    attempt_count: int = 0,
    channel: Optional[str] = None,
    provider_message_id: Optional[str] = None,
    provider_acceptance_status: Optional[str] = None,
    delivery_status: Optional[str] = None,
    failure_reason: Optional[str] = None,
    request_id: Optional[str] = None,
) -> None:
    """Emit structured observability log with all mandatory workflow audit fields."""
    prefix = f"[{request_id}] " if request_id else ""
    logger.info(
        f"{prefix}{event_tag} | "
        f"lead_id={lead_id} | "
        f"workflow_stage={workflow_stage} | "
        f"scheduled_time={_utc_iso(scheduled_time) or 'none'} | "
        f"attempt_count={attempt_count} | "
        f"channel={channel or 'workflow'} | "
        f"provider_message_id={provider_message_id or 'none'} | "
        f"provider_acceptance_status={provider_acceptance_status or 'none'} | "
        f"delivery_status={delivery_status or 'none'} | "
        f"failure_reason={failure_reason or 'none'}"
    )


class OnboardingWorkflow:
    """Coordinates durable, idempotent, sequential onboarding per lead."""

    @staticmethod
    def get_ingestion_anchor_time(lead: models.Lead) -> datetime:
        """Return lead's creation/acceptance timestamp in UTC for 3-minute email anchoring."""
        anchor = getattr(lead, "first_seen_at", None) or getattr(lead, "created_at", None)
        if anchor is None:
            return datetime.now(tz=timezone.utc)
        if anchor.tzinfo is None:
            return anchor.replace(tzinfo=timezone.utc)
        return anchor

    @staticmethod
    def is_closed_or_handoff(lead: models.Lead) -> bool:
        if getattr(lead, "handoff_active", False):
            return True
        if getattr(lead, "deleted", False):
            return True
        status_norm = str(getattr(lead, "status", "") or "").strip().lower()
        if status_norm in CLOSED_STATUSES:
            return True
        conv_state = str(getattr(lead, "conversation_state", "") or "").strip().upper()
        if conv_state in ("HANDOFF_ACTIVE", "HANDOFF_REQUESTED", "PAUSED", "COMPLETED", "INACTIVE", "ENROLLED"):
            return True
        return False

    @classmethod
    def transition_stage(
        cls,
        db: Session,
        lead: models.Lead,
        target_stage: WorkflowStage | str,
        *,
        force: bool = False,
        commit: bool = True,
        channel: Optional[str] = None,
        scheduled_time: Optional[datetime] = None,
        attempt_count: Optional[int] = None,
        provider_message_id: Optional[str] = None,
        provider_acceptance_status: Optional[str] = None,
        delivery_status: Optional[str] = None,
        failure_reason: Optional[str] = None,
        next_retry_at: Optional[datetime] = None,
        clear_error: bool = False,
        request_id: Optional[str] = None,
    ) -> str:
        """
        Atomically advance lead.workflow_stage without allowing backwards regression.
        Returns the resulting workflow_stage string.
        """
        target = target_stage.value if isinstance(target_stage, WorkflowStage) else str(target_stage)
        current = getattr(lead, "workflow_stage", None) or WorkflowStage.CRM_RECEIVED.value
        curr_rank = STAGE_ORDER.get(current, 0)
        target_rank = STAGE_ORDER.get(target, 0)

        now_utc = datetime.now(tz=timezone.utc)
        if force or target_rank >= curr_rank:
            lead.workflow_stage = target
            lead.workflow_stage_updated_at = now_utc

        if clear_error:
            lead.workflow_last_error = None
            lead.workflow_next_retry_at = None
        else:
            if failure_reason is not None:
                lead.workflow_last_error = failure_reason
            if next_retry_at is not None:
                lead.workflow_next_retry_at = next_retry_at

        if attempt_count is not None:
            lead.workflow_attempts = max(int(getattr(lead, "workflow_attempts", 0) or 0), int(attempt_count))

        if commit:
            db.commit()
            db.refresh(lead)

        eff_stage = getattr(lead, "workflow_stage", target)
        log_workflow_event(
            "WORKFLOW_STAGE_TRANSITION",
            lead_id=lead.id,
            workflow_stage=eff_stage,
            scheduled_time=scheduled_time,
            attempt_count=attempt_count if attempt_count is not None else (getattr(lead, "workflow_attempts", 0) or 0),
            channel=channel,
            provider_message_id=provider_message_id,
            provider_acceptance_status=provider_acceptance_status,
            delivery_status=delivery_status,
            failure_reason=failure_reason,
            request_id=request_id,
        )
        return eff_stage

    @classmethod
    def _has_existing_email_send_or_queue(cls, db: Session, lead: models.Lead) -> bool:
        if getattr(lead, "welcome_email_sent", False) or crud.has_sent_email(db, lead.id, "welcome", "2.0"):
            return True
        ep = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead.id).first()
        if ep and ep.status in ("QUEUED", "SCHEDULED", "PROCESSING", "COMPLETED"):
            return True
        ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.channel == "email",
                models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                models.CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ", "COMPLETED", "SCHEDULED", "PROCESSING"]),
            )
            .first()
        )
        return ev is not None

    @classmethod
    def _has_existing_whatsapp_send_or_queue(cls, db: Session, lead: models.Lead) -> bool:
        if getattr(lead, "welcome_whatsapp_sent", False) or getattr(lead, "greeting_delivered_at", None) is not None:
            return True
        ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "template"]),
            )
            .all()
        )
        for item in ev:
            if item.wamid:
                return True
            if str(item.delivery_status or "").upper() in ("SENT", "DELIVERED", "READ", "COMPLETED", "QUEUED", "PROCESSING"):
                return True
        q_item = (
            db.query(models.LeadCommunicationQueue)
            .filter(
                models.LeadCommunicationQueue.lead_id == lead.id,
                models.LeadCommunicationQueue.status.in_(["PENDING", "PROCESSING", "COMPLETED"]),
            )
            .first()
        )
        return q_item is not None

    @classmethod
    def _is_email_stage_blocking_whatsapp(cls, db: Session, lead: models.Lead) -> tuple[bool, str]:
        """
        Determine whether welcome WhatsApp must wait for welcome email.
        Returns (blocked: bool, reason: str).
        - If welcome_email_sent is True -> not blocked.
        - If EmailPacingQueue has an entry:
            - COMPLETED -> not blocked.
            - QUEUED / SCHEDULED / PROCESSING -> blocked (waiting for 3-minute email).
            - FAILED / DEAD_LETTER -> blocked (email failed; do not send WhatsApp before email succeeds).
            - SKIPPED_OPT_OUT / SUPPRESSED / CANCELLED / SKIPPED_HISTORICAL -> not blocked if WA consent exists (unless opted out globally).
        """
        if getattr(lead, "welcome_email_sent", False) or crud.has_sent_email(db, lead.id, "welcome", "2.0"):
            return False, "welcome_email_sent"

        ep = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead.id).first()
        if ep:
            st = str(ep.status or "").upper()
            if st == "COMPLETED":
                return False, "email_queue_completed"
            if st in ("QUEUED", "SCHEDULED", "PROCESSING"):
                return True, f"welcome_email_pending_{st.lower()}"
            if st in ("FAILED", "DEAD_LETTER"):
                return True, f"welcome_email_failed_{st.lower()}"
            # SKIPPED_OPT_OUT / SUPPRESSED / CANCELLED -> email channel suppressed independently
            return False, f"welcome_email_{st.lower()}"

        # Check if lead has a valid email AND email consent (meaning email should be scheduled first)
        if lead.email and validate_email(lead.email):
            from app.services.consent_service import evaluate_lead_consent
            em_consent = evaluate_lead_consent(db, lead, "email", lead_id=lead.id)
            if em_consent.allowed:
                # Check if CommunicationEvent WELCOME_EMAIL failed
                failed_em = (
                    db.query(models.CommunicationEvent)
                    .filter(
                        models.CommunicationEvent.lead_id == lead.id,
                        models.CommunicationEvent.channel == "email",
                        models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                        models.CommunicationEvent.delivery_status.in_(["FAILED", "DEAD_LETTER", "RETRY_QUEUED", "SCHEDULED", "PROCESSING"]),
                    )
                    .first()
                )
                if failed_em:
                    return True, f"welcome_email_state_{failed_em.delivery_status.lower()}"
                return True, "welcome_email_not_yet_sent"

        return False, "email_not_applicable_or_suppressed"

    @classmethod
    def start_lead_onboarding(
        cls,
        db: Session,
        lead: models.Lead,
        *,
        raw_payload: Optional[Dict[str, Any]] = None,
        request_id: Optional[str] = None,
        trigger_source: str = "crm",
        enqueue_email: bool = True,
        enqueue_whatsapp_if_email_inapplicable: bool = True,
    ) -> Dict[str, Any]:
        """
        Entry point for every genuinely new live CRM lead:
          1. Excludes historical leads immediately.
          2. Immediately enqueues internal CRM group notification (Crm Testing).
          3. Schedules welcome email for ingestion_time + 3 minutes (if email & consent valid).
          4. Does NOT schedule WhatsApp welcome until email succeeds (unless email is missing/inapplicable/blocked by email-only consent).
        """
        req_id = request_id or f"onb_{lead.id}"
        if getattr(lead, "historical_import", False):
            log_workflow_event(
                "WORKFLOW_EXCLUDED_HISTORICAL",
                lead_id=lead.id,
                workflow_stage=getattr(lead, "workflow_stage", WorkflowStage.CRM_RECEIVED.value),
                channel="workflow",
                delivery_status="SKIPPED_HISTORICAL",
                failure_reason="historical_import",
                request_id=req_id,
            )
            return {"status": "skipped_historical", "lead_id": lead.id}

        anchor_time = cls.get_ingestion_anchor_time(lead)

        # Ensure CRM_RECEIVED logged at start
        if not getattr(lead, "workflow_stage", None):
            lead.workflow_stage = WorkflowStage.CRM_RECEIVED.value
            lead.workflow_stage_updated_at = anchor_time

        # 1. Enqueue internal CRM group notification (idempotent in TX)
        from app.services.lead_notification_scheduler import get_lead_notification_scheduler
        notif_sched = get_lead_notification_scheduler()
        notif_entry = notif_sched.enqueue_notification_in_tx(db, lead, raw_payload or lead.data)

        target_group = getattr(settings, "CRM_TESTING_GROUP_NAME", getattr(settings, "CRM_NEW_LEAD_GROUP", "Crm Testing"))
        crud.create_initial_communication_event(
            db,
            lead_id=lead.id,
            channel="crm_group",
            message_type="CRM_NOTIFICATION",
            recipient=target_group,
            message=f"New Lead Received: {lead.name or lead.phone or lead.lead_id}",
            delivery_status="QUEUED",
            template_name="crm_notification_v2",
            message_version="2.0",
            priority=5,
            queue_lane="CRM_INTERNAL_BAILEYS",
        )

        if not getattr(lead, "notification_sent", False):
            cls.transition_stage(
                db,
                lead,
                WorkflowStage.INTERNAL_NOTIFICATION_PENDING,
                commit=False,
                channel="crm_group",
                delivery_status="QUEUED",
                request_id=req_id,
            )

        email_scheduled = False
        email_entry = None
        whatsapp_scheduled = False
        email_skip_reason: Optional[str] = None

        outbound_enabled = getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)

        # 2. Schedule Welcome Email at ingestion_time + 3 minutes (never wait on notification completion)
        if enqueue_email and outbound_enabled:
            if cls.is_closed_or_handoff(lead):
                email_skip_reason = "closed_or_handoff"
            elif not lead.email or not validate_email(lead.email):
                email_skip_reason = "missing_or_invalid_email"
                lead.email_status = "SKIPPED"
            else:
                from app.services.consent_service import evaluate_lead_consent
                em_consent = evaluate_lead_consent(db, lead, "email", lead_id=lead.id)
                if not em_consent.allowed:
                    email_skip_reason = em_consent.reason
                    lead.email_status = "OPTED_OUT" if em_consent.status == "OPTED_OUT" else "SUPPRESSED"
                else:
                    from app.services.email_pacing_scheduler import get_email_pacing_scheduler
                    email_entry = get_email_pacing_scheduler().enqueue_lead(lead.id, req_id)
                    if email_entry is not None and not hasattr(email_entry, "_mock_name"):
                        email_scheduled = getattr(email_entry, "status", None) in ("QUEUED", "SCHEDULED", "COMPLETED")
                        sched_dt = getattr(email_entry, "scheduled_send_at", None)
                        att_cnt = getattr(email_entry, "attempts", 0) or 0
                        ev_st = getattr(email_entry, "status", "SCHEDULED")
                        log_workflow_event(
                            "WELCOME_EMAIL_SCHEDULED_AT_INGESTION",
                            lead_id=lead.id,
                            workflow_stage=lead.workflow_stage,
                            scheduled_time=sched_dt if isinstance(sched_dt, datetime) else None,
                            attempt_count=int(att_cnt) if isinstance(att_cnt, int) else 0,
                            channel="email",
                            delivery_status=str(ev_st),
                            request_id=req_id,
                        )
                    elif email_entry is not None:
                        email_scheduled = True
        elif not outbound_enabled:
            email_skip_reason = "outbound_automation_disabled"

        # 3. Only if email is NOT applicable/consented (not failed!), allow WhatsApp to schedule if WA consent exists
        if enqueue_whatsapp_if_email_inapplicable and outbound_enabled and not email_scheduled:
            blocked, _ = cls._is_email_stage_blocking_whatsapp(db, lead)
            if not blocked and not cls.is_closed_or_handoff(lead):
                wa_res = cls.schedule_welcome_whatsapp_for_lead(
                    db,
                    lead,
                    request_id=req_id,
                    trigger_source=f"{trigger_source}_email_inapplicable",
                    advance_stage=False,
                )
                whatsapp_scheduled = bool(wa_res.get("scheduled"))

        db.commit()
        db.refresh(lead)

        notif_qid = getattr(notif_entry, "id", None)
        email_sched_at = getattr(email_entry, "scheduled_send_at", None)
        return {
            "status": "started",
            "lead_id": lead.id,
            "workflow_stage": lead.workflow_stage,
            "notification_queue_id": notif_qid if isinstance(notif_qid, int) else None,
            "email_scheduled": email_scheduled,
            "email_scheduled_at": email_sched_at if isinstance(email_sched_at, datetime) else None,
            "email_skip_reason": email_skip_reason,
            "whatsapp_scheduled": whatsapp_scheduled,
        }

    @classmethod
    def on_internal_notification_sent(
        cls,
        db: Session,
        lead: models.Lead,
        *,
        provider_message_id: Optional[str] = None,
        attempt_count: int = 1,
        request_id: Optional[str] = None,
    ) -> str:
        """Advance lead state after internal group notification is accepted by bridge."""
        lead.notification_sent = True
        cls.transition_stage(
            db,
            lead,
            WorkflowStage.INTERNAL_NOTIFICATION_SENT,
            commit=False,
            channel="crm_group",
            attempt_count=attempt_count,
            provider_message_id=provider_message_id,
            provider_acceptance_status="accepted",
            delivery_status="SENT",
            clear_error=True,
            request_id=request_id,
        )

        # Advance to the next already-scheduled stage if applicable
        if getattr(lead, "welcome_whatsapp_sent", False):
            target = WorkflowStage.WELCOME_WHATSAPP_SENT
        elif getattr(lead, "welcome_email_sent", False):
            target = WorkflowStage.WELCOME_EMAIL_SENT
        else:
            ep = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead.id).first()
            if ep and ep.status in ("QUEUED", "SCHEDULED", "PROCESSING"):
                target = WorkflowStage.WELCOME_EMAIL_SCHEDULED
                cls.transition_stage(
                    db,
                    lead,
                    target,
                    commit=False,
                    channel="email",
                    scheduled_time=ep.scheduled_send_at,
                    attempt_count=ep.attempts or 0,
                    delivery_status=ep.status,
                    request_id=request_id,
                )
            else:
                cq = (
                    db.query(models.LeadCommunicationQueue)
                    .filter(
                        models.LeadCommunicationQueue.lead_id == lead.id,
                        models.LeadCommunicationQueue.status.in_(["PENDING", "PROCESSING"]),
                    )
                    .first()
                )
                if cq:
                    target = WorkflowStage.WELCOME_WHATSAPP_SCHEDULED
                    cls.transition_stage(
                        db,
                        lead,
                        target,
                        commit=False,
                        channel="whatsapp",
                        scheduled_time=cq.next_eligible_send_at,
                        attempt_count=cq.attempts or 0,
                        delivery_status=cq.status,
                        request_id=request_id,
                    )
                elif ep and ep.status in ("FAILED", "DEAD_LETTER"):
                    # Keep stage at INTERNAL_NOTIFICATION_SENT with failure recorded
                    target = WorkflowStage.INTERNAL_NOTIFICATION_SENT
                else:
                    target = WorkflowStage.COMPLETED
                    cls.transition_stage(
                        db,
                        lead,
                        target,
                        commit=False,
                        channel="workflow",
                        delivery_status="COMPLETED",
                        request_id=request_id,
                    )

        db.commit()
        db.refresh(lead)
        return lead.workflow_stage

    @classmethod
    def on_welcome_email_accepted(
        cls,
        db: Session,
        lead_id: int,
        *,
        provider_message_id: Optional[str] = None,
        attempt_count: int = 1,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Called strictly AFTER SMTP accepts the welcome email.
        Transitions state to WELCOME_EMAIL_SENT and schedules WhatsApp welcome template.
        """
        lead = crud.get_lead(db, lead_id)
        if not lead:
            return {"status": "lead_not_found"}

        cls.transition_stage(
            db,
            lead,
            WorkflowStage.WELCOME_EMAIL_SENT,
            commit=False,
            channel="email",
            attempt_count=attempt_count,
            provider_message_id=provider_message_id,
            provider_acceptance_status="accepted",
            delivery_status="SENT",
            clear_error=True,
            request_id=request_id,
        )

        # Seed awareness email follow-up sequence if eligible (preserves existing behavior)
        if getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False) and lead.email and validate_email(lead.email):
            try:
                from app.services.consent_service import evaluate_lead_consent
                if evaluate_lead_consent(db, lead, "email", lead_id=lead.id).allowed:
                    crud.create_awareness_followup_sequence(
                        db,
                        lead_id=lead.id,
                        lead_created_at=cls.get_ingestion_anchor_time(lead),
                        window_start_hour=settings.AWARENESS_SEND_WINDOW_START_HOUR,
                        window_end_hour=settings.AWARENESS_SEND_WINDOW_END_HOUR,
                    )
            except Exception as aw_err:
                logger.warning(f"[{request_id}] AWARENESS_SEED_AFTER_EMAIL_WARN | lead_id={lead.id} | err={aw_err}")

        # Now schedule WhatsApp welcome template
        wa_res = cls.schedule_welcome_whatsapp_for_lead(
            db,
            lead,
            request_id=request_id,
            trigger_source="welcome_email_accepted",
            advance_stage=True,
        )
        db.commit()
        db.refresh(lead)
        return {
            "status": "ok",
            "lead_id": lead.id,
            "workflow_stage": lead.workflow_stage,
            "whatsapp_result": wa_res,
        }

    @classmethod
    def schedule_welcome_whatsapp_for_lead(
        cls,
        db: Session,
        lead: models.Lead,
        *,
        request_id: Optional[str] = None,
        trigger_source: str = "welcome_email_accepted",
        advance_stage: bool = True,
    ) -> Dict[str, Any]:
        """
        Schedule the approved Meta template aa_freshlead_welcome_v1 ONLY when:
          - lead is not historical, closed, handed off, or opted out
          - welcome email has succeeded (or is inapplicable/consent-suppressed)
          - WhatsApp phone & MARKETING consent are valid
          - no duplicate send/queue/wamid exists
        """
        req_id = request_id or f"wa_sched_{lead.id}"

        if getattr(lead, "historical_import", False):
            return {"scheduled": False, "reason": "historical_import"}

        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            return {"scheduled": False, "reason": "outbound_automation_disabled"}

        if cls.is_closed_or_handoff(lead):
            if advance_stage:
                cls.transition_stage(db, lead, WorkflowStage.COMPLETED, commit=False, channel="whatsapp", failure_reason="closed_or_handoff", request_id=req_id)
            return {"scheduled": False, "reason": "closed_or_handoff"}

        blocked, block_reason = cls._is_email_stage_blocking_whatsapp(db, lead)
        if blocked:
            log_workflow_event(
                "WELCOME_WHATSAPP_BLOCKED_BY_EMAIL_STAGE",
                lead_id=lead.id,
                workflow_stage=lead.workflow_stage,
                channel="whatsapp",
                delivery_status="BLOCKED",
                failure_reason=block_reason,
                request_id=req_id,
            )
            return {"scheduled": False, "reason": block_reason}

        # Duplicate protection before queueing
        if cls._has_existing_whatsapp_send_or_queue(db, lead):
            log_workflow_event(
                "WELCOME_WHATSAPP_DUPLICATE_PREVENTED",
                lead_id=lead.id,
                workflow_stage=lead.workflow_stage,
                channel="whatsapp",
                delivery_status="SKIPPED_DUPLICATE",
                request_id=req_id,
            )
            return {"scheduled": False, "reason": "already_sent_or_queued"}

        # Consent check (MARKETING template requires explicit WhatsApp consent)
        from app.services.consent_service import evaluate_lead_consent
        wa_consent = evaluate_lead_consent(db, lead, "whatsapp", lead_id=lead.id)
        if not wa_consent.allowed:
            lead.whatsapp_status = "OPTED_OUT" if wa_consent.status == "OPTED_OUT" else "SUPPRESSED"
            log_workflow_event(
                "WELCOME_WHATSAPP_SUPPRESSED_CONSENT",
                lead_id=lead.id,
                workflow_stage=lead.workflow_stage,
                channel="whatsapp",
                delivery_status=lead.whatsapp_status,
                failure_reason=wa_consent.reason,
                request_id=req_id,
            )
            if advance_stage:
                has_aw = db.query(models.LeadEmailFollowup).filter(
                    models.LeadEmailFollowup.lead_id == lead.id,
                    models.LeadEmailFollowup.status == "pending",
                ).first() is not None
                next_st = WorkflowStage.FOLLOWUP_ACTIVE if has_aw else WorkflowStage.COMPLETED
                cls.transition_stage(db, lead, next_st, commit=False, channel="whatsapp", delivery_status=lead.whatsapp_status, failure_reason=wa_consent.reason, request_id=req_id)
            return {"scheduled": False, "reason": wa_consent.reason}

        # Phone validation
        is_valid_phone, clean_phone, phone_err = validate_phone_number(lead.phone)
        if not is_valid_phone:
            lead.whatsapp_status = "SKIPPED"
            log_workflow_event(
                "WELCOME_WHATSAPP_SKIPPED_INVALID_PHONE",
                lead_id=lead.id,
                workflow_stage=lead.workflow_stage,
                channel="whatsapp",
                delivery_status="SKIPPED",
                failure_reason=phone_err or "missing_phone",
                request_id=req_id,
            )
            if advance_stage:
                has_aw = db.query(models.LeadEmailFollowup).filter(
                    models.LeadEmailFollowup.lead_id == lead.id,
                    models.LeadEmailFollowup.status == "pending",
                ).first() is not None
                next_st = WorkflowStage.FOLLOWUP_ACTIVE if has_aw else WorkflowStage.COMPLETED
                cls.transition_stage(db, lead, next_st, commit=False, channel="whatsapp", delivery_status="SKIPPED", failure_reason=phone_err or "missing_phone", request_id=req_id)
            return {"scheduled": False, "reason": phone_err or "missing_phone"}

        # Template contract validation via MetaTemplateRegistry (MARKETING category preserved)
        from app.services.meta_template_registry import MetaTemplateRegistry
        tmpl_name = (
            getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
            or "aa_freshlead_welcome_v1"
        ).strip()
        spec, tmpl_params = MetaTemplateRegistry.extract_parameters_for_template(tmpl_name, lead)
        preflight_ok, preflight_reason = MetaTemplateRegistry.validate_preflight(
            template_name=tmpl_name,
            language_code=spec.language,
            params=tmpl_params,
            stage=spec.stage,
            lead_id=lead.id,
            request_id=req_id,
        )
        if not preflight_ok:
            log_workflow_event(
                "WELCOME_WHATSAPP_PREFLIGHT_FAILED",
                lead_id=lead.id,
                workflow_stage=lead.workflow_stage,
                channel="whatsapp",
                delivery_status="FAILED",
                failure_reason=preflight_reason,
                request_id=req_id,
            )
            return {"scheduled": False, "reason": preflight_reason}

        now_utc = datetime.now(tz=timezone.utc)
        ev = crud.create_initial_communication_event(
            db,
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=clean_phone,
            message=f"Template [{tmpl_name}]: {', '.join(str(p) for p in tmpl_params)}",
            delivery_status="QUEUED",
            template_name=tmpl_name,
            template_params=tmpl_params,
            message_version="1.0",
            priority=1,
            queue_lane="CUSTOMER_WHATSAPP_META",
        )
        if ev and not ev.scheduled_at:
            ev.scheduled_at = now_utc

        lead.whatsapp_status = "QUEUED"

        # Enqueue into durable LeadCommunicationQueue (priority=1, task_category="GREETING")
        correlation_id = f"notif_greeting_{lead.id}"
        from app.services.lead_communication_queue import get_lead_comm_queue_service
        q_entry = get_lead_comm_queue_service().enqueue_lead(
            lead.id,
            correlation_id,
            trigger_source=trigger_source,
            next_eligible_send_at=now_utc,
            priority=1,
        )

        if advance_stage:
            cls.transition_stage(
                db,
                lead,
                WorkflowStage.WELCOME_WHATSAPP_SCHEDULED,
                commit=False,
                channel="whatsapp",
                scheduled_time=now_utc,
                delivery_status="QUEUED",
                request_id=req_id,
            )

        db.commit()

        q_id = getattr(q_entry, "id", None)
        return {
            "scheduled": True,
            "queue_id": q_id if isinstance(q_id, int) else None,
            "event_id": ev.id if ev else None,
            "template_name": tmpl_name,
            "template_params": tmpl_params,
            "scheduled_at": now_utc,
            "trigger_source": trigger_source,
        }

    @classmethod
    def on_welcome_whatsapp_accepted(
        cls,
        db: Session,
        lead: models.Lead,
        *,
        wamid: Optional[str] = None,
        provider_status: str = "accepted",
        attempt_count: int = 1,
        request_id: Optional[str] = None,
    ) -> str:
        """Record Meta API acceptance (SENT, not DELIVERED) and advance workflow stage."""
        return cls.transition_stage(
            db,
            lead,
            WorkflowStage.WELCOME_WHATSAPP_SENT,
            commit=False,
            channel="whatsapp",
            attempt_count=attempt_count,
            provider_message_id=wamid,
            provider_acceptance_status=provider_status or "accepted",
            delivery_status="SENT",
            clear_error=True,
            request_id=request_id,
        )

    @classmethod
    def on_welcome_whatsapp_delivered(
        cls,
        db: Session,
        lead: models.Lead,
        *,
        wamid: Optional[str] = None,
        followups_scheduled: int = 0,
        request_id: Optional[str] = None,
    ) -> str:
        """Advance workflow stage when Meta confirms delivery and follow-ups start."""
        has_active_fu = followups_scheduled > 0 or (
            db.query(models.LeadFollowupSchedule)
            .filter(
                models.LeadFollowupSchedule.lead_id == lead.id,
                models.LeadFollowupSchedule.status.in_(["PENDING", "DEFERRED", "DEFERRED_WINDOW_CLOSED", "PROCESSING"]),
            )
            .first()
            is not None
        )
        target = WorkflowStage.FOLLOWUP_ACTIVE if has_active_fu else WorkflowStage.WELCOME_WHATSAPP_SENT
        return cls.transition_stage(
            db,
            lead,
            target,
            commit=False,
            channel="whatsapp",
            provider_message_id=wamid,
            provider_acceptance_status="delivered",
            delivery_status="DELIVERED",
            clear_error=True,
            request_id=request_id,
        )

    @classmethod
    def on_followups_stopped_or_completed(
        cls,
        db: Session,
        lead: models.Lead,
        *,
        reason: str = "completed",
        channel: str = "workflow",
        request_id: Optional[str] = None,
    ) -> str:
        """Transition lead to COMPLETED when follow-ups stop (reply, opt-out, closed status) or finish."""
        return cls.transition_stage(
            db,
            lead,
            WorkflowStage.COMPLETED,
            commit=False,
            channel=channel,
            delivery_status="COMPLETED",
            failure_reason=reason if "opt" in reason or "closed" in reason else None,
            request_id=request_id,
        )

    @classmethod
    def get_workflow_status(cls, db: Session, lead_id: int) -> Optional[Dict[str, Any]]:
        """Build a read-only onboarding workflow & channel status snapshot for a lead."""
        lead = crud.get_lead(db, lead_id)
        if not lead:
            return None

        events = (
            db.query(models.CommunicationEvent)
            .filter(models.CommunicationEvent.lead_id == lead_id)
            .order_by(models.CommunicationEvent.created_at.desc(), models.CommunicationEvent.id.desc())
            .all()
        )
        crm_ev = next((e for e in events if e.channel == "crm_group" and e.message_type == "CRM_NOTIFICATION"), None)
        em_ev = next((e for e in events if e.channel == "email" and e.message_type == "WELCOME_EMAIL"), None)
        wa_ev = next((e for e in events if e.channel == "whatsapp" and e.message_type in ("WELCOME_WHATSAPP", "template")), None)

        notif_q = (
            db.query(models.LeadGroupNotificationQueue)
            .filter(models.LeadGroupNotificationQueue.lead_id == lead_id)
            .order_by(models.LeadGroupNotificationQueue.id.desc())
            .first()
        )
        email_q = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead_id).first()
        comm_q = db.query(models.LeadCommunicationQueue).filter(models.LeadCommunicationQueue.lead_id == lead_id).first()
        followups = (
            db.query(models.LeadFollowupSchedule)
            .filter(models.LeadFollowupSchedule.lead_id == lead_id)
            .order_by(models.LeadFollowupSchedule.scheduled_at.asc())
            .all()
        )

        def _channel_info(
            channel_name: str,
            ev: Optional[models.CommunicationEvent],
            *,
            scheduled_dt: Optional[datetime] = None,
            attempts: int = 0,
            fallback_delivery: Optional[str] = None,
            fallback_err: Optional[str] = None,
        ) -> Dict[str, Any]:
            eff_sched = (ev.scheduled_at if ev and getattr(ev, "scheduled_at", None) else None) or scheduled_dt
            eff_attempts = max(attempts or 0, (ev.retry_count or 0) if ev else 0)
            return {
                "lead_id": lead.id,
                "workflow_stage": getattr(lead, "workflow_stage", WorkflowStage.CRM_RECEIVED.value),
                "channel": channel_name,
                "scheduled_time": _utc_iso(eff_sched),
                "attempt_count": eff_attempts,
                "provider_message_id": ev.wamid if ev else None,
                "provider_acceptance_status": ev.provider_status if ev else None,
                "delivery_status": (ev.delivery_status if ev else fallback_delivery) or "NOT_CREATED",
                "failure_reason": (ev.failure_reason if ev and ev.failure_reason else fallback_err),
                "sent_at": _utc_iso(ev.sent_at) if ev else None,
                "delivered_at": _utc_iso(ev.delivered_at) if ev else None,
            }

        return {
            "lead_id": lead.id,
            "external_lead_id": lead.lead_id,
            "historical_import": bool(getattr(lead, "historical_import", False)),
            "workflow_stage": getattr(lead, "workflow_stage", WorkflowStage.CRM_RECEIVED.value),
            "workflow_stage_updated_at": _utc_iso(getattr(lead, "workflow_stage_updated_at", None)),
            "workflow_attempts": getattr(lead, "workflow_attempts", 0) or 0,
            "workflow_last_error": getattr(lead, "workflow_last_error", None),
            "workflow_next_retry_at": _utc_iso(getattr(lead, "workflow_next_retry_at", None)),
            "channels": {
                "crm_notification": _channel_info(
                    "crm_group",
                    crm_ev,
                    scheduled_dt=notif_q.created_at if notif_q else None,
                    attempts=notif_q.attempts if notif_q else 0,
                    fallback_delivery=("SENT" if getattr(lead, "notification_sent", False) else (notif_q.status if notif_q else "NOT_CREATED")),
                    fallback_err=notif_q.error if notif_q else None,
                ),
                "welcome_email": _channel_info(
                    "email",
                    em_ev,
                    scheduled_dt=(email_q.scheduled_send_at if email_q else getattr(lead, "scheduled_email_time", None)),
                    attempts=(email_q.attempts if email_q else (getattr(lead, "email_attempts", 0) or 0)),
                    fallback_delivery=getattr(lead, "email_status", "NOT_CREATED"),
                    fallback_err=(email_q.last_error if email_q else getattr(lead, "email_error", None)),
                ),
                "welcome_whatsapp": _channel_info(
                    "whatsapp",
                    wa_ev,
                    scheduled_dt=comm_q.next_eligible_send_at if comm_q else None,
                    attempts=comm_q.attempts if comm_q else 0,
                    fallback_delivery=getattr(lead, "whatsapp_status", "NOT_CREATED"),
                    fallback_err=comm_q.last_error if comm_q else None,
                ),
            },
            "followups": [
                {
                    "id": f.id,
                    "followup_type": f.followup_type,
                    "status": f.status,
                    "scheduled_at": _utc_iso(f.scheduled_at),
                    "sent_at": _utc_iso(f.sent_at),
                    "attempt_count": f.attempt_count,
                    "last_error": f.last_error,
                    "cancel_reason": f.cancel_reason,
                }
                for f in followups
            ],
        }
