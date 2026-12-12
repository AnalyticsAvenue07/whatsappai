"""
catchup_campaign_service.py — Production Catch-Up Campaign Service.

Implements safe, status-aware catch-up campaign for leads created from
13 October 2026 00:00:00 IST through execution time.

Enforces:
1. Strict Date Range: Asia/Kolkata (IST) canonical lead creation timestamp.
2. Safety & Consent Guards:
   - Historical import exclusion (lead.historical_import == False).
   - Opt-out enforcement (opted_out == False and marketing_opted_out == False).
   - Human handoff isolation (handoff_active == False).
   - Terminal status exclusion (won, lost, not interested, etc.).
   - Meta provider cooldown & phone/email validation.
3. Status-Aware Messaging:
   - Fresh: aa_freshlead_welcome_v1 (en_US) + welcome email.
   - Presentation Scheduled: aa_pres_sched_day1_followup (en_US) + presentation_scheduled email.
   - Call Not Picked: aa_call_not_picked (en_US) + call_not_picked email.
   - Fee Pending: aa_fee_pending_reminder (en_US) + fee_pending email.
   - Interested: Email only (fresh.html / syllabus) — No approved WhatsApp template -> flagged for manual review.
   - Presentation Done: Email only (presentation_done.html) — No approved post-presentation WhatsApp template -> flagged for manual review.
   - Other / Unsupported: Flagged for manual review (fail-closed, no guessing).
4. Dual Mode:
   - Dry Run: Pure inspection, zero DB writes, zero queue mutations.
   - Execution: Requires confirm=True and CATCHUP_CAMPAIGN_ENABLED=True.
5. Idempotency & Queue Pacing:
   - Enqueues into OutboundQueue (Lane A for Meta WhatsApp, Lane C for Email).
   - Respects 5-minute WhatsApp pacing and email pacing rules.
   - Deduplicated via DB unique constraints on CommunicationEvent.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app import crud, models
from app.config import settings
from app.services.business_hours import IST, get_ist_now
from app.services.meta_template_registry import MetaTemplateRegistry
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority, get_outbound_queue
from app.services.status_automation_engine import STATUS_AUTOMATION_RULES, normalize_status_key
from app.utils.comm_utils import normalize_name, normalize_phone, validate_email, validate_phone_number

logger = logging.getLogger(__name__)

# Canonical IST Start Time: 13 October 2026, 00:00:00 IST
CAMPAIGN_START_DATE_IST = datetime(2026, 10, 13, 0, 0, 0, tzinfo=IST)
DEFAULT_CAMPAIGN_ID = "catchup_20261013"

# Terminal statuses where outbound customer communications must be permanently suppressed
TERMINAL_STATUSES = {
    "won",
    "lost",
    "not interested",
    "wrong number",
    "not reachable",
    "payment received",
    "enrolled",
}


def to_ist(dt: Optional[datetime]) -> Optional[datetime]:
    """Convert any naive or aware datetime to Asia/Kolkata timezone."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        # DB naive timestamps represent UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def to_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Convert any naive or aware datetime to UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class ChannelEligibility:
    eligible: bool
    template_name: Optional[str] = None
    template_params: Optional[List[str]] = None
    email_subject: Optional[str] = None
    preview: Optional[str] = None
    exclusion_reason: Optional[str] = None
    needs_manual_review: bool = False


@dataclass
class LeadCatchupEvaluation:
    lead_id: int
    crm_lead_id: Optional[str]
    name: str
    phone: Optional[str]
    email: Optional[str]
    raw_status: Optional[str]
    normalized_status: str
    created_at_ist: Optional[str]
    historical_import: bool
    opted_out: bool
    marketing_opted_out: bool
    handoff_active: bool
    whatsapp_eligibility: ChannelEligibility
    email_eligibility: ChannelEligibility
    existing_events_summary: List[Dict[str, Any]] = field(default_factory=list)
    overall_action: str = "SKIP"  # SEND_BOTH, SEND_WHATSAPP_ONLY, SEND_EMAIL_ONLY, SKIP, MANUAL_REVIEW
    exclusion_reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CatchupCampaignSummary:
    campaign_id: str
    start_date_ist: str
    end_date_ist: str
    total_leads_in_range: int
    eligible_whatsapp_count: int
    eligible_email_count: int
    both_channels_eligible_count: int
    excluded_leads_count: int
    duplicates_prevented_count: int
    manual_review_count: int
    status_breakdown: Dict[str, int] = field(default_factory=dict)
    exclusion_reasons_breakdown: Dict[str, int] = field(default_factory=dict)
    leads: List[LeadCatchupEvaluation] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class CatchupCampaignService:
    """Service governing dry-run evaluations and controlled catch-up campaign execution."""

    @classmethod
    def evaluate_lead(
        cls,
        lead: models.Lead,
        db: Session,
        campaign_id: str = DEFAULT_CAMPAIGN_ID,
        execution_time: Optional[datetime] = None,
    ) -> LeadCatchupEvaluation:
        """
        Comprehensive multi-layer evaluation of a single lead for catch-up messaging.
        Does not mutate the database.
        """
        end_time_ist = to_ist(execution_time) or get_ist_now()
        lead_created_ist = to_ist(lead.created_at)
        created_at_ist_str = lead_created_ist.strftime("%Y-%m-%d %H:%M:%S IST") if lead_created_ist else "UNKNOWN"

        raw_status = lead.status or ""
        normalized_status = normalize_status_key(raw_status)
        name = normalize_name(lead.name)

        lead_excl_reasons: List[str] = []

        # 1. Date Range Verification
        if not lead.created_at:
            lead_excl_reasons.append("MISSING_CREATED_AT")
        else:
            if lead_created_ist < CAMPAIGN_START_DATE_IST:
                lead_excl_reasons.append(
                    f"BEFORE_START_DATE ({lead_created_ist.strftime('%Y-%m-%d %H:%M:%S')} < {CAMPAIGN_START_DATE_IST.strftime('%Y-%m-%d %H:%M:%S')})"
                )
            if lead_created_ist > end_time_ist:
                lead_excl_reasons.append(
                    f"AFTER_EXECUTION_TIME ({lead_created_ist.strftime('%Y-%m-%d %H:%M:%S')} > {end_time_ist.strftime('%Y-%m-%d %H:%M:%S')})"
                )

        # 2. Historical Import Guard
        if getattr(lead, "historical_import", False):
            lead_excl_reasons.append("HISTORICAL_IMPORT_EXCLUDED")

        # 3. Opt-Out Guards
        if getattr(lead, "opted_out", False):
            lead_excl_reasons.append("OPTED_OUT")
        if getattr(lead, "marketing_opted_out", False):
            lead_excl_reasons.append("MARKETING_OPTED_OUT")

        # 4. Human Handoff Guard
        handoff_active = bool(
            getattr(lead, "handoff_active", False)
            or (getattr(lead, "conversation_state", "") in ("HANDOFF_ACTIVE", "HANDOFF_REQUESTED"))
        )
        if handoff_active:
            lead_excl_reasons.append("ACTIVE_HUMAN_HANDOFF")

        # 5. Terminal Status Guard
        is_terminal = normalized_status in TERMINAL_STATUSES
        if is_terminal:
            lead_excl_reasons.append(f"TERMINAL_STATUS_{normalized_status.upper().replace(' ', '_')}")

        # Fetch existing communication events for timeline inspection
        existing_events = (
            db.query(models.CommunicationEvent)
            .filter(models.CommunicationEvent.lead_id == lead.id)
            .order_by(models.CommunicationEvent.created_at.desc())
            .all()
        )
        existing_events_summary = [
            {
                "id": ev.id,
                "channel": ev.channel,
                "message_type": ev.message_type,
                "template_name": ev.template_name,
                "delivery_status": ev.delivery_status,
                "created_at": ev.created_at.isoformat() if ev.created_at else None,
            }
            for ev in existing_events
        ]

        # ── WhatsApp Evaluation ───────────────────────────────────────────────
        wa_eligible = True
        wa_template: Optional[str] = None
        wa_params: Optional[List[str]] = None
        wa_preview: Optional[str] = None
        wa_excl: Optional[str] = None
        wa_manual_review = False

        if lead_excl_reasons:
            wa_eligible = False
            wa_excl = lead_excl_reasons[0]
        else:
            # Validate Phone
            valid_phone, norm_phone, phone_err = validate_phone_number(lead.phone)
            if not valid_phone:
                wa_eligible = False
                wa_excl = f"INVALID_PHONE_{phone_err}"
            elif getattr(lead, "provider_retry_blocked", False):
                wa_eligible = False
                wa_excl = "PROVIDER_COOLDOWN_BLOCKED"
            else:
                # Check WhatsApp status mapping & MetaTemplateRegistry
                spec, stage_key = cls._resolve_whatsapp_spec(normalized_status)
                if not spec:
                    wa_eligible = False
                    if normalized_status in ("interested", "presentation done"):
                        wa_excl = f"NO_APPROVED_WHATSAPP_TEMPLATE_FOR_{normalized_status.upper().replace(' ', '_')}"
                        wa_manual_review = True
                    else:
                        wa_excl = f"UNSUPPORTED_STATUS_WHATSAPP_{normalized_status.upper().replace(' ', '_')}"
                        wa_manual_review = True
                else:
                    wa_template = spec.meta_template_name
                    # Duplicate WhatsApp Check
                    wa_dup, wa_dup_reason = cls._check_whatsapp_duplicate(lead, existing_events, wa_template, campaign_id)
                    if wa_dup:
                        wa_eligible = False
                        wa_excl = wa_dup_reason
                    else:
                        # Extract and validate parameters
                        extracted_params = MetaTemplateRegistry.extract_parameters_for_stage(stage_key, lead)
                        valid_preflight, preflight_reason = MetaTemplateRegistry.validate_preflight(
                            template_name=wa_template,
                            language_code=spec.language,
                            params=extracted_params,
                            stage=stage_key,
                            lead_id=lead.id,
                        )
                        if not valid_preflight:
                            wa_eligible = False
                            wa_excl = f"PREFLIGHT_VALIDATION_FAILED_{preflight_reason}"
                            wa_manual_review = True
                        else:
                            wa_params = extracted_params
                            wa_preview = f"Template: {wa_template} (lang={spec.language}) | Params: {extracted_params}"

        whatsapp_eligibility = ChannelEligibility(
            eligible=wa_eligible,
            template_name=wa_template,
            template_params=wa_params,
            preview=wa_preview,
            exclusion_reason=wa_excl,
            needs_manual_review=wa_manual_review,
        )

        # ── Email Evaluation ──────────────────────────────────────────────────
        email_eligible = True
        email_template: Optional[str] = None
        email_subject: Optional[str] = None
        email_preview: Optional[str] = None
        email_excl: Optional[str] = None
        email_manual_review = False

        if lead_excl_reasons:
            email_eligible = False
            email_excl = lead_excl_reasons[0]
        else:
            # Validate Email Address
            if not validate_email(lead.email):
                email_eligible = False
                email_excl = "INVALID_OR_MISSING_EMAIL"
            else:
                rule = STATUS_AUTOMATION_RULES.get(normalized_status)
                if not rule or not rule.send_email or not rule.email_template:
                    email_eligible = False
                    email_excl = f"NO_EMAIL_RULE_FOR_STATUS_{normalized_status.upper().replace(' ', '_')}"
                    email_manual_review = True
                else:
                    email_template = rule.email_template
                    email_subject = rule.email_subject.replace("{{ candidate_name }}", name).replace("{{candidate_name}}", name)

                    # Duplicate Email Check
                    email_dup, email_dup_reason = cls._check_email_duplicate(lead, existing_events, email_template, campaign_id)
                    if email_dup:
                        email_eligible = False
                        email_excl = email_dup_reason
                    else:
                        email_preview = f"Template: {email_template} | Subject: '{email_subject}'"

        email_eligibility = ChannelEligibility(
            eligible=email_eligible,
            template_name=email_template,
            email_subject=email_subject,
            preview=email_preview,
            exclusion_reason=email_excl,
            needs_manual_review=email_manual_review,
        )

        # Overall Action determination
        all_reasons = list(lead_excl_reasons)
        if not wa_eligible and wa_excl and wa_excl not in all_reasons:
            all_reasons.append(f"WA: {wa_excl}")
        if not email_eligible and email_excl and email_excl not in all_reasons:
            all_reasons.append(f"Email: {email_excl}")

        if wa_manual_review or email_manual_review:
            overall_action = "MANUAL_REVIEW"
        elif wa_eligible and email_eligible:
            overall_action = "SEND_BOTH"
        elif wa_eligible:
            overall_action = "SEND_WHATSAPP_ONLY"
        elif email_eligible:
            overall_action = "SEND_EMAIL_ONLY"
        else:
            overall_action = "SKIP"

        return LeadCatchupEvaluation(
            lead_id=lead.id,
            crm_lead_id=lead.lead_id,
            name=name,
            phone=lead.phone,
            email=lead.email,
            raw_status=raw_status,
            normalized_status=normalized_status,
            created_at_ist=created_at_ist_str,
            historical_import=bool(getattr(lead, "historical_import", False)),
            opted_out=bool(getattr(lead, "opted_out", False)),
            marketing_opted_out=bool(getattr(lead, "marketing_opted_out", False)),
            handoff_active=handoff_active,
            whatsapp_eligibility=whatsapp_eligibility,
            email_eligibility=email_eligibility,
            existing_events_summary=existing_events_summary,
            overall_action=overall_action,
            exclusion_reasons=all_reasons,
        )

    @classmethod
    def _resolve_whatsapp_spec(cls, normalized_status: str):
        """Resolves the MetaTemplateSpec and stage key for a given normalized CRM status."""
        if normalized_status == "fresh":
            return MetaTemplateRegistry.get_spec_for_stage("fresh_lead_welcome"), "fresh_lead_welcome"
        elif normalized_status == "presentation scheduled":
            return MetaTemplateRegistry.get_spec_for_stage("presentation_schedule_day_1"), "presentation_schedule_day_1"
        elif normalized_status == "call not picked":
            return MetaTemplateRegistry.get_spec_for_stage("call_not_picked"), "call_not_picked"
        elif normalized_status == "fee pending":
            return MetaTemplateRegistry.get_spec_for_stage("fee_pending_reminder"), "fee_pending_reminder"
        return None, None

    @classmethod
    def _check_whatsapp_duplicate(
        cls,
        lead: models.Lead,
        existing_events: List[models.CommunicationEvent],
        template_name: str,
        campaign_id: str,
    ) -> Tuple[bool, Optional[str]]:
        """Checks if a WhatsApp message of this type has already been sent, queued, or delivered."""
        # 1. Lead model welcome flag
        if template_name == "aa_freshlead_welcome_v1" and getattr(lead, "welcome_whatsapp_sent", False):
            return True, "ALREADY_SENT_WELCOME_WHATSAPP"
        if template_name == "aa_freshlead_welcome_v1" and getattr(lead, "greeting_delivered_at", None):
            return True, "ALREADY_DELIVERED_WELCOME_WHATSAPP"

        # 2. CommunicationEvent records
        for ev in existing_events:
            if ev.channel in ("whatsapp", "cloud_api"):
                # Matching catchup version
                if ev.message_version == f"catchup_{campaign_id}":
                    return True, f"CAMPAIGN_DUPLICATE_EVENT_EXISTS (event_id={ev.id}, status={ev.delivery_status})"
                # Successful or in-progress send of same template
                if ev.template_name == template_name and ev.delivery_status in (
                    "sent", "delivered", "read", "queued", "processing", "accepted"
                ):
                    return True, f"TEMPLATE_ALREADY_SENT_OR_QUEUED (event_id={ev.id}, status={ev.delivery_status})"
                # Fresh welcome message duplication check
                if template_name == "aa_freshlead_welcome_v1" and ev.message_type in ("WELCOME_WHATSAPP", "GREETING"):
                    if ev.delivery_status in ("sent", "delivered", "read", "queued", "processing", "accepted"):
                        return True, f"WELCOME_WHATSAPP_ALREADY_EXISTS (event_id={ev.id}, status={ev.delivery_status})"

        return False, None

    @classmethod
    def _check_email_duplicate(
        cls,
        lead: models.Lead,
        existing_events: List[models.CommunicationEvent],
        template_name: str,
        campaign_id: str,
    ) -> Tuple[bool, Optional[str]]:
        """Checks if an email of this type has already been sent, queued, or delivered."""
        # 1. Lead model welcome flag
        if template_name in ("welcome.html", "fresh.html") and getattr(lead, "welcome_email_sent", False):
            return True, "ALREADY_SENT_WELCOME_EMAIL"

        # 2. Status email sent tracking
        if getattr(lead, "last_status_email_sent", None) == template_name:
            return True, f"STATUS_EMAIL_ALREADY_SENT ({template_name})"

        # 3. CommunicationEvent records
        for ev in existing_events:
            if ev.channel == "email":
                if ev.message_version == f"catchup_{campaign_id}":
                    return True, f"CAMPAIGN_DUPLICATE_EMAIL_EVENT_EXISTS (event_id={ev.id}, status={ev.delivery_status})"
                if ev.template_name == template_name and ev.delivery_status in (
                    "sent", "delivered", "queued", "processing", "accepted"
                ):
                    return True, f"EMAIL_TEMPLATE_ALREADY_SENT_OR_QUEUED (event_id={ev.id}, status={ev.delivery_status})"
                if template_name in ("welcome.html", "fresh.html") and ev.message_type == "WELCOME_EMAIL":
                    if ev.delivery_status in ("sent", "delivered", "queued", "processing", "accepted"):
                        return True, f"WELCOME_EMAIL_ALREADY_EXISTS (event_id={ev.id}, status={ev.delivery_status})"

        return False, None

    @classmethod
    def run_dry_run(
        cls,
        db: Session,
        campaign_id: str = DEFAULT_CAMPAIGN_ID,
        start_date_ist: Optional[datetime] = None,
        end_date_ist: Optional[datetime] = None,
        limit: Optional[int] = None,
    ) -> CatchupCampaignSummary:
        """
        Executes a non-mutating dry run across the candidate population.
        Inspects canonical lead creation timestamp in Asia/Kolkata.
        """
        start_ist = start_date_ist or CAMPAIGN_START_DATE_IST
        end_ist = end_date_ist or get_ist_now()

        # Database query across canonical created_at
        query = db.query(models.Lead).order_by(models.Lead.created_at.asc())
        if limit:
            query = query.limit(limit)

        leads = query.all()

        evaluated_leads: List[LeadCatchupEvaluation] = []
        eligible_wa = 0
        eligible_em = 0
        both_eligible = 0
        excluded_count = 0
        duplicates_count = 0
        manual_review_count = 0
        status_breakdown: Dict[str, int] = {}
        excl_breakdown: Dict[str, int] = {}

        for lead in leads:
            # Lead created_at check in IST
            lead_created_ist = to_ist(lead.created_at)
            # Evaluate only leads within or relevant to the catchup scope
            eval_result = cls.evaluate_lead(lead, db, campaign_id=campaign_id, execution_time=end_ist)
            
            # Record breakdown statistics
            st = eval_result.normalized_status
            status_breakdown[st] = status_breakdown.get(st, 0) + 1

            if eval_result.whatsapp_eligibility.eligible:
                eligible_wa += 1
            if eval_result.email_eligibility.eligible:
                eligible_em += 1
            if eval_result.whatsapp_eligibility.eligible and eval_result.email_eligibility.eligible:
                both_eligible += 1

            if not eval_result.whatsapp_eligibility.eligible and not eval_result.email_eligibility.eligible:
                excluded_count += 1

            if "DUPLICATE" in str(eval_result.exclusion_reasons) or "ALREADY" in str(eval_result.exclusion_reasons):
                duplicates_count += 1

            if eval_result.overall_action == "MANUAL_REVIEW":
                manual_review_count += 1

            for reason in eval_result.exclusion_reasons:
                excl_breakdown[reason] = excl_breakdown.get(reason, 0) + 1

            evaluated_leads.append(eval_result)

        return CatchupCampaignSummary(
            campaign_id=campaign_id,
            start_date_ist=start_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
            end_date_ist=end_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
            total_leads_in_range=len(evaluated_leads),
            eligible_whatsapp_count=eligible_wa,
            eligible_email_count=eligible_em,
            both_channels_eligible_count=both_eligible,
            excluded_leads_count=excluded_count,
            duplicates_prevented_count=duplicates_count,
            manual_review_count=manual_review_count,
            status_breakdown=status_breakdown,
            exclusion_reasons_breakdown=excl_breakdown,
            leads=evaluated_leads,
        )

    @classmethod
    def execute_campaign(
        cls,
        db: Session,
        campaign_id: str = DEFAULT_CAMPAIGN_ID,
        batch_size: int = 10,
        confirm: bool = False,
        start_date_ist: Optional[datetime] = None,
        end_date_ist: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Executes the catch-up campaign for up to batch_size eligible leads.
        Requires confirm=True and settings.CATCHUP_CAMPAIGN_ENABLED=True.
        Re-validates eligibility immediately before enqueuing each message.
        """
        if not confirm:
            raise ValueError(
                "EXECUTION_REJECTED | Explicit operator confirmation (confirm=True) is required to execute catchup campaign."
            )

        if not settings.CATCHUP_CAMPAIGN_ENABLED:
            raise ValueError(
                "EXECUTION_BLOCKED | CATCHUP_CAMPAIGN_ENABLED is false in configuration. "
                "Catchup campaign dispatch is strictly prohibited while campaign switch is disabled."
            )

        if settings.OUTBOUND_AUTOMATION_ENABLED:
            logger.warning(
                "OUTBOUND_AUTOMATION_ENABLED is currently true. Per catchup requirements, "
                "global outbound automation should remain false."
            )

        end_ist = end_date_ist or get_ist_now()
        outbound_q = get_outbound_queue()

        leads = (
            db.query(models.Lead)
            .order_by(models.Lead.created_at.asc())
            .all()
        )

        enqueued_wa_count = 0
        enqueued_em_count = 0
        skipped_count = 0
        processed_leads_count = 0
        execution_records = []

        for lead in leads:
            if processed_leads_count >= batch_size:
                break

            # Re-evaluate eligibility immediately before enqueue
            eval_result = cls.evaluate_lead(lead, db, campaign_id=campaign_id, execution_time=end_ist)
            
            if not eval_result.whatsapp_eligibility.eligible and not eval_result.email_eligibility.eligible:
                skipped_count += 1
                continue

            lead_enqueued_channels = []

            # ── 1. Enqueue WhatsApp if eligible ──
            if eval_result.whatsapp_eligibility.eligible and eval_result.whatsapp_eligibility.template_name:
                normalized_phone = normalize_phone(lead.phone)
                msg_type = f"CATCHUP_{eval_result.normalized_status.upper().replace(' ', '_')}_WHATSAPP"
                msg_version = f"catchup_{campaign_id}"

                # Create initial CommunicationEvent in QUEUED status
                event = crud.create_initial_communication_event(
                    db=db,
                    lead_id=lead.id,
                    channel="whatsapp",
                    message_type=msg_type,
                    recipient=normalized_phone,
                    delivery_status="queued",
                    template_name=eval_result.whatsapp_eligibility.template_name,
                    template_params=eval_result.whatsapp_eligibility.template_params,
                    message_version=msg_version,
                    priority=QueuePriority.CAMPAIGN,
                    queue_lane=QueueLane.CUSTOMER_META,
                )

                # Push task to outbound queue
                pushed = outbound_q.push(
                    task_type="whatsapp_template",
                    payload={
                        "lead_id": lead.id,
                        "recipient": normalized_phone,
                        "phone": normalized_phone,
                        "template_name": eval_result.whatsapp_eligibility.template_name,
                        "template_params": eval_result.whatsapp_eligibility.template_params,
                        "language": "en_US",
                        "communication_event_id": event.id if event else None,
                        "is_catchup_campaign": True,
                        "campaign_id": campaign_id,
                        "queue_lane": QueueLane.CUSTOMER_META,
                    },
                    request_id=f"catchup_wa_{lead.id}_{campaign_id}",
                    priority=QueuePriority.CAMPAIGN,
                )
                if pushed:
                    enqueued_wa_count += 1
                    lead_enqueued_channels.append("whatsapp")

            # ── 2. Enqueue Email if eligible ──
            if eval_result.email_eligibility.eligible and eval_result.email_eligibility.template_name:
                clean_email = lead.email.strip().lower()
                msg_type = f"CATCHUP_{eval_result.normalized_status.upper().replace(' ', '_')}_EMAIL"
                msg_version = f"catchup_{campaign_id}"

                event = crud.create_initial_communication_event(
                    db=db,
                    lead_id=lead.id,
                    channel="email",
                    message_type=msg_type,
                    recipient=clean_email,
                    subject=eval_result.email_eligibility.email_subject,
                    delivery_status="queued",
                    template_name=eval_result.email_eligibility.template_name,
                    message_version=msg_version,
                    priority=QueuePriority.CAMPAIGN,
                    queue_lane=QueueLane.EMAIL,
                )

                # Determine if welcome email or status email
                email_type = "welcome" if eval_result.normalized_status == "fresh" else "status"

                pushed = outbound_q.push(
                    task_type="email",
                    payload={
                        "lead_id": lead.id,
                        "recipient": clean_email,
                        "email": clean_email,
                        "candidate_name": eval_result.name,
                        "template_name": eval_result.email_eligibility.template_name,
                        "subject": eval_result.email_eligibility.email_subject,
                        "email_type": email_type,
                        "communication_event_id": event.id if event else None,
                        "is_catchup_campaign": True,
                        "campaign_id": campaign_id,
                        "queue_lane": QueueLane.EMAIL,
                    },
                    request_id=f"catchup_em_{lead.id}_{campaign_id}",
                    priority=QueuePriority.CAMPAIGN,
                )
                if pushed:
                    enqueued_em_count += 1
                    lead_enqueued_channels.append("email")

            if lead_enqueued_channels:
                processed_leads_count += 1
                execution_records.append({
                    "lead_id": lead.id,
                    "name": eval_result.name,
                    "status": eval_result.normalized_status,
                    "enqueued_channels": lead_enqueued_channels,
                    "whatsapp_template": eval_result.whatsapp_eligibility.template_name,
                    "email_template": eval_result.email_eligibility.template_name,
                })

        return {
            "status": "SUCCESS",
            "campaign_id": campaign_id,
            "batch_size_requested": batch_size,
            "leads_processed": processed_leads_count,
            "whatsapp_enqueued": enqueued_wa_count,
            "email_enqueued": enqueued_em_count,
            "skipped_leads": skipped_count,
            "execution_records": execution_records,
        }

    @classmethod
    def audit_recovery(
        cls,
        db: Session,
        campaign_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Read-only audit of queued catch-up events in communication_events table.
        Evaluates each queued event against lead consent, suppression, terminal status,
        and template mapping without sending messages or mutating database records.
        """
        query = (
            db.query(models.CommunicationEvent)
            .join(models.Lead, models.CommunicationEvent.lead_id == models.Lead.id)
            .filter(
                models.CommunicationEvent.delivery_status.in_(["queued", "QUEUED"]),
                models.CommunicationEvent.retry_count < 3,
            )
        )
        if campaign_id:
            query = query.filter(
                or_(
                    models.CommunicationEvent.message_version.like(f"%{campaign_id}%"),
                    models.CommunicationEvent.message_type.like("CATCHUP_%"),
                )
            )
        else:
            query = query.filter(
                or_(
                    models.CommunicationEvent.message_version.like("catchup%"),
                    models.CommunicationEvent.message_type.like("CATCHUP_%"),
                )
            )

        events = query.order_by(models.CommunicationEvent.id.asc()).all()

        eligible_wa = []
        eligible_em = []
        excluded_details = []
        exclusion_breakdown: Dict[str, int] = {}

        for ev in events:
            lead = ev.lead
            if not lead:
                reason = "LEAD_NOT_FOUND"
                exclusion_breakdown[reason] = exclusion_breakdown.get(reason, 0) + 1
                excluded_details.append({"event_id": ev.id, "lead_id": ev.lead_id, "channel": ev.channel, "reasons": [reason]})
                continue

            exclusions = []
            if getattr(lead, "historical_import", False):
                exclusions.append("HISTORICAL_IMPORT_EXCLUDED")
            if getattr(lead, "deleted", False):
                exclusions.append("LEAD_DELETED")
            if getattr(lead, "opted_out", False) or getattr(lead, "marketing_opted_out", False):
                exclusions.append("OPTED_OUT")
            if getattr(lead, "handoff_active", False) or getattr(lead, "conversation_state", "") in ("HANDOFF_ACTIVE", "HANDOFF_REQUESTED"):
                exclusions.append("HANDOFF_ACTIVE")

            lead_status = normalize_status_key(lead.status)
            if lead_status in TERMINAL_STATUSES:
                exclusions.append(f"TERMINAL_STATUS: {lead_status}")

            if ev.channel == "whatsapp":
                if lead_status in ("interested", "presentation done"):
                    exclusions.append(f"MANUAL_REVIEW_REQUIRED: {lead_status}")
                is_valid_phone, _, phone_err = validate_phone_number(lead.phone)
                if not is_valid_phone:
                    exclusions.append(f"INVALID_PHONE: {phone_err}")
                tmpl = ev.template_name or ("aa_freshlead_welcome_v1" if lead_status == "fresh" else None)
                if not tmpl:
                    exclusions.append(f"NO_APPROVED_TEMPLATE: {lead_status}")
            elif ev.channel == "email":
                if not validate_email(lead.email):
                    exclusions.append("INVALID_EMAIL")

            if ev.wamid or ev.sent_at:
                exclusions.append("ALREADY_DISPATCHED")

            newer_success = (
                db.query(models.CommunicationEvent)
                .filter(
                    models.CommunicationEvent.lead_id == ev.lead_id,
                    models.CommunicationEvent.channel == ev.channel,
                    models.CommunicationEvent.id != ev.id,
                    models.CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ", "sent", "delivered", "read"]),
                )
                .first()
            )
            if newer_success:
                exclusions.append(f"ALREADY_SENT_ON_CHANNEL (event #{newer_success.id} is {newer_success.delivery_status})")

            if exclusions:
                for ex in exclusions:
                    exclusion_breakdown[ex] = exclusion_breakdown.get(ex, 0) + 1
                excluded_details.append({
                    "event_id": ev.id,
                    "lead_id": lead.id,
                    "lead_name": lead.name,
                    "channel": ev.channel,
                    "status": lead_status,
                    "reasons": exclusions,
                })
            else:
                if ev.channel == "whatsapp":
                    eligible_wa.append(ev.id)
                elif ev.channel == "email":
                    eligible_em.append(ev.id)

        return {
            "total_queued_events": len(events),
            "eligible_whatsapp_count": len(eligible_wa),
            "eligible_email_count": len(eligible_em),
            "eligible_total_count": len(eligible_wa) + len(eligible_em),
            "excluded_count": len(excluded_details),
            "eligible_whatsapp_event_ids": eligible_wa,
            "eligible_email_event_ids": eligible_em,
            "eligible_all_event_ids": eligible_wa + eligible_em,
            "exclusion_breakdown": exclusion_breakdown,
            "excluded_details": excluded_details,
        }

    @classmethod
    def recover_queued_events(
        cls,
        db: Session,
        outbound_q: Any,
        campaign_id: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """
        Durable recovery of authorized catch-up tasks from PostgreSQL communication_events.
        Reconstructs payloads, re-validates multi-layer eligibility, reuses event IDs
        (zero duplicate records created), and pushes to backend outbound queue.
        Requires settings.CATCHUP_CAMPAIGN_ENABLED=True.
        """
        if not getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False):
            raise ValueError(
                "RECOVERY_BLOCKED | CATCHUP_CAMPAIGN_ENABLED is false in configuration. "
                "Catch-up task recovery is strictly prohibited while campaign switch is disabled."
            )

        query = (
            db.query(models.CommunicationEvent)
            .join(models.Lead, models.CommunicationEvent.lead_id == models.Lead.id)
            .filter(
                models.CommunicationEvent.delivery_status.in_(["queued", "QUEUED"]),
                models.CommunicationEvent.retry_count < 3,
            )
        )
        if campaign_id:
            query = query.filter(
                or_(
                    models.CommunicationEvent.message_version.like(f"%{campaign_id}%"),
                    models.CommunicationEvent.message_type.like("CATCHUP_%"),
                )
            )
        else:
            query = query.filter(
                or_(
                    models.CommunicationEvent.message_version.like("catchup%"),
                    models.CommunicationEvent.message_type.like("CATCHUP_%"),
                )
            )

        try:
            if db.bind and db.bind.dialect.name == "postgresql":
                query = query.with_for_update(skip_locked=True)
        except Exception:
            pass

        events = query.order_by(models.CommunicationEvent.id.asc()).limit(limit).all()
        if not events:
            logger.info("[CATCHUP_RECOVERY] No pending queued catch-up events found in DB.")
            return {
                "status": "SUCCESS",
                "recovered_count": 0,
                "recovered_wa": 0,
                "recovered_em": 0,
                "skipped_count": 0,
                "recovered_event_ids": [],
            }

        logger.info(f"[CATCHUP_RECOVERY] Evaluating {len(events)} pending catch-up events from DB...")
        recovered_wa = 0
        recovered_em = 0
        skipped_count = 0
        in_flight_count = 0  # already resident in _pending_tasks — no push needed
        recovered_ids = []

        from app.services.knowledge_base import AvyKnowledgeProvider

        for ev in events:
            lead = ev.lead
            if not lead:
                ev.delivery_status = "SKIPPED_NO_LEAD"
                ev.failure_reason = "Lead record no longer exists in DB"
                db.commit()
                skipped_count += 1
                continue

            if getattr(lead, "historical_import", False):
                ev.delivery_status = "SKIPPED_HISTORICAL"
                ev.failure_reason = "Lead is marked as historical import"
                db.commit()
                skipped_count += 1
                logger.info(f"[CATCHUP_RECOVERY_SKIP] event_id={ev.id} | reason=historical_import")
                continue

            if getattr(lead, "deleted", False):
                ev.delivery_status = "SKIPPED_DELETED"
                ev.failure_reason = "Lead is marked deleted"
                db.commit()
                skipped_count += 1
                continue

            if getattr(lead, "opted_out", False) or getattr(lead, "marketing_opted_out", False):
                ev.delivery_status = "SKIPPED_OPTED_OUT"
                ev.failure_reason = "Recipient has opted out of communications"
                db.commit()
                skipped_count += 1
                logger.info(f"[CATCHUP_RECOVERY_SKIP] event_id={ev.id} | reason=opted_out")
                continue

            if getattr(lead, "handoff_active", False) or getattr(lead, "conversation_state", "") in ("HANDOFF_ACTIVE", "HANDOFF_REQUESTED"):
                ev.delivery_status = "SKIPPED_HANDOFF"
                ev.failure_reason = "Active human handoff in progress"
                db.commit()
                skipped_count += 1
                logger.info(f"[CATCHUP_RECOVERY_SKIP] event_id={ev.id} | reason=handoff_active")
                continue

            lead_status = normalize_status_key(lead.status)
            if lead_status in TERMINAL_STATUSES:
                ev.delivery_status = "SKIPPED_TERMINAL_STATUS"
                ev.failure_reason = f"Lead transitioned to terminal status '{lead_status}'"
                db.commit()
                skipped_count += 1
                logger.info(f"[CATCHUP_RECOVERY_SKIP] event_id={ev.id} | reason=terminal_status:{lead_status}")
                continue

            if ev.wamid or ev.sent_at:
                ev.delivery_status = "SENT"
                db.commit()
                skipped_count += 1
                continue

            newer_success = (
                db.query(models.CommunicationEvent)
                .filter(
                    models.CommunicationEvent.lead_id == ev.lead_id,
                    models.CommunicationEvent.channel == ev.channel,
                    models.CommunicationEvent.id != ev.id,
                    models.CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ", "sent", "delivered", "read"]),
                )
                .first()
            )
            if newer_success:
                ev.delivery_status = "SKIPPED"
                ev.failure_reason = f"Identical channel communication succeeded in event #{newer_success.id}"
                db.commit()
                skipped_count += 1
                logger.info(f"[CATCHUP_RECOVERY_SKIP] event_id={ev.id} | reason=newer_event_succeeded")
                continue

            cid = campaign_id or (
                ev.message_version.replace("catchup_", "") if ev.message_version and ev.message_version.startswith("catchup_") else DEFAULT_CAMPAIGN_ID
            )

            if ev.channel == "whatsapp":
                if lead_status in ("interested", "presentation done"):
                    ev.delivery_status = "SKIPPED_MANUAL_REVIEW"
                    ev.failure_reason = f"Current lead status '{lead_status}' has no approved WhatsApp template; requires manual review"
                    db.commit()
                    skipped_count += 1
                    logger.info(f"[CATCHUP_RECOVERY_SKIP] event_id={ev.id} | reason=manual_review_status:{lead_status}")
                    continue

                is_valid_phone, clean_phone, phone_err = validate_phone_number(lead.phone)
                if not is_valid_phone:
                    ev.delivery_status = "FAILED"
                    ev.failure_reason = f"Invalid phone format: {phone_err}"
                    db.commit()
                    skipped_count += 1
                    continue

                tmpl_name = (ev.template_name or getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")).strip()
                tmpl_params = ev.template_params
                if not tmpl_params:
                    c_name = normalize_name(lead.name) if lead.name else "there"
                    cons_name = AvyKnowledgeProvider.get_consultant_name(lead.id) or "Lokha"
                    if tmpl_name == "aa_pres_sched_day1_followup":
                        tmpl_params = [c_name, "tomorrow", "scheduled time", cons_name]
                    elif tmpl_name == "aa_call_not_picked":
                        tmpl_params = [c_name, cons_name, "our career counselor"]
                    elif tmpl_name == "aa_fee_pending_reminder":
                        tmpl_params = [c_name, "Data Analytics", "prescribed fee", "the due date", "https://analyticsavenue.in"]
                    else:
                        from app.services.meta_template_registry import MetaTemplateRegistry
                        _, tmpl_params = MetaTemplateRegistry.extract_parameters_for_template(tmpl_name, lead)
                    ev.template_params = tmpl_params
                    db.commit()

                # ── FIX: Pre-check _pending_tasks before calling push() ──────────────
                # Generate the same task key that push() would derive, and skip if the
                # event is already resident in the in-memory worker queue. This prevents
                # repeated calls to push() which would log DUP_QUEUE_PUSH_PREVENTED on
                # every poller tick while the worker is still processing the event.
                idempotency_key = ev.idempotency_key if hasattr(ev, "idempotency_key") else None
                wa_task_key = (
                    idempotency_key
                    if idempotency_key
                    else f"catchup:{cid}:{lead.id}:whatsapp_template:{tmpl_name}"
                )
                pending_tasks = getattr(outbound_q, "_pending_tasks", set())
                if wa_task_key in pending_tasks:
                    logger.info(
                        f"[CATCHUP_RECOVERY_IN_FLIGHT] event_id={ev.id} | "
                        f"channel=whatsapp | task_key={wa_task_key[:80]} | "
                        f"reason=already_in_worker_queue"
                    )
                    in_flight_count += 1
                    continue
                # ── END FIX ──────────────────────────────────────────────────────────

                payload = {
                    "lead_id": lead.id,
                    "recipient": clean_phone,
                    "phone": clean_phone,
                    "template_name": tmpl_name,
                    "template_params": tmpl_params,
                    "language": "en_US",
                    "communication_event_id": ev.id,
                    "event_id": ev.id,
                    "is_catchup_campaign": True,
                    "campaign_id": cid,
                    "queue_lane": QueueLane.CUSTOMER_META,
                    "is_recovery": True,
                    "message_type": "template",
                    "idempotency_key": wa_task_key,
                }
                req_id = f"catchup_rec_wa_{ev.id}_{cid}"
                pushed = outbound_q.push(
                    task_type="whatsapp_template",
                    payload=payload,
                    request_id=req_id,
                    priority=QueuePriority.CAMPAIGN,
                )
                if pushed:
                    recovered_wa += 1
                    recovered_ids.append(ev.id)
                    logger.info(
                        f"[CATCHUP_RECOVERY_QUEUED] event_id={ev.id} | channel=whatsapp | "
                        f"template={tmpl_name} | lead_id={lead.id} | task_key={wa_task_key[:80]}"
                    )
                else:
                    skipped_count += 1
                    logger.info(
                        f"[CATCHUP_RECOVERY_PUSH_REJECTED] event_id={ev.id} | channel=whatsapp | "
                        f"reason=push_returned_false | task_key={wa_task_key[:80]}"
                    )

            elif ev.channel == "email":
                if not validate_email(lead.email):
                    ev.delivery_status = "FAILED"
                    ev.failure_reason = "Invalid or missing email address"
                    db.commit()
                    skipped_count += 1
                    continue

                clean_email = (lead.email or "").strip().lower()

                email_type = "welcome" if lead_status == "fresh" else "status"
                subject = ev.subject or (
                    "Welcome to Analytics Avenue! Your Career in Data Begins Here"
                    if email_type == "welcome"
                    else "Profile Status Update | Analytics Avenue"
                )
                tmpl_name = ev.template_name or ("welcome.html" if email_type == "welcome" else "status.html")

                # ── FIX: Pre-check _pending_tasks before calling push() ──────────────
                idempotency_key = ev.idempotency_key if hasattr(ev, "idempotency_key") else None
                em_task_key = (
                    idempotency_key
                    if idempotency_key
                    else f"catchup:{cid}:{lead.id}:email:{tmpl_name}"
                )
                pending_tasks = getattr(outbound_q, "_pending_tasks", set())
                if em_task_key in pending_tasks:
                    logger.info(
                        f"[CATCHUP_RECOVERY_IN_FLIGHT] event_id={ev.id} | "
                        f"channel=email | task_key={em_task_key[:80]} | "
                        f"reason=already_in_worker_queue"
                    )
                    in_flight_count += 1
                    continue
                # ── END FIX ──────────────────────────────────────────────────────────

                payload = {
                    "lead_id": lead.id,
                    "recipient": clean_email,
                    "email": clean_email,
                    "candidate_name": lead.name,
                    "template_name": tmpl_name,
                    "subject": subject,
                    "email_type": email_type,
                    "communication_event_id": ev.id,
                    "event_id": ev.id,
                    "is_catchup_campaign": True,
                    "campaign_id": cid,
                    "queue_lane": QueueLane.EMAIL,
                    "is_recovery": True,
                    "message_type": ev.message_type or ("WELCOME_EMAIL" if email_type == "welcome" else "STATUS_EMAIL"),
                    "idempotency_key": em_task_key,
                }
                req_id = f"catchup_rec_em_{ev.id}_{cid}"
                pushed = outbound_q.push(
                    task_type="email",
                    payload=payload,
                    request_id=req_id,
                    priority=QueuePriority.CAMPAIGN,
                )
                if pushed:
                    recovered_em += 1
                    recovered_ids.append(ev.id)
                    logger.info(
                        f"[CATCHUP_RECOVERY_QUEUED] event_id={ev.id} | channel=email | "
                        f"template={tmpl_name} | lead_id={lead.id} | task_key={em_task_key[:80]}"
                    )
                else:
                    skipped_count += 1
                    logger.info(
                        f"[CATCHUP_RECOVERY_PUSH_REJECTED] event_id={ev.id} | channel=email | "
                        f"reason=push_returned_false | task_key={em_task_key[:80]}"
                    )

        db.commit()
        total_recovered = recovered_wa + recovered_em
        logger.info(
            f"[CATCHUP_RECOVERY_SUMMARY] recovered={total_recovered} "
            f"(wa={recovered_wa}, em={recovered_em}) | "
            f"in_flight={in_flight_count} | skipped={skipped_count} | "
            f"event_ids={recovered_ids}"
        )
        return {
            "status": "SUCCESS",
            "recovered_count": total_recovered,
            "recovered_wa": recovered_wa,
            "recovered_em": recovered_em,
            "skipped_count": skipped_count,
            "in_flight_count": in_flight_count,
            "recovered_event_ids": recovered_ids,
        }

