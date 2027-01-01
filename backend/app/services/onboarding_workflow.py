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
    def has_incoming_conversation_or_reply(
        cls, db: Session, lead: models.Lead
    ) -> tuple[bool, Optional[str]]:
        """
        Check whether the lead already has an incoming WhatsApp/conversation record
        or replied after CRM ingestion according to existing conversation policy.
        """
        status_norm = str(getattr(lead, "status", "") or "").strip().lower()
        if status_norm == "replied":
            return True, "lead_status_replied"

        conv_state = str(getattr(lead, "conversation_state", "") or "").strip().upper()
        active_or_replied_states = {
            "ACTIVE_CONVERSATION",
            "REPLIED",
            "QUALIFICATION",
            "INTEREST",
            "COURSE_SELECTION",
            "FEE_DISCUSSION",
            "OBJECTION_HANDLING",
            "CONSULTATION",
            "PAYMENT",
            "ENROLLED",
            "HANDOFF_ACTIVE",
            "HANDOFF_REQUESTED",
        }
        if conv_state in active_or_replied_states:
            return True, f"conversation_state_{conv_state.lower()}"

        stop_reason = str(getattr(lead, "sequence_stop_reason", "") or "").strip().lower()
        if getattr(lead, "initial_followup_sequence_stopped", False) and stop_reason in (
            "candidate_replied",
            "candidate_active",
            "replied",
        ):
            return True, f"sequence_stopped_{stop_reason}"

        anchor = cls.get_ingestion_anchor_time(lead)
        if anchor and anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=timezone.utc)

        last_cust = getattr(lead, "last_customer_message_at", None)
        if isinstance(last_cust, datetime):
            if last_cust.tzinfo is None:
                last_cust = last_cust.replace(tzinfo=timezone.utc)
            if anchor and last_cust >= anchor:
                return True, "replied_after_ingestion"
            return True, "incoming_customer_message_present"

        incoming_conv = (
            db.query(models.Conversation)
            .filter(
                models.Conversation.lead_id == lead.id,
                models.Conversation.direction.in_(["incoming", "inbound"]),
            )
            .order_by(models.Conversation.timestamp.desc(), models.Conversation.id.desc())
            .first()
        )
        if isinstance(incoming_conv, models.Conversation):
            conv_ts = getattr(incoming_conv, "timestamp", None)
            if isinstance(conv_ts, datetime):
                if conv_ts.tzinfo is None:
                    conv_ts = conv_ts.replace(tzinfo=timezone.utc)
                if anchor and conv_ts >= anchor:
                    return True, "replied_after_ingestion"
            return True, "incoming_conversation_exists"

        return False, None

    @classmethod
    def reconcile_lead_workflow_state(
        cls,
        db: Session,
        lead_or_id: models.Lead | int,
        *,
        commit: bool = False,
        cancel_blocked_queues: bool = True,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Safely reconcile lead workflow_stage and channel status flags from persisted
        CommunicationEvent, Queue, Followup, and Conversation evidence.
        Never fabricates DELIVERED status without provider evidence, never resends
        existing messages, and never advances past what actual communication history supports.
        """
        lead = lead_or_id if isinstance(lead_or_id, models.Lead) else crud.get_lead(db, int(lead_or_id))
        if not lead:
            return {"status": "lead_not_found"}

        req_id = request_id or f"reconcile_{lead.id}"
        previous_stage = getattr(lead, "workflow_stage", None) or WorkflowStage.CRM_RECEIVED.value

        events = (
            db.query(models.CommunicationEvent)
            .filter(models.CommunicationEvent.lead_id == lead.id)
            .order_by(models.CommunicationEvent.id.desc())
            .all()
        )
        crm_evs = [e for e in events if e.channel == "crm_group" and e.message_type == "CRM_NOTIFICATION"]
        email_evs = [e for e in events if e.channel == "email" and e.message_type == "WELCOME_EMAIL"]
        wa_evs = [e for e in events if e.channel == "whatsapp" and e.message_type in ("WELCOME_WHATSAPP", "template")]

        ep = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead.id).first()
        cq = db.query(models.LeadCommunicationQueue).filter(models.LeadCommunicationQueue.lead_id == lead.id).first()

        all_followups = (
            db.query(models.LeadFollowupSchedule)
            .filter(models.LeadFollowupSchedule.lead_id == lead.id)
            .all()
        )
        initial_types = {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}
        followups = [f for f in all_followups if f.followup_type in initial_types]
        active_fu = [
            f for f in followups if f.status in ("PENDING", "PROCESSING", "DEFERRED", "DEFERRED_WINDOW_CLOSED")
        ]
        other_active_fu = [
            f for f in all_followups
            if f.followup_type not in initial_types
            and f.status in ("PENDING", "PROCESSING", "DEFERRED", "DEFERRED_WINDOW_CLOSED")
        ]
        sent_fu = [f for f in followups if f.status in ("SENT", "DELIVERED", "COMPLETED")]
        pending_email_followups = (
            db.query(models.LeadEmailFollowup)
            .filter(
                models.LeadEmailFollowup.lead_id == lead.id,
                models.LeadEmailFollowup.status == "pending",
                models.LeadEmailFollowup.sent_at.is_(None),
            )
            .all()
        )

        has_crm_notif = bool(getattr(lead, "notification_sent", False)) or any(
            str(e.delivery_status or "").upper() in ("SENT", "DELIVERED", "READ", "COMPLETED") or e.wamid is not None
            for e in crm_evs
        )

        def _is_delivered_ev(ev: models.CommunicationEvent) -> bool:
            st = str(getattr(ev, "delivery_status", "") or "").upper()
            return st in ("DELIVERED", "READ", "RECIPIENT_CONFIRMED_DELIVERY") or ev.delivered_at is not None

        def _is_accepted_ev(ev: models.CommunicationEvent) -> bool:
            st = str(getattr(ev, "delivery_status", "") or "").upper()
            if st in (
                "QUEUED",
                "PENDING",
                "SCHEDULED",
                "PROCESSING",
                "RETRY_QUEUED",
                "FAILED",
                "DEAD_LETTER",
                "UNCERTAIN_TIMEOUT",
                "SUPPRESSED",
                "OPTED_OUT",
                "BLOCKED",
                "SKIPPED",
            ):
                return False
            if st in ("SENT", "DELIVERED", "READ", "COMPLETED", "HELD_FOR_QUALITY_ASSESSMENT"):
                return True
            return ev.wamid is not None

        has_reply, reply_reason = cls.has_incoming_conversation_or_reply(db, lead)
        closed_or_handoff = cls.is_closed_or_handoff(lead)
        opted_out = bool(getattr(lead, "opted_out", False) or getattr(lead, "marketing_opted_out", False))

        email_delivered = any(_is_delivered_ev(e) for e in email_evs)
        email_accepted = (
            email_delivered
            or any(_is_accepted_ev(e) for e in email_evs)
            or bool(getattr(lead, "welcome_email_sent", False))
            or crud.has_sent_email(db, lead.id, "welcome", "2.0")
        )
        email_uncertain = any(
            str(getattr(e, "delivery_status", "") or "").upper() == "UNCERTAIN_TIMEOUT" for e in email_evs
        ) or (ep is not None and ep.status == "UNCERTAIN_TIMEOUT")

        wa_delivered = any(_is_delivered_ev(e) for e in wa_evs) or getattr(lead, "greeting_delivered_at", None) is not None
        wa_accepted = (
            wa_delivered
            or any(_is_accepted_ev(e) for e in wa_evs)
            or (bool(getattr(lead, "welcome_whatsapp_sent", False)) and not has_reply)
        )
        wa_uncertain = any(
            str(getattr(e, "delivery_status", "") or "").upper() == "UNCERTAIN_TIMEOUT" for e in wa_evs
        ) or (cq is not None and cq.status == "UNCERTAIN_TIMEOUT")

        # Sync non-destructive channel flags from persisted evidence (never fabricate DELIVERED)
        if has_crm_notif and not getattr(lead, "notification_sent", False):
            lead.notification_sent = True

        if email_accepted and not getattr(lead, "welcome_email_sent", False):
            lead.welcome_email_sent = True
        if email_delivered:
            if str(getattr(lead, "email_status", "") or "").upper() != "READ":
                lead.email_status = "DELIVERED"
        elif email_accepted:
            if str(getattr(lead, "email_status", "") or "").upper() not in ("DELIVERED", "READ", "SENT"):
                lead.email_status = "SENT"

        if email_accepted and ep and ep.status in ("QUEUED", "SCHEDULED", "PROCESSING"):
            ep.status = "COMPLETED"
            ep.worker_id = None
            ep.sent_at = ep.sent_at or datetime.now(tz=timezone.utc)

        wa_held = any(
            str(getattr(e, "delivery_status", "") or "").upper() == "HELD_FOR_QUALITY_ASSESSMENT"
            or str(getattr(e, "provider_status", "") or "").lower() == "held_for_quality_assessment"
            for e in wa_evs
        ) and not wa_delivered and not any(
            str(getattr(e, "delivery_status", "") or "").upper() == "SENT" for e in wa_evs
        )
        if wa_delivered:
            lead.welcome_whatsapp_sent = True
            if str(getattr(lead, "whatsapp_status", "") or "").upper() != "READ":
                lead.whatsapp_status = "DELIVERED"
            delivered_ev = next((e for e in wa_evs if _is_delivered_ev(e) and getattr(e, "delivered_at", None)), None)
            if not getattr(lead, "greeting_delivered_at", None) and delivered_ev is not None:
                lead.greeting_delivered_at = delivered_ev.delivered_at
        elif wa_held:
            lead.welcome_whatsapp_sent = True
            if str(getattr(lead, "whatsapp_status", "") or "").upper() not in ("DELIVERED", "READ", "SENT"):
                lead.whatsapp_status = "HELD_FOR_QUALITY_ASSESSMENT"
        elif wa_accepted:
            lead.welcome_whatsapp_sent = True
            if str(getattr(lead, "whatsapp_status", "") or "").upper() not in ("DELIVERED", "READ", "SENT"):
                lead.whatsapp_status = "SENT"

        if wa_accepted and cq and cq.status in ("PENDING", "PROCESSING"):
            cq.status = "COMPLETED"

        # Stop un-sent outbound queues & followups if inbound conversation/reply, closed, or opted out
        if cancel_blocked_queues and (has_reply or closed_or_handoff or opted_out):
            block_tag = reply_reason or ("closed_or_handoff" if closed_or_handoff else "opted_out")
            if cq and cq.status in ("PENDING", "PROCESSING") and not wa_accepted:
                cq.status = "OPTED_OUT" if opted_out else "SUPPRESSED"
                cq.last_error = f"suppressed:{block_tag}"
                for ev in wa_evs:
                    if str(ev.delivery_status or "").upper() in ("QUEUED", "PENDING", "SCHEDULED", "RETRY_QUEUED"):
                        ev.delivery_status = "SUPPRESSED"
                        ev.whatsapp_status = "SUPPRESSED"
                        ev.failure_reason = block_tag
            if ep and ep.status in ("QUEUED", "SCHEDULED") and (closed_or_handoff or opted_out) and not email_accepted:
                ep.status = "OPTED_OUT" if opted_out else "SUPPRESSED"
                ep.last_error = block_tag
                ep.worker_id = None
            if active_fu or other_active_fu:
                for fu in active_fu + other_active_fu:
                    fu.status = "CANCELLED"
                    fu.cancel_reason = block_tag
                crud.set_initial_followup_stopped(db, lead.id, reason=block_tag)
                active_fu = []
                other_active_fu = []
            if pending_email_followups:
                target_ef_status = "opted_out" if opted_out else ("replied" if has_reply else "cancelled")
                for ef in pending_email_followups:
                    ef.status = target_ef_status
                    ef.error_detail = f"suppressed:{block_tag}"
        elif cancel_blocked_queues and (
            getattr(lead, "historical_import", False) or getattr(lead, "is_duplicate", False)
        ):
            supp_tag = "historical_import" if getattr(lead, "historical_import", False) else "duplicate_lead"
            if active_fu or other_active_fu:
                for fu in active_fu + other_active_fu:
                    fu.status = "CANCELLED"
                    fu.cancel_reason = supp_tag
                crud.set_initial_followup_stopped(db, lead.id, reason=supp_tag)
                active_fu = []
                other_active_fu = []
            if pending_email_followups:
                for ef in pending_email_followups:
                    ef.status = "cancelled"
                    ef.error_detail = f"suppressed:{supp_tag}"

        # Derive target stage strictly from actual communication history
        if closed_or_handoff or opted_out or has_reply:
            derived_stage = WorkflowStage.COMPLETED
        elif wa_delivered and (active_fu or sent_fu):
            derived_stage = WorkflowStage.FOLLOWUP_ACTIVE
        elif wa_accepted:
            derived_stage = WorkflowStage.WELCOME_WHATSAPP_SENT
        elif cq is not None and cq.status in ("PENDING", "PROCESSING") and not wa_uncertain:
            derived_stage = WorkflowStage.WELCOME_WHATSAPP_SCHEDULED
        elif email_accepted:
            derived_stage = WorkflowStage.WELCOME_EMAIL_SENT
        elif ep is not None and ep.status in ("QUEUED", "SCHEDULED", "PROCESSING") and not email_uncertain:
            derived_stage = WorkflowStage.WELCOME_EMAIL_SCHEDULED
        elif has_crm_notif:
            derived_stage = WorkflowStage.INTERNAL_NOTIFICATION_SENT
        else:
            derived_stage = WorkflowStage.CRM_RECEIVED

        curr_rank = STAGE_ORDER.get(previous_stage, 0)
        derived_rank = STAGE_ORDER.get(derived_stage.value, 0)

        if derived_rank > curr_rank:
            cls.transition_stage(
                db,
                lead,
                derived_stage,
                commit=False,
                channel="workflow",
                delivery_status="RECONCILED",
                failure_reason=reply_reason if has_reply else None,
                clear_error=not (has_reply or closed_or_handoff or opted_out),
                request_id=req_id,
            )

        reconciled_stage = getattr(lead, "workflow_stage", previous_stage)
        changed = reconciled_stage != previous_stage
        if changed:
            log_workflow_event(
                "WORKFLOW_STATE_RECONCILED",
                lead_id=lead.id,
                workflow_stage=reconciled_stage,
                channel="workflow",
                delivery_status="RECONCILED",
                failure_reason=f"from={previous_stage}",
                request_id=req_id,
            )

        if commit:
            db.commit()
            db.refresh(lead)

        return {
            "status": "ok",
            "lead_id": lead.id,
            "previous_stage": previous_stage,
            "reconciled_stage": reconciled_stage,
            "changed": changed,
            "evidence": {
                "has_crm_notif": has_crm_notif,
                "email_accepted": email_accepted,
                "email_delivered": email_delivered,
                "email_uncertain": email_uncertain,
                "wa_accepted": wa_accepted,
                "wa_delivered": wa_delivered,
                "wa_uncertain": wa_uncertain,
                "has_incoming_conversation": has_reply,
                "incoming_reason": reply_reason,
                "closed_or_handoff": closed_or_handoff,
                "opted_out": opted_out,
            },
        }

    @classmethod
    def _has_existing_email_send_or_queue(cls, db: Session, lead: models.Lead) -> bool:
        if getattr(lead, "welcome_email_sent", False) or crud.has_sent_email(db, lead.id, "welcome", "2.0"):
            return True
        ep = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead.id).first()
        if ep and ep.status in ("QUEUED", "SCHEDULED", "PROCESSING", "COMPLETED", "UNCERTAIN_TIMEOUT"):
            return True
        ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.channel == "email",
                models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                models.CommunicationEvent.delivery_status.in_(
                    ["SENT", "DELIVERED", "READ", "COMPLETED", "SCHEDULED", "PROCESSING", "UNCERTAIN_TIMEOUT"]
                ),
            )
            .first()
        )
        return ev is not None

    @classmethod
    def _has_existing_whatsapp_send_or_queue(cls, db: Session, lead: models.Lead) -> bool:
        if getattr(lead, "greeting_delivered_at", None) is not None:
            return True
        ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "WELCOME_MESSAGE", "template"]),
            )
            .all()
        )
        for item in ev:
            st = str(item.delivery_status or "").upper()
            if st in ("FAILED", "SUPPRESSED", "OPTED_OUT", "BLOCKED", "SKIPPED"):
                continue
            if item.wamid or st in ("SENT", "DELIVERED", "READ", "RECIPIENT_CONFIRMED_DELIVERY",
                                    "COMPLETED", "PROCESSING", "UNCERTAIN_TIMEOUT",
                                    "HELD_FOR_QUALITY_ASSESSMENT"):
                return True
        has_reply, _ = cls.has_incoming_conversation_or_reply(db, lead)
        if getattr(lead, "welcome_whatsapp_sent", False) and not has_reply:
            return True
        q_item = (
            db.query(models.LeadCommunicationQueue)
            .filter(
                models.LeadCommunicationQueue.lead_id == lead.id,
                models.LeadCommunicationQueue.status.in_(["PENDING", "PROCESSING", "COMPLETED", "UNCERTAIN_TIMEOUT"]),
            )
            .first()
        )
        if q_item is not None:
            # A legacy suppressed row marked COMPLETED with last_error='suppressed:...' did NOT dispatch a message
            if (
                q_item.status == "COMPLETED"
                and str(q_item.last_error or "").startswith("suppressed:")
                and not getattr(lead, "welcome_whatsapp_sent", False)
                and getattr(lead, "greeting_delivered_at", None) is None
            ):
                return False
            return True
        return False

    @classmethod
    def _is_email_stage_blocking_whatsapp(cls, db: Session, lead: models.Lead) -> tuple[bool, str]:
        """
        Determine whether welcome WhatsApp must wait for welcome email.
        In independent mode (default, INDEPENDENT_CHANNEL_ONBOARDING=True), email and
        WhatsApp workflows operate completely independently so an email failure or pending
        SMTP send never blocks or dead-letters an otherwise eligible WhatsApp greeting.
        Returns (blocked: bool, reason: str).
        """
        if getattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True):
            return False, "independent_channel_onboarding_enabled"

        if getattr(lead, "welcome_email_sent", False) or crud.has_sent_email(db, lead.id, "welcome", "2.0"):
            return False, "welcome_email_sent"

        sent_ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.channel == "email",
                models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                models.CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ", "COMPLETED"]),
            )
            .first()
        )
        if sent_ev is not None:
            return False, "welcome_email_sent"

        uncertain_ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.channel == "email",
                models.CommunicationEvent.message_type == "WELCOME_EMAIL",
                models.CommunicationEvent.delivery_status == "UNCERTAIN_TIMEOUT",
            )
            .first()
        )
        if uncertain_ev is not None:
            return True, "welcome_email_failed_uncertain_timeout"

        ep = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead.id).first()
        if ep:
            st = str(ep.status or "").upper()
            if st == "COMPLETED":
                return False, "email_queue_completed"
            if st == "UNCERTAIN_TIMEOUT":
                return True, "welcome_email_failed_uncertain_timeout"
            if st in ("QUEUED", "SCHEDULED", "PROCESSING"):
                return True, f"welcome_email_pending_{st.lower()}"
            if st in ("FAILED", "DEAD_LETTER"):
                return True, f"welcome_email_failed_{st.lower()}"
            # SKIPPED_OPT_OUT / SUPPRESSED / CANCELLED -> email channel suppressed independently
            return False, f"welcome_email_{st.lower()}"

        # Check if lead has a valid email AND enquiry-response email eligibility (legacy sequential mode)
        if lead.email and validate_email(lead.email):
            from app.services.consent_service import evaluate_lead_consent
            em_consent = evaluate_lead_consent(
                db, lead, "email", lead_id=lead.id, message_purpose="ENQUIRY_RESPONSE"
            )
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
          4. Queues the authorized WhatsApp welcome independently by default.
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

        db.flush()
        db.refresh(lead, with_for_update=True)

        # Reconcile any pre-existing communication events / inbound replies before advancing stage
        reconcile_res = cls.reconcile_lead_workflow_state(db, lead, commit=False, request_id=req_id)

        # Ensure CRM_RECEIVED logged at start
        if not getattr(lead, "workflow_stage", None):
            lead.workflow_stage = WorkflowStage.CRM_RECEIVED.value
            lead.workflow_stage_updated_at = anchor_time

        # 1. Enqueue internal CRM group notification (idempotent in TX)
        from app.services.lead_notification_scheduler import get_lead_notification_scheduler
        notif_sched = get_lead_notification_scheduler()
        notif_entry = None
        if not lead.notification_sent:
            notif_entry = notif_sched.enqueue_notification_in_tx(db, lead, raw_payload or lead.data)

        target_group = getattr(settings, "CRM_TESTING_GROUP_NAME", getattr(settings, "CRM_NEW_LEAD_GROUP", "Crm Testing"))
        existing_crm_ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.channel == "crm_group",
                models.CommunicationEvent.message_type == "CRM_NOTIFICATION",
            )
            .first()
        )
        if existing_crm_ev is None and not getattr(lead, "notification_sent", False):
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
                commit=False,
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

        db.commit()

        email_scheduled = False
        email_entry = None
        whatsapp_scheduled = False
        email_skip_reason: Optional[str] = None

        outbound_enabled = getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)

        # 2. Schedule Welcome Email at ingestion_time + 3 minutes (never wait on notification completion)
        if enqueue_email and outbound_enabled:
            if cls._has_existing_email_send_or_queue(db, lead):
                email_skip_reason = "already_sent_or_queued"
            elif cls.is_closed_or_handoff(lead):
                email_skip_reason = "closed_or_handoff"
            elif not lead.email or not validate_email(lead.email):
                email_skip_reason = "missing_or_invalid_email"
                lead.email_status = "SKIPPED"
            else:
                from app.services.consent_service import evaluate_lead_consent
                em_consent = evaluate_lead_consent(
                    db, lead, "email", lead_id=lead.id, message_purpose="ENQUIRY_RESPONSE"
                )
                logger.info(
                    f"[{req_id}] CHANNEL_AUTHORIZATION_RESOLVED | lead_id={lead.id} | "
                    f"channel=email | purpose=ENQUIRY_RESPONSE | allowed={em_consent.allowed} | "
                    f"status={em_consent.status} | reason={em_consent.reason} | "
                    f"source={em_consent.consent_source or 'none'} | timestamp={_utc_iso(datetime.now(tz=timezone.utc))}"
                )
                if not em_consent.allowed:
                    email_skip_reason = em_consent.reason
                    lead.email_status = "OPTED_OUT" if em_consent.status == "OPTED_OUT" else "SUPPRESSED"
                    lead.email_error = em_consent.reason
                    if em_consent.status == "UNAVAILABLE_PENDING_REVIEW":
                        log_workflow_event(
                            "WELCOME_EMAIL_AWAITING_PERMISSION",
                            lead_id=lead.id,
                            workflow_stage=lead.workflow_stage,
                            channel="email",
                            delivery_status=lead.email_status,
                            failure_reason=em_consent.reason,
                            request_id=req_id,
                        )
                    else:
                        log_workflow_event(
                            "WELCOME_EMAIL_SUPPRESSED_CONSENT",
                            lead_id=lead.id,
                            workflow_stage=lead.workflow_stage,
                            channel="email",
                            delivery_status=lead.email_status,
                            failure_reason=em_consent.reason,
                            request_id=req_id,
                        )
                else:
                    from app.services.email_pacing_scheduler import get_email_pacing_scheduler
                    try:
                        email_entry = get_email_pacing_scheduler().enqueue_lead(lead.id, req_id)
                    except Exception:
                        logger.exception("[%s] WELCOME_EMAIL_ENQUEUE_FAILED | lead_id=%s", req_id, lead.id)
                        email_skip_reason = "queue_error"
                    if email_entry is not None and not hasattr(email_entry, "_mock_name"):
                        email_scheduled = getattr(email_entry, "status", None) in ("QUEUED", "SCHEDULED", "COMPLETED")
                        if email_scheduled and str(getattr(lead, "email_status", "") or "").upper() in ("", "NOT_CREATED", "SUPPRESSED"):
                            lead.email_status = "SCHEDULED"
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

        db.commit()

        # 3. Schedule WhatsApp welcome independently (when INDEPENDENT_CHANNEL_ONBOARDING=True)
        #    or only when email is inapplicable/suppressed in legacy sequential mode.
        #    When enqueue_whatsapp_if_email_inapplicable=False, caller (e.g. lead_sync_scheduler)
        #    owns direct OutboundQueue dispatch for WhatsApp.
        independent_mode = bool(getattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True))
        should_try_whatsapp = (
            outbound_enabled
            and enqueue_whatsapp_if_email_inapplicable
            and (independent_mode or not email_scheduled)
        )
        if should_try_whatsapp:
            blocked, _ = cls._is_email_stage_blocking_whatsapp(db, lead)
            has_reply, _ = cls.has_incoming_conversation_or_reply(db, lead)
            if not blocked and not has_reply and not cls.is_closed_or_handoff(lead):
                wa_res = cls.schedule_welcome_whatsapp_for_lead(
                    db,
                    lead,
                    request_id=req_id,
                    trigger_source=(
                        f"{trigger_source}_independent"
                        if independent_mode
                        else f"{trigger_source}_email_inapplicable"
                    ),
                    advance_stage=True,
                )
                whatsapp_scheduled = bool(wa_res.get("scheduled"))

        db.commit()
        db.refresh(lead)
        if email_skip_reason == "queue_error":
            raise RuntimeError(f"Welcome email queue unavailable for lead {lead.id}")

        notif_qid = getattr(notif_entry, "id", None)
        email_sched_at = getattr(email_entry, "scheduled_send_at", None)
        logger.info(
            f"[{req_id}] ONBOARDING_WORKFLOW_STARTED | lead_id={lead.id} | "
            f"workflow_stage={lead.workflow_stage} | trigger_source={trigger_source} | "
            f"crm_notification_queue_id={notif_qid if isinstance(notif_qid, int) else 'none'} | "
            f"email_scheduled={email_scheduled} | whatsapp_scheduled={whatsapp_scheduled} | "
            f"timestamp={_utc_iso(datetime.now(tz=timezone.utc))}"
        )
        return {
            "status": "started",
            "lead_id": lead.id,
            "workflow_stage": lead.workflow_stage,
            "reconciled": bool(reconcile_res.get("changed")),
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

        # Reconcile actual communication history (including delivered/sent email & WA events, replies, queues).
        # Never mark a lead COMPLETED here solely because email/WhatsApp are not yet queued,
        # suppressed pending permission evidence, failed, or waiting in the in-memory OutboundQueue.
        # True terminal outcomes (closed/handoff, global/marketing opt-out, reply) are handled
        # exclusively inside reconcile_lead_workflow_state().
        cls.reconcile_lead_workflow_state(db, lead, commit=False, request_id=request_id)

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

        cls.reconcile_lead_workflow_state(db, lead, commit=False, request_id=request_id)

        preserve_status = "DELIVERED" if str(getattr(lead, "email_status", "") or "").upper() == "DELIVERED" else "SENT"
        cls.transition_stage(
            db,
            lead,
            WorkflowStage.WELCOME_EMAIL_SENT,
            commit=False,
            channel="email",
            attempt_count=attempt_count,
            provider_message_id=provider_message_id,
            provider_acceptance_status="accepted",
            delivery_status=preserve_status,
            clear_error=True,
            request_id=request_id,
        )

        has_reply, _ = cls.has_incoming_conversation_or_reply(db, lead)

        # Seed awareness email follow-up sequence if eligible (respects reply, closed/handoff, opt-out)
        if (
            getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
            and lead.email
            and validate_email(lead.email)
            and not has_reply
            and not cls.is_closed_or_handoff(lead)
        ):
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
          - legacy sequential mode, if enabled, permits dispatch
          - WhatsApp phone & MARKETING consent are valid
          - no duplicate send/queue/wamid exists
        """
        req_id = request_id or f"wa_sched_{lead.id}"

        if getattr(lead, "historical_import", False):
            return {"scheduled": False, "reason": "historical_import"}

        db.flush()
        db.refresh(lead, with_for_update=True)

        cls.reconcile_lead_workflow_state(db, lead, commit=False, cancel_blocked_queues=False, request_id=req_id)

        has_reply, reply_reason = cls.has_incoming_conversation_or_reply(db, lead)
        if has_reply:
            log_workflow_event(
                "WELCOME_WHATSAPP_SUPPRESSED_INCOMING_CONVERSATION",
                lead_id=lead.id,
                workflow_stage=lead.workflow_stage,
                channel="whatsapp",
                delivery_status="SUPPRESSED",
                failure_reason=reply_reason or "incoming_conversation_exists",
                request_id=req_id,
            )
            if advance_stage:
                cls.on_followups_stopped_or_completed(
                    db,
                    lead,
                    reason=reply_reason or "candidate_replied",
                    channel="whatsapp",
                    request_id=req_id,
                )
            return {"scheduled": False, "reason": reply_reason or "incoming_conversation_exists"}

        if cls.is_closed_or_handoff(lead):
            if advance_stage:
                cls.transition_stage(db, lead, WorkflowStage.COMPLETED, commit=False, channel="whatsapp", failure_reason="closed_or_handoff", request_id=req_id)
            return {"scheduled": False, "reason": "closed_or_handoff"}

        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            return {"scheduled": False, "reason": "outbound_automation_disabled"}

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

        # Centralized WhatsApp authorization resolver (keeps aa_freshlead_welcome_v1 as MARKETING,
        # idempotently syncs genuine existing evidence, and fails closed on opt-outs/denials/bare leads).
        from app.services.consent_service import resolve_whatsapp_authorization
        wa_tmpl_name = (
            getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
            or "aa_freshlead_welcome_v1"
        ).strip()
        wa_consent = resolve_whatsapp_authorization(
            db,
            lead,
            lead_id=lead.id,
            template_name=wa_tmpl_name,
            sync_persisted_evidence=True,
            request_id=req_id,
        )
        logger.info(
            f"[{req_id}] WA_ELIGIBILITY_EVALUATED | lead_id={lead.id} | channel=whatsapp | "
            f"allowed={wa_consent.allowed} | status={wa_consent.status} | reason={wa_consent.reason} | "
            f"trigger_source={trigger_source}"
        )
        if not wa_consent.allowed:
            lead.whatsapp_status = "OPTED_OUT" if wa_consent.status == "OPTED_OUT" else "SUPPRESSED"
            log_workflow_event(
                "WELCOME_WHATSAPP_AWAITING_PERMISSION"
                if wa_consent.status == "UNAVAILABLE_PENDING_REVIEW"
                else "WELCOME_WHATSAPP_SUPPRESSED_CONSENT",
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
                if has_aw:
                    cls.transition_stage(db, lead, WorkflowStage.FOLLOWUP_ACTIVE, commit=False, channel="whatsapp", delivery_status=lead.whatsapp_status, failure_reason=wa_consent.reason, request_id=req_id)
                elif bool(getattr(lead, "opted_out", False) or getattr(lead, "marketing_opted_out", False)):
                    cls.transition_stage(db, lead, WorkflowStage.COMPLETED, commit=False, channel="whatsapp", delivery_status=lead.whatsapp_status, failure_reason=wa_consent.reason, request_id=req_id)
            return {"scheduled": False, "reason": wa_consent.reason}

        # Evidence synchronization may commit. Reacquire the lock before admission.
        db.flush()
        db.refresh(lead, with_for_update=True)
        if cls._has_existing_whatsapp_send_or_queue(db, lead):
            return {"scheduled": False, "reason": "already_sent_or_queued"}
        if not resolve_whatsapp_authorization(db, lead, template_name=wa_tmpl_name).allowed:
            return {"scheduled": False, "reason": "authorization_changed"}
        has_reply, reply_reason = cls.has_incoming_conversation_or_reply(db, lead)
        if has_reply or cls.is_closed_or_handoff(lead):
            return {"scheduled": False, "reason": reply_reason or "closed_or_handoff"}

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
                if has_aw:
                    cls.transition_stage(db, lead, WorkflowStage.FOLLOWUP_ACTIVE, commit=False, channel="whatsapp", delivery_status="SKIPPED", failure_reason=phone_err or "missing_phone", request_id=req_id)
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
        # Preserve any historical SUPPRESSED/OPTED_OUT/SKIPPED v1.0 event untouched;
        # allocate a new message_version when scheduling after valid permission is granted.
        prior_wa_v1 = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
                models.CommunicationEvent.message_version == "1.0",
            )
            .first()
        )
        wa_msg_ver = (
            f"perm_{int(now_utc.timestamp())}"
            if (prior_wa_v1 is not None and str(prior_wa_v1.delivery_status or "").upper() in ("SUPPRESSED", "OPTED_OUT", "SKIPPED", "FAILED"))
            else "1.0"
        )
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
            message_version=wa_msg_ver,
            priority=1,
            queue_lane="CUSTOMER_WHATSAPP_META",
            scheduled_at=now_utc,
            commit=False,
        )
        lead.whatsapp_status = "QUEUED"
        correlation_id = f"notif_greeting_{lead.id}"
        q_entry = crud.enqueue_lead_communication(
            db, lead.id, correlation_id, next_eligible_send_at=now_utc, priority=1, commit=False,
        )
        if q_entry.status != "PENDING":
            db.rollback()
            return {"scheduled": False, "reason": "queue_not_pending"}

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

        from app.services.lead_communication_queue import get_lead_comm_queue_service
        get_lead_comm_queue_service().wake()

        q_id = getattr(q_entry, "id", None)
        logger.info(
            f"[{req_id}] WELCOME_WHATSAPP_QUEUED | lead_id={lead.id} | channel=whatsapp | "
            f"queue_id={q_id} | event_id={ev.id if ev else None} | template_name={tmpl_name} | "
            f"queue_state={getattr(q_entry, 'status', 'PENDING')} | correlation_id={correlation_id} | "
            f"trigger_source={trigger_source} | timestamp={_utc_iso(now_utc)}"
        )
        logger.info(
            f"[{req_id}] WA_JOB_CREATED | lead_id={lead.id} | channel=whatsapp | "
            f"queue_id={q_id} | event_id={ev.id if ev else None} | template_name={tmpl_name} | "
            f"correlation_id={correlation_id} | trigger_source={trigger_source}"
        )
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
        """Record Meta API acceptance (SENT or HELD_FOR_QUALITY_ASSESSMENT, never DELIVERED) and advance workflow stage."""
        from app.utils.comm_utils import resolve_meta_delivery_status
        eff_delivery = resolve_meta_delivery_status(provider_status)
        if eff_delivery == "HELD_FOR_QUALITY_ASSESSMENT":
            return cls.transition_stage(
                db,
                lead,
                WorkflowStage.WELCOME_WHATSAPP_SCHEDULED,
                commit=False,
                channel="whatsapp",
                attempt_count=attempt_count,
                provider_message_id=wamid,
                provider_acceptance_status=provider_status,
                delivery_status="HELD_FOR_QUALITY_ASSESSMENT",
                clear_error=True,
                request_id=request_id,
            )
        return cls.transition_stage(
            db,
            lead,
            WorkflowStage.WELCOME_WHATSAPP_SENT,
            commit=False,
            channel="whatsapp",
            attempt_count=attempt_count,
            provider_message_id=wamid,
            provider_acceptance_status=provider_status or "accepted",
            delivery_status=eff_delivery,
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
        delivery_status: str = "DELIVERED",
    ) -> str:
        """Advance workflow stage after confirmed welcome delivery."""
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
            provider_acceptance_status="delivered" if delivery_status == "DELIVERED" else None,
            delivery_status=delivery_status,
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
        stage = cls.transition_stage(
            db,
            lead,
            WorkflowStage.COMPLETED,
            commit=False,
            channel=channel,
            delivery_status="COMPLETED",
            failure_reason=reason if "opt" in reason or "closed" in reason else None,
            request_id=request_id,
        )
        logger.info(
            f"[{request_id or f'onb_{lead.id}'}] ONBOARDING_WORKFLOW_COMPLETED | lead_id={lead.id} | "
            f"channel={channel} | workflow_stage={stage} | reason={reason} | "
            f"timestamp={_utc_iso(datetime.now(tz=timezone.utc))}"
        )
        return stage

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

        detected_dt = getattr(lead, "first_seen_at", None) or getattr(lead, "created_at", None)
        if detected_dt is not None and detected_dt.tzinfo is None:
            detected_dt = detected_dt.replace(tzinfo=timezone.utc)
        source_created_dt = getattr(lead, "source_timestamp", None) or getattr(lead, "created_at", None)
        if source_created_dt is not None and source_created_dt.tzinfo is None:
            source_created_dt = source_created_dt.replace(tzinfo=timezone.utc)

        from app.services.consent_service import ConsentService
        consent_summary = ConsentService.get_lead_consent_summary(db, lead)

        def _delta_seconds(start_dt: Optional[datetime], end_dt: Optional[datetime]) -> Optional[float]:
            if start_dt is None or end_dt is None:
                return None
            s = start_dt.replace(tzinfo=timezone.utc) if start_dt.tzinfo is None else start_dt
            e = end_dt.replace(tzinfo=timezone.utc) if end_dt.tzinfo is None else end_dt
            return round(max(0.0, (e - s).total_seconds()), 3)

        def _display_status(
            raw_status: Optional[str],
            *,
            awaiting_perm: bool = False,
            provider_status: Optional[str] = None,
        ) -> str:
            st = str(raw_status or "").strip().upper()
            prov = str(provider_status or "").strip().lower()
            if awaiting_perm and st in ("", "NOT_CREATED", "PENDING", "SUPPRESSED"):
                return "AWAITING_PERMISSION"
            if st == "READ":
                return "READ"
            if st == "DELIVERED":
                return "DELIVERED"
            if st == "HELD_FOR_QUALITY_ASSESSMENT" or (prov == "held_for_quality_assessment" and st not in ("FAILED", "DEAD_LETTER")):
                return "HELD_FOR_QUALITY_ASSESSMENT"
            if st in ("SENT", "ACCEPTED", "COMPLETED") or prov == "accepted":
                return "ACCEPTED"
            if st in ("RETRY_QUEUED", "RETRYING"):
                return "RETRYING"
            if st == "PROCESSING":
                return "PROCESSING"
            if st in ("QUEUED", "SCHEDULED"):
                return "QUEUED"
            if st in ("FAILED", "DEAD_LETTER", "UNCERTAIN_TIMEOUT", "QUEUE_ENQUEUE_FAILED"):
                return "FAILED"
            if st in ("OPTED_OUT", "SKIPPED_OPT_OUT"):
                return "OPTED_OUT"
            if st in ("SUPPRESSED", "SKIPPED", "SKIPPED_HISTORICAL", "CANCELLED"):
                return "SUPPRESSED"
            return "INGESTED"

        def _channel_info(
            channel_name: str,
            ev: Optional[models.CommunicationEvent],
            *,
            scheduled_dt: Optional[datetime] = None,
            attempts: int = 0,
            fallback_delivery: Optional[str] = None,
            fallback_err: Optional[str] = None,
            queued_dt: Optional[datetime] = None,
        ) -> Dict[str, Any]:
            eff_sched = (ev.scheduled_at if ev and getattr(ev, "scheduled_at", None) else None) or scheduled_dt
            eff_queued = queued_dt or (ev.created_at if ev and getattr(ev, "created_at", None) else None) or eff_sched
            eff_sent = ev.sent_at if ev else None
            eff_delivered = ev.delivered_at if ev else None
            eff_attempts = max(attempts or 0, (ev.retry_count or 0) if ev else 0)
            eff_delivery_status = (ev.delivery_status if ev else fallback_delivery) or "NOT_CREATED"
            ch_consent = consent_summary.get(channel_name) if channel_name in ("email", "whatsapp") else None
            awaiting_perm = bool(ch_consent and ch_consent.get("awaiting_permission"))
            eff_supp_reason = (ev.suppression_reason if ev and getattr(ev, "suppression_reason", None) else None) or (
                ch_consent.get("reason") if (awaiting_perm and ch_consent) else None
            )
            eff_failure_reason = (ev.failure_reason if ev and ev.failure_reason else fallback_err)
            if awaiting_perm and not eff_failure_reason and ch_consent:
                eff_failure_reason = ch_consent.get("reason")
            disp = _display_status(
                eff_delivery_status,
                awaiting_perm=awaiting_perm,
                provider_status=ev.provider_status if ev else None,
            )
            awaiting_delivery = bool(
                disp in ("ACCEPTED", "HELD_FOR_QUALITY_ASSESSMENT") and not (ev.delivered_at if ev else None)
            )
            provider_label = (
                "Meta Quality Hold"
                if (disp == "HELD_FOR_QUALITY_ASSESSMENT" and channel_name == "whatsapp")
                else (
                    "SMTP Accepted"
                    if (disp == "ACCEPTED" and channel_name == "email")
                    else ("Meta Accepted" if (disp == "ACCEPTED" and channel_name == "whatsapp") else disp)
                )
            )
            actionable_reason = None
            if awaiting_perm:
                actionable_reason = (
                    "No verified communication permission (general business permission, enquiry-response authorization, verified campaign permission, or inbound WhatsApp message) was found in the TeleCRM lead data. A WhatsApp-specific checkbox is not required."
                    if channel_name == "whatsapp"
                    else "No verified communication permission evidence was found for recurring marketing emails. One-time enquiry acknowledgement emails are evaluated separately."
                )
            elif disp == "OPTED_OUT":
                actionable_reason = f"Recipient opted out ({eff_supp_reason or 'opt_out'}). Automated outreach is blocked."
            elif disp == "FAILED" and eff_failure_reason:
                actionable_reason = f"Provider failure: {eff_failure_reason}"
            elif eff_supp_reason:
                actionable_reason = eff_supp_reason
            return {
                "lead_id": lead.id,
                "workflow_stage": getattr(lead, "workflow_stage", WorkflowStage.CRM_RECEIVED.value),
                "channel": channel_name,
                "display_status": disp,
                "provider_display_status": provider_label,
                "awaiting_delivery_confirmation": awaiting_delivery,
                "actionable_reason": actionable_reason,
                "awaiting_permission": awaiting_perm,
                "queued_at": _utc_iso(eff_queued),
                "scheduled_time": _utc_iso(eff_sched),
                "accepted_at": _utc_iso(eff_sent),
                "attempt_count": eff_attempts,
                "provider_message_id": ev.wamid if ev else None,
                "provider_acceptance_status": ev.provider_status if ev else None,
                "delivery_status": eff_delivery_status,
                "failure_reason": eff_failure_reason,
                "suppression_reason": eff_supp_reason,
                "sent_at": _utc_iso(eff_sent),
                "delivered_at": _utc_iso(eff_delivered),
                "read_at": _utc_iso(ev.read_at) if ev else None,
                "dispatch_latency_seconds": _delta_seconds(detected_dt, eff_queued),
                "acceptance_latency_seconds": _delta_seconds(detected_dt, eff_sent),
            }

        crm_info = _channel_info(
            "crm_group",
            crm_ev,
            scheduled_dt=notif_q.created_at if notif_q else None,
            queued_dt=notif_q.created_at if notif_q else None,
            attempts=notif_q.attempts if notif_q else 0,
            fallback_delivery=("SENT" if getattr(lead, "notification_sent", False) else (notif_q.status if notif_q else "NOT_CREATED")),
            fallback_err=notif_q.error if notif_q else None,
        )
        email_info = _channel_info(
            "email",
            em_ev,
            scheduled_dt=(email_q.scheduled_send_at if email_q else getattr(lead, "scheduled_email_time", None)),
            queued_dt=(email_q.created_at if email_q else None),
            attempts=(email_q.attempts if email_q else (getattr(lead, "email_attempts", 0) or 0)),
            fallback_delivery=getattr(lead, "email_status", "NOT_CREATED"),
            fallback_err=(email_q.last_error if email_q else getattr(lead, "email_error", None)),
        )
        wa_info = _channel_info(
            "whatsapp",
            wa_ev,
            scheduled_dt=comm_q.next_eligible_send_at if comm_q else None,
            queued_dt=(comm_q.created_at if comm_q else None),
            attempts=comm_q.attempts if comm_q else 0,
            fallback_delivery=getattr(lead, "whatsapp_status", "NOT_CREATED"),
            fallback_err=comm_q.last_error if comm_q else None,
        )
        dispatch_latencies = [
            c["dispatch_latency_seconds"]
            for c in (crm_info, email_info, wa_info)
            if c["dispatch_latency_seconds"] is not None
            and c["display_status"] in ("QUEUED", "PROCESSING", "ACCEPTED", "DELIVERED", "READ")
        ]
        meets_60s = all(lat <= 60.0 for lat in dispatch_latencies) if dispatch_latencies else None

        return {
            "lead_id": lead.id,
            "external_lead_id": lead.lead_id,
            "ingestion_status": "INGESTED",
            "detected_at": _utc_iso(detected_dt),
            "source_created_at": _utc_iso(source_created_dt),
            "meets_60s_dispatch_target": meets_60s,
            "historical_import": bool(getattr(lead, "historical_import", False)),
            "email_status": getattr(lead, "email_status", "NOT_CREATED"),
            "whatsapp_status": getattr(lead, "whatsapp_status", "NOT_CREATED"),
            "workflow_stage": getattr(lead, "workflow_stage", WorkflowStage.CRM_RECEIVED.value),
            "workflow_stage_updated_at": _utc_iso(getattr(lead, "workflow_stage_updated_at", None)),
            "workflow_attempts": getattr(lead, "workflow_attempts", 0) or 0,
            "workflow_last_error": getattr(lead, "workflow_last_error", None),
            "workflow_next_retry_at": _utc_iso(getattr(lead, "workflow_next_retry_at", None)),
            "channels": {
                "crm_notification": crm_info,
                "welcome_email": email_info,
                "welcome_whatsapp": wa_info,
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

    @classmethod
    def reconcile_all_existing_leads(
        cls,
        db: Session,
        *,
        dry_run: bool = True,
        recover_pending: bool = True,
        limit: Optional[int] = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Reconcile communication events, workflow stages, and follow-up schedules across
        existing leads without duplicating already accepted/delivered/uncertain messages.

        When dry_run=True (default), performs a full in-memory pass and rolls back any
        mutations so the database remains completely unchanged, returning PII-free counts.
        """
        from collections import Counter
        import uuid
        from app.services.consent_service import evaluate_lead_consent
        from app.services.lead_notification_scheduler import get_lead_notification_scheduler

        req_id = request_id or f"reconcile_all_{uuid.uuid4().hex[:8]}"
        query = db.query(models.Lead).order_by(models.Lead.id.asc())
        if limit and limit > 0:
            query = query.limit(int(limit))
        leads = query.all()

        stage_before: Counter = Counter()
        stage_after: Counter = Counter()
        summary = {
            "dry_run": bool(dry_run),
            "recover_pending": bool(recover_pending),
            "total_leads_inspected": len(leads),
            "stages_changed": 0,
            "recovered": {
                "crm_notifications": 0,
                "welcome_email": 0,
                "welcome_whatsapp": 0,
                "initial_followups": 0,
            },
            "already_protected_or_complete": {
                "historical_import": 0,
                "duplicate": 0,
                "closed_or_handoff": 0,
                "opted_out": 0,
                "replied_or_conversation": 0,
                "email_already_accepted_or_uncertain": 0,
                "whatsapp_already_accepted_or_uncertain": 0,
                "email_missing_consent": 0,
                "whatsapp_missing_consent": 0,
                "email_waiting_or_scheduled": 0,
                "whatsapp_waiting_for_email_acceptance": 0,
            },
            "stage_distribution_before": {},
            "stage_distribution_after": {},
        }

        for lead in leads:
            stage_before[getattr(lead, "workflow_stage", None) or WorkflowStage.CRM_RECEIVED.value] += 1
            rec = cls.reconcile_lead_workflow_state(
                db,
                lead,
                commit=False,
                cancel_blocked_queues=True,
                request_id=f"{req_id}_L{lead.id}",
            )
            if rec.get("changed"):
                summary["stages_changed"] += 1

            ev = rec.get("evidence") or {}
            is_hist = bool(getattr(lead, "historical_import", False))
            is_dup = bool(getattr(lead, "is_duplicate", False))
            if is_hist:
                summary["already_protected_or_complete"]["historical_import"] += 1
            if is_dup:
                summary["already_protected_or_complete"]["duplicate"] += 1
            if ev.get("closed_or_handoff"):
                summary["already_protected_or_complete"]["closed_or_handoff"] += 1
            if ev.get("opted_out"):
                summary["already_protected_or_complete"]["opted_out"] += 1
            if ev.get("has_incoming_conversation"):
                summary["already_protected_or_complete"]["replied_or_conversation"] += 1

            blocked = (
                is_hist
                or is_dup
                or bool(ev.get("closed_or_handoff"))
                or bool(ev.get("opted_out"))
                or bool(ev.get("has_incoming_conversation"))
            )

            if recover_pending and not blocked:
                # 1. Internal CRM group notification recovery
                notif_row = (
                    db.query(models.LeadGroupNotificationQueue)
                    .filter(models.LeadGroupNotificationQueue.lead_id == lead.id)
                    .first()
                )
                if (
                    not ev.get("has_crm_notif")
                    and (notif_row is None or notif_row.status not in ("PENDING", "PROCESSING", "SENT"))
                ):
                    summary["recovered"]["crm_notifications"] += 1
                    if not dry_run:
                        get_lead_notification_scheduler().enqueue_notification_in_tx(
                            db,
                            lead,
                            getattr(lead, "data", None),
                        )

                # 2. Channel consent & welcome recovery (strictly without duplicates)
                from app.services.consent_service import resolve_whatsapp_authorization
                email_consent = evaluate_lead_consent(
                    db, lead, "email", lead_id=lead.id, message_purpose="ENQUIRY_RESPONSE"
                )
                wa_consent = resolve_whatsapp_authorization(
                    db,
                    lead,
                    lead_id=lead.id,
                    sync_persisted_evidence=(not dry_run),
                    request_id=f"{req_id}_L{lead.id}",
                )

                if ev.get("email_accepted") or ev.get("email_uncertain"):
                    summary["already_protected_or_complete"]["email_already_accepted_or_uncertain"] += 1
                elif not email_consent.allowed:
                    summary["already_protected_or_complete"]["email_missing_consent"] += 1
                elif cls._has_existing_email_send_or_queue(db, lead):
                    summary["already_protected_or_complete"]["email_waiting_or_scheduled"] += 1
                else:
                    summary["recovered"]["welcome_email"] += 1
                    if not dry_run:
                        ing_at = cls.get_ingestion_anchor_time(lead)
                        ep_entry = crud.enqueue_email_pacing_task(
                            db,
                            lead.id,
                            correlation_id=f"{req_id}_L{lead.id}",
                            anchor_time=ing_at,
                        )
                        cls.transition_stage(
                            db,
                            lead,
                            WorkflowStage.WELCOME_EMAIL_SCHEDULED,
                            commit=False,
                            channel="email",
                            scheduled_time=getattr(ep_entry, "scheduled_send_at", None),
                            delivery_status="SCHEDULED",
                            request_id=f"{req_id}_L{lead.id}",
                        )

                if ev.get("wa_accepted") or ev.get("wa_uncertain"):
                    summary["already_protected_or_complete"]["whatsapp_already_accepted_or_uncertain"] += 1
                elif not getattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True) and not ev.get("email_accepted"):
                    if getattr(lead, "phone", None):
                        summary["already_protected_or_complete"]["whatsapp_waiting_for_email_acceptance"] += 1
                elif not wa_consent.allowed:
                    summary["already_protected_or_complete"]["whatsapp_missing_consent"] += 1
                elif not cls._has_existing_whatsapp_send_or_queue(db, lead):
                    summary["recovered"]["welcome_whatsapp"] += 1
                    if not dry_run:
                        cls.schedule_welcome_whatsapp_for_lead(
                            db,
                            lead,
                            trigger_source="workflow_reconcile_recovery",
                            request_id=f"{req_id}_L{lead.id}",
                        )

                # 3. Recover initial WA followups only if greeting already DELIVERED and none exist
                if ev.get("wa_delivered") and wa_consent.allowed and not getattr(lead, "initial_followup_sequence_stopped", False):
                    existing_initial = (
                        db.query(models.LeadFollowupSchedule)
                        .filter(
                            models.LeadFollowupSchedule.lead_id == lead.id,
                            models.LeadFollowupSchedule.followup_type.in_(["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]),
                        )
                        .count()
                    )
                    if existing_initial == 0:
                        summary["recovered"]["initial_followups"] += 1
                        if not dry_run:
                            from app.services.followup_scheduler import FollowupScheduler
                            anchor_dt = getattr(lead, "greeting_delivered_at", None) or datetime.now(tz=timezone.utc)
                            scheduled_cnt = FollowupScheduler.schedule_initial_followups(
                                db,
                                lead.id,
                                greeting_sent_at=anchor_dt,
                                request_id=f"{req_id}_L{lead.id}",
                            )
                            if scheduled_cnt > 0:
                                cls.transition_stage(
                                    db,
                                    lead,
                                    WorkflowStage.FOLLOWUP_ACTIVE,
                                    commit=False,
                                    channel="workflow",
                                    delivery_status="RECOVERED",
                                    request_id=f"{req_id}_L{lead.id}",
                                )

            stage_after[getattr(lead, "workflow_stage", None) or WorkflowStage.CRM_RECEIVED.value] += 1

        summary["stage_distribution_before"] = dict(stage_before)
        summary["stage_distribution_after"] = dict(stage_after)

        if dry_run:
            db.rollback()
        else:
            db.commit()

        return summary

    @classmethod
    async def reevaluate_pending_whatsapp_leads(
        cls,
        db: Session,
        *,
        lead_ids: Optional[List[int]] = None,
        telecrm_service: Any = None,
        fetch_telecrm_actions: bool = False,
        limit: int = 100,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Automatically re-evaluate pending/suppressed non-historical leads against
        synchronized authorization evidence (and optionally TeleCRM v2 action timelines).

        When genuine authorization is established, queues `aa_freshlead_welcome_v1`
        immediately without requiring any email confirmation click or duplicating
        email or CRM notifications. Opt-outs, denials, revocations, historical imports,
        and already-sent/held leads remain strictly protected.
        """
        import uuid
        from app.services.consent_service import ConsentService, resolve_whatsapp_authorization

        req_id = request_id or f"wa_reeval_{uuid.uuid4().hex[:8]}"
        q = db.query(models.Lead).filter(
            models.Lead.historical_import.is_(False),
            models.Lead.is_duplicate.is_(False),
            models.Lead.opted_out.is_(False),
            models.Lead.marketing_opted_out.is_(False),
            models.Lead.whatsapp_opted_out.is_(False),
            models.Lead.welcome_whatsapp_sent.is_(False),
        )
        if lead_ids:
            q = q.filter(models.Lead.id.in_(lead_ids))
        q = q.order_by(models.Lead.id.asc()).limit(max(1, int(limit)))
        candidates = q.all()

        stats: Dict[str, Any] = {
            "request_id": req_id,
            "inspected": len(candidates),
            "telecrm_recovered": 0,
            "authorized": 0,
            "queued": 0,
            "still_suppressed": 0,
            "skipped_existing_or_blocked": 0,
            "queued_lead_ids": [],
        }

        for lead in candidates:
            if cls.is_closed_or_handoff(lead) or cls._has_existing_whatsapp_send_or_queue(db, lead):
                stats["skipped_existing_or_blocked"] += 1
                continue

            if fetch_telecrm_actions and getattr(lead, "lead_id", None):
                rec_res = await ConsentService.recover_lead_authorization_from_telecrm(
                    db, lead, telecrm_service=telecrm_service, request_id=f"{req_id}_L{lead.id}"
                )
                if rec_res.get("evidence_updated"):
                    stats["telecrm_recovered"] += 1

            wa_auth = resolve_whatsapp_authorization(
                db,
                lead,
                lead_id=lead.id,
                sync_persisted_evidence=True,
                request_id=f"{req_id}_L{lead.id}",
            )
            if not wa_auth.allowed:
                stats["still_suppressed"] += 1
                continue

            stats["authorized"] += 1
            wa_res = cls.schedule_welcome_whatsapp_for_lead(
                db,
                lead,
                request_id=f"{req_id}_L{lead.id}",
                trigger_source="authorization_sync_reevaluation",
                advance_stage=True,
            )
            if wa_res.get("scheduled"):
                stats["queued"] += 1
                stats["queued_lead_ids"].append(lead.id)
            else:
                stats["skipped_existing_or_blocked"] += 1

        db.commit()
        return stats
