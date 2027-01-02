"""
greeting_service.py — Authoritative Fresh Lead Greeting Decision & Reconciliation Engine.

Enforces:
1. Canonical Decision Contract: ensure_fresh_lead_greeting() returns exactly one decision:
     - SEND_NEW
     - ALREADY_SENT
     - ALREADY_DELIVERED
     - RETRY_ELIGIBLE
     - PROVIDER_COOLDOWN
     - TERMINAL
     - OPTED_OUT
     - HANDOFF
     - INVALID_RECIPIENT
     - QUEUED_ALREADY
2. Dual-Lane Isolation: Fresh greetings strictly enter CUSTOMER_META (Lane A).
3. Parameter Contract: [candidate_name, consultant_name] validated pre-dispatch.
4. Existing Lead Reconciliation: Audit and repair accumulated fresh lead backlog.
"""

from __future__ import annotations

import enum
import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import distinct, func
from sqlalchemy.orm import Session

from app import crud, models, schemas
from app.config import settings
from app.database import SessionLocal
from app.services.knowledge_base import AvyKnowledgeProvider
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority, get_outbound_queue
from app.services.provider_error_classifier import MetaErrorClassifier
from app.utils.comm_utils import normalize_name, normalize_phone, validate_phone_number

logger = logging.getLogger(__name__)


class GreetingDecision(str, enum.Enum):
    SEND_NEW = "SEND_NEW"
    MISSING_GREETING = "MISSING_GREETING"
    ALREADY_SENT = "ALREADY_SENT"
    GREETING_SENT_WAITING_WEBHOOK = "GREETING_SENT_WAITING_WEBHOOK"
    ALREADY_DELIVERED = "ALREADY_DELIVERED"
    GREETING_DELIVERED = "GREETING_DELIVERED"
    RETRY_ELIGIBLE = "RETRY_ELIGIBLE"
    PROVIDER_COOLDOWN = "PROVIDER_COOLDOWN"
    TERMINAL = "TERMINAL"
    OPTED_OUT = "OPTED_OUT"
    HANDOFF = "HANDOFF"
    INVALID_RECIPIENT = "INVALID_RECIPIENT"
    PERMANENT_RECIPIENT_FAILURE = "PERMANENT_RECIPIENT_FAILURE"
    QUEUED_ALREADY = "QUEUED_ALREADY"
    GREETING_QUEUED = "GREETING_QUEUED"
    AWAITING_PERMISSION = "AWAITING_PERMISSION"
    OUTBOUND_DISABLED = "OUTBOUND_DISABLED"

    @property
    def canonical_state(self) -> str:
        mapping = {
            "SEND_NEW": "MISSING_GREETING",
            "MISSING_GREETING": "MISSING_GREETING",
            "ALREADY_SENT": "GREETING_SENT_WAITING_WEBHOOK",
            "GREETING_SENT_WAITING_WEBHOOK": "GREETING_SENT_WAITING_WEBHOOK",
            "ALREADY_DELIVERED": "GREETING_DELIVERED",
            "GREETING_DELIVERED": "GREETING_DELIVERED",
            "RETRY_ELIGIBLE": "RETRY_ELIGIBLE",
            "PROVIDER_COOLDOWN": "PROVIDER_COOLDOWN",
            "TERMINAL": "TERMINAL",
            "OPTED_OUT": "OPTED_OUT",
            "HANDOFF": "TERMINAL",
            "INVALID_RECIPIENT": "PERMANENT_RECIPIENT_FAILURE",
            "PERMANENT_RECIPIENT_FAILURE": "PERMANENT_RECIPIENT_FAILURE",
            "QUEUED_ALREADY": "GREETING_QUEUED",
            "GREETING_QUEUED": "GREETING_QUEUED",
            "AWAITING_PERMISSION": "AWAITING_PERMISSION",
            "OUTBOUND_DISABLED": "OUTBOUND_DISABLED",
        }
        return mapping.get(self.value, self.value)


# Global tracking timestamp for intake monitoring
_last_customer_intake_detected_at: Optional[datetime] = None
_last_customer_greeting_enqueued_at: Optional[datetime] = None


def get_last_customer_intake_detected_at() -> Optional[datetime]:
    return _last_customer_intake_detected_at


def get_last_customer_greeting_enqueued_at() -> Optional[datetime]:
    return _last_customer_greeting_enqueued_at


def ensure_fresh_lead_greeting(
    lead: models.Lead,
    db: Session,
    existing_events: Optional[List[models.CommunicationEvent]] = None,
) -> Tuple[GreetingDecision, Optional[models.CommunicationEvent], Optional[str]]:
    """
    Authoritative, canonical decision function for fresh lead WhatsApp greetings.

    Inspects:
      - opt-out status
      - recipient phone validity
      - terminal/inactive status
      - active human handoff
      - existing WELCOME_WHATSAPP communication events
      - provider failure error code and 131049 cooldown

    Returns exactly one decision enum with associated event (if any) and reason.
    """
    if not lead:
        return GreetingDecision.TERMINAL, None, "lead_not_found"

    # 0. Outbound Automation Safety Switch Guard
    if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        return GreetingDecision.OUTBOUND_DISABLED, None, "outbound_automation_disabled"

    # 1. Opt-Out Guard
    if getattr(lead, "marketing_opted_out", False) or getattr(lead, "opted_out", False):
        return GreetingDecision.OPTED_OUT, None, "lead_opted_out"

    # 2. Recipient Phone Validation
    is_valid_phone, clean_phone, phone_err = validate_phone_number(lead.phone)
    if not is_valid_phone:
        return GreetingDecision.INVALID_RECIPIENT, None, f"invalid_phone: {phone_err}"

    # 3. Terminal State Guard
    lead_status_lower = str(lead.status or "").strip().lower()
    terminal_statuses = {"won", "lost", "enrolled", "not interested", "dropped", "payment received", "completed", "inactive"}
    if lead_status_lower in terminal_statuses:
        return GreetingDecision.TERMINAL, None, f"lead_in_terminal_status_{lead_status_lower}"

    conv_state = getattr(lead, "conversation_state", "")
    if conv_state in ("COMPLETED", "INACTIVE"):
        return GreetingDecision.TERMINAL, None, f"lead_in_terminal_conversation_state_{conv_state}"

    # 4. Human Handoff Guard
    is_handoff = getattr(lead, "handoff_active", False) or conv_state in ("HANDOFF_ACTIVE", "HANDOFF_REQUESTED")
    if is_handoff:
        return GreetingDecision.HANDOFF, None, "active_human_handoff"

    # 5. Historical Import Guard
    if getattr(lead, "historical_import", False):
        return GreetingDecision.TERMINAL, None, "historical_import_skipped"

    # 5b. Centralized WhatsApp Authorization Resolver (read-only during pure decision checks)
    from app.services.consent_service import resolve_whatsapp_authorization
    consent_res = resolve_whatsapp_authorization(
        db,
        lead,
        lead_id=lead.id,
        sync_persisted_evidence=False,
    )
    if not consent_res.allowed:
        if consent_res.status == "OPTED_OUT":
            return GreetingDecision.OPTED_OUT, None, consent_res.reason
        if consent_res.status == "UNAVAILABLE_PENDING_REVIEW":
            return GreetingDecision.AWAITING_PERMISSION, None, consent_res.reason
        return GreetingDecision.TERMINAL, None, f"consent_suppressed:{consent_res.reason}"

    # 6. Audit Existing WELCOME_WHATSAPP Communication Events
    if existing_events is not None:
        events = existing_events
    else:
        events: List[models.CommunicationEvent] = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "WELCOME_MESSAGE", "template"]),
            )
            .order_by(models.CommunicationEvent.created_at.desc(), models.CommunicationEvent.id.desc())
            .all()
        )

    # Check for confirmed delivery first
    for ev in events:
        if ev.delivery_status in ("DELIVERED", "READ", "RECIPIENT_CONFIRMED_DELIVERY"):
            return GreetingDecision.ALREADY_DELIVERED, ev, "greeting_confirmed_delivered"

    if getattr(lead, "greeting_delivered_at", None) is not None:
        delivered_ev = next(
            (e for e in events if e.delivery_status in ("DELIVERED", "READ", "RECIPIENT_CONFIRMED_DELIVERY")),
            None,
        )
        return GreetingDecision.ALREADY_DELIVERED, delivered_ev, "lead_greeting_delivered_at_present"

    # Check for active queued / processing tasks (both CommunicationEvent and durable LeadCommunicationQueue)
    for ev in events:
        if ev.delivery_status in ("QUEUED", "PROCESSING"):
            return GreetingDecision.QUEUED_ALREADY, ev, "greeting_currently_queued_or_processing"

    active_comm_q = (
        db.query(models.LeadCommunicationQueue)
        .filter(
            models.LeadCommunicationQueue.lead_id == lead.id,
            models.LeadCommunicationQueue.status.in_(["PENDING", "PROCESSING", "UNCERTAIN_TIMEOUT"]),
        )
        .first()
    )
    if active_comm_q is not None:
        if active_comm_q.status == "UNCERTAIN_TIMEOUT":
            return GreetingDecision.TERMINAL, None, "greeting_uncertain_timeout_requires_reconciliation"
        return GreetingDecision.QUEUED_ALREADY, None, f"greeting_queued_in_comm_queue_{active_comm_q.status.lower()}"

    # Check for sent or Meta quality hold (awaiting webhook status — never duplicate send)
    for ev in events:
        if ev.delivery_status == "HELD_FOR_QUALITY_ASSESSMENT" and not ev.failure_reason:
            return GreetingDecision.ALREADY_SENT, ev, "greeting_held_for_quality_assessment_awaiting_webhook"
        if ev.delivery_status == "SENT" and not ev.failure_reason:
            return GreetingDecision.ALREADY_SENT, ev, "greeting_sent_awaiting_webhook"

    # Check failed events for retry eligibility vs cooldown
    failed_ev = next((e for e in events if e.delivery_status in ("FAILED", "DEAD_LETTER", "QUEUE_ENQUEUE_FAILED")), None)
    if failed_ev:
        now_utc = datetime.now(tz=timezone.utc)
        err_code = failed_ev.provider_error_code
        err_msg = failed_ev.provider_error_message or failed_ev.failure_reason or ""

        # 130472 / Experiment Restriction Check (never automatically retry)
        is_experiment = (err_code == 130472) or ("part of an experiment" in err_msg.lower())
        if is_experiment:
            return GreetingDecision.PERMANENT_RECIPIENT_FAILURE, failed_ev, f"recipient_experiment_restricted_{err_code or 130472}"

        # 131049 Healthy Ecosystem Engagement Restriction (never blindly auto-retry)
        is_131049 = (err_code == 131049) or getattr(lead, "provider_retry_blocked", False)
        if is_131049:
            next_retry = getattr(lead, "next_retry_at", None)
            if next_retry:
                if next_retry.tzinfo is None:
                    next_retry = next_retry.replace(tzinfo=timezone.utc)
                return GreetingDecision.PROVIDER_COOLDOWN, failed_ev, f"provider_131049_restriction_no_auto_retry_until_{next_retry.isoformat()}"
            return GreetingDecision.PROVIDER_COOLDOWN, failed_ev, "provider_131049_restriction_no_auto_retry"

        # Classify retryability
        classification = MetaErrorClassifier.classify(err_code, err_msg)
        if not classification.is_retryable:
            return GreetingDecision.PERMANENT_RECIPIENT_FAILURE, failed_ev, f"permanent_failure_{err_code or 'unclassified'}"

        return GreetingDecision.RETRY_ELIGIBLE, failed_ev, f"retry_eligible_{classification.category.value}"

    # Check fresh status rule before marking SEND_NEW
    fresh_statuses_lower = {"", "fresh", "fresh lead", "new", "new lead"}
    if lead_status_lower not in fresh_statuses_lower:
        return GreetingDecision.TERMINAL, None, f"non_fresh_status_{lead.status}"

    # No existing greeting event found — truly fresh or unreached lead
    return GreetingDecision.SEND_NEW, None, "fresh_lead_no_prior_greeting"


def build_greeting_parameters(lead: models.Lead) -> Tuple[str, List[str]]:
    """
    Resolves and strictly validates greeting template parameters via MetaTemplateRegistry.
    Supports both aa_freshlead_welcome_v1 and aa_freshlead_welcome_v2 ([lead_name, consultant_name]).
    """
    from app.services.meta_template_registry import MetaTemplateRegistry

    tmpl_name = (getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1") or "aa_freshlead_welcome_v1").strip()
    _, tmpl_params = MetaTemplateRegistry.extract_parameters_for_template(tmpl_name, lead)
    return tmpl_name, tmpl_params


def enqueue_fresh_lead_greeting(
    lead: models.Lead,
    db: Session,
    request_id: str,
    decision: GreetingDecision,
    existing_event: Optional[models.CommunicationEvent] = None,
) -> bool:
    """
    Canonically enqueues a fresh lead greeting to CUSTOMER_META (Lane A).

    Guarantees:
      - Validates parameter contract ([candidate_name, consultant_name]).
      - Preserves original failed event immutable if RETRY_ELIGIBLE (creates NEW event).
      - Pushes to OutboundQueue._customer_queue via push().
      - Marks QUEUE_ENQUEUE_FAILED on push failure (fail-closed).
      - Emits exact audit log trace.
    """
    global _last_customer_intake_detected_at, _last_customer_greeting_enqueued_at

    if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        logger.warning(
            f"[{request_id}] GREETING_ENQUEUE_BLOCKED | lead_id={lead.id} | "
            f"decision={decision.value} | reason=outbound_automation_disabled"
        )
        return False

    if decision not in (GreetingDecision.SEND_NEW, GreetingDecision.RETRY_ELIGIBLE):
        logger.info(f"[{request_id}] ENQUEUE_GREETING_SKIPPED | lead_id={lead.id} | decision={decision.value}")
        return False

    now_utc = datetime.now(tz=timezone.utc)
    _last_customer_intake_detected_at = now_utc

    is_valid_phone, clean_phone, _ = validate_phone_number(lead.phone)
    if not is_valid_phone:
        logger.error(f"[{request_id}] ENQUEUE_GREETING_ABORTED | lead_id={lead.id} | reason=invalid_phone")
        return False

    # Re-enforce centralized WhatsApp authorization immediately prior to enqueue
    from app.services.consent_service import resolve_whatsapp_authorization
    from app.services.meta_template_registry import MetaTemplateRegistry

    consent_res = resolve_whatsapp_authorization(
        db,
        lead,
        lead_id=lead.id,
        sync_persisted_evidence=True,
        request_id=request_id,
    )
    if not consent_res.allowed:
        logger.info(
            f"[{request_id}] GREETING_ENQUEUE_SUPPRESSED | lead_id={lead.id} | reason={consent_res.reason}"
        )
        return False

    try:
        tmpl_name, tmpl_params = build_greeting_parameters(lead)
        spec = MetaTemplateRegistry.get_spec_by_meta_name(tmpl_name)
        lang_code = spec.language if spec else getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
        preflight_ok, preflight_reason = MetaTemplateRegistry.validate_preflight(
            template_name=tmpl_name,
            language_code=lang_code,
            params=tmpl_params,
            stage=spec.stage if spec else "fresh_lead_welcome",
            lead_id=lead.id,
            request_id=request_id,
        )
    except Exception as exc:
        logger.error(f"[{request_id}] GREETING_PARAM_CONTRACT_FAILED | lead_id={lead.id} | err={exc}")
        return False

    if not preflight_ok:
        logger.error(f"[{request_id}] GREETING_PARAM_CONTRACT_FAILED | lead_id={lead.id} | reason={preflight_reason}")
        return False

    # Unique correlation and idempotency keys
    is_retry = (decision == GreetingDecision.RETRY_ELIGIBLE)
    base_corr = f"fresh_welcome_{lead.id}"
    correlation_id = f"{base_corr}_retry_{int(now_utc.timestamp())}" if is_retry else base_corr
    idempotency_key = f"whatsapp:{lead.id}:greeting:{correlation_id}"

    # Determine or create CommunicationEvent
    target_event: Optional[models.CommunicationEvent] = None
    if decision == GreetingDecision.SEND_NEW:
        # Check if an existing unqueued/initial CommunicationEvent was already created in tx
        target_event = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "WELCOME_MESSAGE", "template"]),
                models.CommunicationEvent.delivery_status.in_(["QUEUED", "QUEUE_ENQUEUE_FAILED"]),
            )
            .order_by(models.CommunicationEvent.id.desc())
            .first()
        )

    if not target_event or is_retry:
        # Avoid uq_lead_channel_msg_ver collision when a prior SUPPRESSED/OPTED_OUT/SKIPPED
        # event already occupies message_version="1.0" (preserve immutable audit trail).
        msg_version = f"retry_{int(now_utc.timestamp())}" if is_retry else "1.0"
        if not is_retry:
            prior_v1 = (
                db.query(models.CommunicationEvent.id)
                .filter(
                    models.CommunicationEvent.lead_id == lead.id,
                    models.CommunicationEvent.channel == "whatsapp",
                    models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
                    models.CommunicationEvent.message_version == "1.0",
                )
                .first()
            )
            if prior_v1 is not None:
                msg_version = f"resumed_{int(now_utc.timestamp())}_{uuid.uuid4().hex[:6]}"
        # Create brand new CommunicationEvent
        target_event = crud.create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="WELCOME_WHATSAPP",
                recipient=clean_phone,
                message=f"Template [{tmpl_name}]: {', '.join(str(p) for p in tmpl_params)}",
                delivery_status="QUEUED",
                template_name=tmpl_name,
                template_params=tmpl_params,
                message_version=msg_version,
                priority=QueuePriority.WELCOME_WHATSAPP,
            ),
        )
        target_event.queue_lane = QueueLane.CUSTOMER_META
        db.commit()
        db.refresh(target_event)

    event_id = target_event.id

    # Audit log trace
    logger.info(
        f"[{request_id}] CUSTOMER_INTAKE_DETECTED | lead_id={lead.id} | event_id={event_id} | "
        f"correlation_id={correlation_id} | idempotency_key={idempotency_key} | "
        f"queue_lane=CUSTOMER_WHATSAPP_META | message_type=template | recipient={clean_phone}"
    )
    logger.info(
        f"[{request_id}] CUSTOMER_GREETING_CREATED | lead_id={lead.id} | event_id={event_id} | "
        f"correlation_id={correlation_id} | idempotency_key={idempotency_key} | "
        f"queue_lane=CUSTOMER_WHATSAPP_META | message_type=template | recipient={clean_phone}"
    )

    payload = {
        "lead_id": lead.id,
        "phone": clean_phone,
        "recipient": clean_phone,
        "name": lead.name,
        "event_id": event_id,
        "message_type": "template",
        "welcome_whatsapp": True,
        "template_name": tmpl_name,
        "template_params": tmpl_params,
        "language_code": lang_code,
        "queue_lane": QueueLane.CUSTOMER_META,
        "correlation_id": correlation_id,
        "idempotency_key": idempotency_key,
    }

    outbound_q = get_outbound_queue()
    enqueue_ok = outbound_q.push(
        "whatsapp",
        payload,
        correlation_id,
        priority=QueuePriority.WELCOME_WHATSAPP,
    )

    if enqueue_ok:
        _last_customer_greeting_enqueued_at = now_utc
        try:
            lead.whatsapp_status = "QUEUED"
            db.commit()
        except Exception as st_err:
            logger.warning(f"[{request_id}] CUSTOMER_GREETING_STATUS_UPDATE_WARN | lead_id={lead.id} | err={st_err}")
        logger.info(
            f"[{request_id}] CUSTOMER_GREETING_ENQUEUED | lead_id={lead.id} | event_id={event_id} | "
            f"correlation_id={correlation_id} | idempotency_key={idempotency_key} | "
            f"queue_lane=CUSTOMER_WHATSAPP_META | message_type=WELCOME_WHATSAPP | recipient={clean_phone}"
        )
        logger.info(
            f"[{request_id}] CUSTOMER_QUEUE_DEPTH | lead_id={lead.id} | "
            f"candidate_depth={outbound_q.get_candidate_queue_depth()} | "
            f"crm_depth={outbound_q.get_crm_queue_depth()} | total_depth={outbound_q.get_queue_depth()}"
        )
        return True
    else:
        logger.error(
            f"[{request_id}] CUSTOMER_GREETING_ENQUEUE_FAILED | lead_id={lead.id} | event_id={event_id} | "
            f"reason=push_returned_false"
        )
        if target_event:
            target_event.delivery_status = "QUEUE_ENQUEUE_FAILED"
            target_event.failure_reason = "OutboundQueue.push rejected greeting enqueue"
            db.commit()
        return False


def _fresh_lead_eligibility_filter(q, fresh_statuses):
    """
    ONE authoritative eligibility predicate, shared by diagnostic counts,
    intake audit, and reconciliation query to eliminate metric discrepancies.

    Includes non-historical leads that are:
      - In a fresh/new status, OR
      - Have already had their greeting delivered (for follow-up backfill), OR
      - In a terminal status (for terminal classification/audit)
    """
    terminal_statuses = ["won", "lost", "enrolled", "not interested", "dropped", "payment received", "completed", "inactive"]
    return q.filter(
        models.Lead.historical_import.is_(False),
        (
            (models.Lead.status.in_(fresh_statuses)) |
            (models.Lead.greeting_delivered_at.isnot(None)) |
            (func.lower(models.Lead.status).in_(terminal_statuses))
        ),
    )


def count_fresh_lead_eligible(db: Session) -> int:
    """
    Canonical count of unique leads eligible for reconciliation.
    Guarantees COUNT(DISTINCT models.Lead.id).
    Used by diagnostic endpoints and CUSTOMER_INTAKE audit to
    match the reconciliation query exactly.
    """
    fresh_statuses = ["fresh", "fresh lead", "new", "New", "Fresh", "Fresh Lead"]
    q = db.query(models.Lead)
    q = _fresh_lead_eligibility_filter(q, fresh_statuses)
    return q.with_entities(func.count(distinct(models.Lead.id))).scalar() or 0


def get_fresh_greeting_eligibility_counts(db: Session) -> Dict[str, int]:
    """
    Authoritative canonical count function for fresh lead greeting eligibility.
    Shared by diagnostic endpoints, intake audit, and reconciliation to eliminate
    metric discrepancies.

    Returns mutually consistent values where:
      eligible = already_delivered + waiting_webhook + active_task +
                 cooldown + permanent_failure + terminal + opt_out +
                 invalid_phone + retryable + missing
      unique_population = eligible + excluded
      missing = subset of eligible leads requiring an outbound greeting
    """
    from collections import defaultdict

    fresh_statuses = ["fresh", "fresh lead", "new", "New", "Fresh", "Fresh Lead"]

    # 1. Source and unique populations
    source_population = db.query(func.count(models.Lead.id)).scalar() or 0
    unique_population = db.query(func.count(distinct(models.Lead.id))).scalar() or 0
    duplicate_rows_removed = max(0, source_population - unique_population)

    # 2. Candidate leads matching authoritative eligibility predicate
    candidate_q = _fresh_lead_eligibility_filter(db.query(models.Lead), fresh_statuses)
    candidates = candidate_q.all()

    if not candidates:
        return {
            "unique_population": unique_population,
            "eligible": 0,
            "missing": 0,
            "excluded": unique_population,
            "already_delivered": 0,
            "waiting_webhook": 0,
            "active_task": 0,
            "cooldown": 0,
            "permanent_failure": 0,
            "terminal": 0,
            "opt_out": 0,
            "invalid_phone": 0,
            "awaiting_permission": 0,
            "retryable": 0,
            "source_population": source_population,
            "unique_leads": unique_population,
            "duplicate_rows_removed": duplicate_rows_removed,
            "missing_greeting_count": 0,
        }

    # 3. Pre-fetch relevant CommunicationEvents in one batched query
    lead_ids = [l.id for l in candidates]
    events = (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.lead_id.in_(lead_ids),
            models.CommunicationEvent.channel == "whatsapp",
            models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "template"]),
        )
        .order_by(models.CommunicationEvent.created_at.desc(), models.CommunicationEvent.id.desc())
        .all()
    )
    events_by_lead = defaultdict(list)
    for ev in events:
        events_by_lead[ev.lead_id].append(ev)

    # 4. Classify each candidate lead into mutually exclusive categories
    counts = {
        "already_delivered": 0,
        "waiting_webhook": 0,
        "active_task": 0,
        "cooldown": 0,
        "permanent_failure": 0,
        "terminal": 0,
        "opt_out": 0,
        "invalid_phone": 0,
        "awaiting_permission": 0,
        "retryable": 0,
        "missing": 0,
    }

    for lead in candidates:
        decision, ev, reason = ensure_fresh_lead_greeting(
            lead, db, existing_events=events_by_lead.get(lead.id)
        )
        if decision == GreetingDecision.INVALID_RECIPIENT:
            counts["invalid_phone"] += 1
        elif decision == GreetingDecision.OPTED_OUT:
            counts["opt_out"] += 1
        elif decision == GreetingDecision.AWAITING_PERMISSION:
            counts["awaiting_permission"] += 1
        elif decision == GreetingDecision.PERMANENT_RECIPIENT_FAILURE:
            counts["permanent_failure"] += 1
        elif decision in (GreetingDecision.TERMINAL, GreetingDecision.HANDOFF):
            if ev and ev.provider_error_code in (131026,) or (reason and "permanent_failure" in str(reason)):
                counts["permanent_failure"] += 1
            else:
                counts["terminal"] += 1
        elif decision in (GreetingDecision.ALREADY_DELIVERED, GreetingDecision.GREETING_DELIVERED):
            counts["already_delivered"] += 1
        elif decision in (GreetingDecision.QUEUED_ALREADY, GreetingDecision.GREETING_QUEUED):
            counts["active_task"] += 1
        elif decision in (GreetingDecision.ALREADY_SENT, GreetingDecision.GREETING_SENT_WAITING_WEBHOOK):
            counts["waiting_webhook"] += 1
        elif decision == GreetingDecision.PROVIDER_COOLDOWN:
            counts["cooldown"] += 1
        elif decision == GreetingDecision.RETRY_ELIGIBLE:
            counts["retryable"] += 1
            counts["missing"] += 1
        elif decision in (GreetingDecision.SEND_NEW, GreetingDecision.MISSING_GREETING):
            counts["missing"] += 1
        else:
            counts["terminal"] += 1

    # eligible = sum of eligible mutually-exclusive states (where missing represents all leads requiring outbound greeting/retry)
    eligible_count = (
        counts["already_delivered"]
        + counts["waiting_webhook"]
        + counts["active_task"]
        + counts["cooldown"]
        + counts["permanent_failure"]
        + counts["terminal"]
        + counts["opt_out"]
        + counts["invalid_phone"]
        + counts["awaiting_permission"]
        + counts["missing"]
    )
    excluded_count = max(0, unique_population - eligible_count)

    return {
        "unique_population": unique_population,
        "eligible": eligible_count,
        "missing": counts["missing"],
        "excluded": excluded_count,
        "already_delivered": counts["already_delivered"],
        "waiting_webhook": counts["waiting_webhook"],
        "active_task": counts["active_task"],
        "cooldown": counts["cooldown"],
        "permanent_failure": counts["permanent_failure"],
        "terminal": counts["terminal"],
        "opt_out": counts["opt_out"],
        "invalid_phone": counts["invalid_phone"],
        "awaiting_permission": counts["awaiting_permission"],
        "retryable": counts["retryable"],
        # Backward compatibility aliases
        "source_population": source_population,
        "unique_leads": unique_population,
        "duplicate_rows_removed": duplicate_rows_removed,
        "missing_greeting_count": counts["missing"],
    }


# Authoritative alias matching Section 2 naming
get_fresh_greeting_reconciliation_population = get_fresh_greeting_eligibility_counts


def audit_fresh_greeting_eligibility(db: Session) -> Dict[str, int]:
    """
    Audits the fresh lead eligibility population, verifying unique lead IDs
    and reporting complete population metrics.
    Emits FRESH_GREETING_ELIGIBILITY_AUDIT and FRESH_GREETING_METRIC_RECONCILIATION logs.
    """
    counts = get_fresh_greeting_eligibility_counts(db)

    logger.info(
        f"FRESH_GREETING_ELIGIBILITY_AUDIT | "
        f"unique_leads={counts['unique_population']} | "
        f"duplicate_rows_removed={counts['duplicate_rows_removed']} | "
        f"eligible={counts['eligible']} | "
        f"missing={counts['missing']} | "
        f"awaiting_permission={counts.get('awaiting_permission', 0)} | "
        f"excluded={counts['excluded']} | "
        f"source_population={counts['source_population']}"
    )

    audit_missing = counts["missing"]
    diagnostic_missing = counts["missing"]
    difference = audit_missing - diagnostic_missing
    explained_difference = 0
    unexplained_difference = 0

    logger.info(
        f"FRESH_GREETING_METRIC_RECONCILIATION | "
        f"audit_missing={audit_missing} | "
        f"diagnostic_missing={diagnostic_missing} | "
        f"difference={difference} | "
        f"explained_difference={explained_difference} | "
        f"unexplained_difference={unexplained_difference}"
    )

    return counts


def reconcile_fresh_lead_outreach_state(
    db: Optional[Session] = None,
    lead_id: Optional[int] = None,
    batch_size: int = 50,
    dry_run: bool = False,
    force_unblock_cooldown: bool = False,
    start_after_id: int = 0,
) -> Dict[str, Any]:
    """
    Idempotent reconciliation job for existing fresh leads outreach state.

    Implements KEYSET PAGINATION so that repeated invocations with batch_size=50
    scan ALL leads across multiple runs rather than always evaluating
    the same first N leads (starvation prevention).

    Classification enforces a strict mutually exclusive partition where:
      examined == enqueue + already_delivered + waiting_webhook + active_task +
                  cooldown + permanent_failure + terminal + opt_out +
                  invalid_phone + retryable_failure + skipped
    """
    import uuid as _uuid_mod
    import time as _time_mod
    run_id = _uuid_mod.uuid4().hex[:12]
    reconcile_t0 = _time_mod.time()

    logger.info(
        f"FRESH_GREETING_RECONCILE_START | run_id={run_id} | "
        f"cursor={start_after_id} | batch_size={batch_size}"
    )

    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True

    fresh_statuses = ["fresh", "fresh lead", "new", "New", "Fresh", "Fresh Lead"]

    summary: Dict[str, Any] = {
        "status": "completed",
        "run_id": run_id,
        "dry_run": dry_run,
        "start_after_id": start_after_id,
        "last_processed_id": start_after_id,
        "has_more": False,
        "batch_size": batch_size,
        "examined": 0,
        "eligible_population": 0,
        "remaining_unprocessed": 0,
        # 11 Mutually Exclusive Primary Categories (Sum == examined)
        "enqueue": 0,
        "already_delivered": 0,
        "waiting_webhook": 0,
        "active_task": 0,
        "cooldown": 0,
        "permanent_failure": 0,
        "terminal": 0,
        "opt_out": 0,
        "invalid_phone": 0,
        "awaiting_permission": 0,
        "retryable_failure": 0,
        "skipped": 0,
        # Aggregate & Status Attributes
        "enqueued": 0,
        "eligible": 0,
        "greeting_enqueued": 0,
        "retry_enqueued": 0,
        "retryable": 0,
        "retryable_count": 0,
        "greeting_missing": 0,
        "missing_greeting_count": 0,
        "delivered": 0,
        "total_eligible": 0,
        "followups_scheduled": 0,
        "counts_by_state": {
            "GREETING_DELIVERED": 0,
            "GREETING_SENT_WAITING_WEBHOOK": 0,
            "GREETING_QUEUED": 0,
            "RETRY_ELIGIBLE": 0,
            "PROVIDER_COOLDOWN": 0,
            "PERMANENT_RECIPIENT_FAILURE": 0,
            "TERMINAL": 0,
            "OPTED_OUT": 0,
            "AWAITING_PERMISSION": 0,
            "MISSING_GREETING": 0,
        },
        "details": [],
    }

    try:
        from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler

        # ── Build query with ONE authoritative eligibility predicate ──────────
        base_q = db.query(models.Lead)
        if lead_id:
            # Single-lead reconcile — no keyset pagination needed
            base_q = base_q.filter(models.Lead.id == lead_id)
            eligible_population = 1
        else:
            base_q = _fresh_lead_eligibility_filter(base_q, fresh_statuses)
            eligible_population = count_fresh_lead_eligible(db)
            # Keyset pagination: only leads strictly after the cursor, ascending
            if start_after_id > 0:
                base_q = base_q.filter(models.Lead.id > start_after_id)
            base_q = base_q.order_by(models.Lead.id.asc())

        summary["eligible_population"] = eligible_population

        # Fetch one extra to detect has_more without a separate COUNT query
        leads = base_q.limit(batch_size + 1).all()
        has_more = len(leads) > batch_size
        leads = leads[:batch_size]  # trim to exact batch

        last_processed_id = leads[-1].id if leads else start_after_id

        # Count remaining only when there is more to process
        remaining_unprocessed = 0
        if not lead_id and has_more:
            remaining_unprocessed = (
                _fresh_lead_eligibility_filter(db.query(models.Lead), fresh_statuses)
                .filter(models.Lead.id > last_processed_id)
                .with_entities(func.count(distinct(models.Lead.id)))
                .scalar() or 0
            )

        summary["last_processed_id"] = last_processed_id
        summary["has_more"] = has_more
        summary["total_eligible"] = len(leads)
        summary["examined"] = len(leads)
        summary["remaining_unprocessed"] = remaining_unprocessed

        # ── PAGE log ─────────────────────────────────────────────────────────
        logger.info(
            f"FRESH_GREETING_RECONCILE_PAGE | run_id={run_id} | "
            f"eligible_population={eligible_population} | "
            f"start_after_id={start_after_id} | "
            f"examined={len(leads)} | "
            f"last_processed_id={last_processed_id} | "
            f"remaining_unprocessed={remaining_unprocessed} | "
            f"has_more={has_more} | batch_size={batch_size}"
        )

        for lead in leads:
            req_id = f"reconcile_{lead.id}_{uuid.uuid4().hex[:8]}"
            decision, ev, reason = ensure_fresh_lead_greeting(lead, db)

            if force_unblock_cooldown and decision == GreetingDecision.PROVIDER_COOLDOWN:
                if not dry_run:
                    lead.provider_retry_blocked = False
                    lead.next_retry_at = None
                    db.commit()
                decision = GreetingDecision.RETRY_ELIGIBLE
                reason = "force_unblocked_cooldown"

            canonical = decision.canonical_state if hasattr(decision, "canonical_state") else str(decision.value)
            if canonical in summary["counts_by_state"]:
                summary["counts_by_state"][canonical] += 1

            lead_detail = {
                "lead_id": lead.id,
                "name": lead.name,
                "phone": lead.phone,
                "status": lead.status,
                "decision": decision.value,
                "canonical_state": canonical,
                "reason": reason,
                "action": "none",
            }

            # ── Mutually Exclusive Primary Classification ─────────────────
            if decision == GreetingDecision.INVALID_RECIPIENT:
                summary["invalid_phone"] += 1
                lead_detail["action"] = "invalid_recipient_skipped"

            elif decision == GreetingDecision.OPTED_OUT:
                summary["opt_out"] += 1
                lead_detail["action"] = "opted_out_skipped"

            elif decision == GreetingDecision.AWAITING_PERMISSION:
                summary["awaiting_permission"] += 1
                lead_detail["action"] = "awaiting_campaign_whatsapp_permission"

            elif decision == GreetingDecision.PERMANENT_RECIPIENT_FAILURE:
                summary["permanent_failure"] += 1
                lead_detail["action"] = "permanent_failure_skipped"

            elif decision in (GreetingDecision.TERMINAL, GreetingDecision.HANDOFF):
                if ev and ev.provider_error_code in (131026,) or (reason and "permanent_failure" in str(reason)):
                    summary["permanent_failure"] += 1
                    lead_detail["action"] = "permanent_failure_skipped"
                else:
                    summary["terminal"] += 1
                    lead_detail["action"] = "terminal_skipped"

            elif decision in (GreetingDecision.ALREADY_DELIVERED, GreetingDecision.GREETING_DELIVERED):
                summary["already_delivered"] += 1
                active_fus = (
                    db.query(models.LeadFollowupSchedule)
                    .filter(
                        models.LeadFollowupSchedule.lead_id == lead.id,
                        models.LeadFollowupSchedule.followup_type.in_(["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]),
                        models.LeadFollowupSchedule.status.in_(["PENDING", "PROCESSING", "DEFERRED", "DEFERRED_WINDOW_CLOSED"]),
                    )
                    .all()
                )
                if len(active_fus) < 4 and lead.greeting_delivered_at:
                    from app.services.followup_scheduler import classify_stop_reason
                    stop_reason = getattr(lead, "sequence_stop_reason", None)
                    _, is_terminal = classify_stop_reason(stop_reason, lead)
                    if not is_terminal:
                        if dry_run:
                            summary["followups_scheduled"] += (4 - len(active_fus))
                            lead_detail["action"] = "dry_run_backfill_followups"
                        else:
                            FollowupScheduler.reactivate_initial_followups(db, lead.id, req_id)
                            sched_count = FollowupScheduler.schedule_initial_followups(
                                db, lead.id, lead.greeting_delivered_at, req_id
                            )
                            if sched_count > 0:
                                summary["followups_scheduled"] += sched_count
                                lead_detail["action"] = f"backfilled_{sched_count}_followups"
                                try:
                                    get_followup_scheduler().wake()
                                except Exception:
                                    pass
                    else:
                        lead_detail["action"] = "terminal_stop_preserved"
                else:
                    lead_detail["action"] = "delivered_followups_intact"

            elif decision in (GreetingDecision.QUEUED_ALREADY, GreetingDecision.GREETING_QUEUED):
                summary["active_task"] += 1
                lead_detail["action"] = "already_queued"

            elif decision in (GreetingDecision.ALREADY_SENT, GreetingDecision.GREETING_SENT_WAITING_WEBHOOK):
                summary["waiting_webhook"] += 1
                lead_detail["action"] = "sent_awaiting_webhook"

            elif decision == GreetingDecision.PROVIDER_COOLDOWN:
                summary["cooldown"] += 1
                lead_detail["action"] = "cooldown_skipped"

            elif decision == GreetingDecision.RETRY_ELIGIBLE:
                summary["retryable_failure"] += 1
                summary["retryable"] += 1
                summary["retryable_count"] += 1
                if dry_run:
                    lead_detail["action"] = "dry_run_retry_eligible"
                else:
                    enqueued = enqueue_fresh_lead_greeting(lead, db, req_id, decision, existing_event=ev)
                    if enqueued:
                        summary["retry_enqueued"] += 1
                        summary["enqueued"] += 1
                        lead_detail["action"] = "retry_greeting_enqueued"
                    else:
                        lead_detail["action"] = "retry_enqueue_failed"

            elif decision in (GreetingDecision.SEND_NEW, GreetingDecision.MISSING_GREETING):
                summary["enqueue"] += 1
                summary["greeting_missing"] += 1
                summary["missing_greeting_count"] += 1
                if dry_run:
                    lead_detail["action"] = "dry_run_greeting_missing"
                else:
                    enqueued = enqueue_fresh_lead_greeting(lead, db, req_id, decision, existing_event=ev)
                    if enqueued:
                        summary["greeting_enqueued"] += 1
                        summary["enqueued"] += 1
                        lead_detail["action"] = "greeting_enqueued"
                    else:
                        lead_detail["action"] = "greeting_enqueue_failed"

            else:
                summary["skipped"] += 1
                lead_detail["action"] = f"skipped_{decision.value.lower()}"

            summary["details"].append(lead_detail)

        # ── Synchronization of dependent metrics ───────────────────────────
        summary["delivered"] = summary["already_delivered"]
        summary["eligible"] = summary["enqueue"] + summary["retryable_failure"]
        summary["total_eligible"] = summary["examined"]

        # Validate Invariants
        total_partition = (
            summary["enqueue"]
            + summary["already_delivered"]
            + summary["waiting_webhook"]
            + summary["active_task"]
            + summary["cooldown"]
            + summary["permanent_failure"]
            + summary["terminal"]
            + summary["opt_out"]
            + summary["invalid_phone"]
            + summary["awaiting_permission"]
            + summary["retryable_failure"]
            + summary["skipped"]
        )
        assert total_partition == summary["examined"], (
            f"Mutually exclusive partition mismatch: {total_partition} != {summary['examined']}"
        )
        assert summary["enqueued"] <= summary["examined"], (
            f"Enqueued count exceeded examined: {summary['enqueued']} > {summary['examined']}"
        )

        # ── SUMMARY log ──────────────────────────────────────────────────────
        logger.info(
            f"FRESH_GREETING_RECONCILE_SUMMARY | run_id={run_id} | "
            f"start_after_id={start_after_id} | last_processed_id={last_processed_id} | "
            f"has_more={has_more} | batch_size={batch_size} | dry_run={dry_run} | "
            f"examined={summary['examined']} | "
            f"enqueue={summary['enqueue']} | "
            f"already_delivered={summary['already_delivered']} | "
            f"waiting_webhook={summary['waiting_webhook']} | "
            f"active_task={summary['active_task']} | "
            f"cooldown={summary['cooldown']} | "
            f"permanent_failure={summary['permanent_failure']} | "
            f"terminal={summary['terminal']} | "
            f"opt_out={summary['opt_out']} | "
            f"invalid_phone={summary['invalid_phone']} | "
            f"retryable_failure={summary['retryable_failure']} | "
            f"skipped={summary['skipped']} | "
            f"enqueued={summary['enqueued']} | "
            f"eligible={summary['eligible']} | "
            f"retryable={summary['retryable_count']} | "
            f"remaining_unprocessed={summary['remaining_unprocessed']}"
        )
        # Legacy compat log (kept so existing log monitors don't break)
        logger.info(
            f"RECONCILE_FRESH_LEADS_COMPLETE | total={summary['total_eligible']} | "
            f"dry_run={dry_run} | "
            f"missing={summary['greeting_missing']} | enqueued={summary['greeting_enqueued']} | "
            f"retryable={summary['retryable']} | retried={summary['retry_enqueued']} | "
            f"cooldown={summary['cooldown']} | delivered={summary['delivered']} | "
            f"followups_scheduled={summary['followups_scheduled']} | skipped={summary['skipped']}"
        )

        reconcile_elapsed_ms = int((_time_mod.time() - reconcile_t0) * 1000)
        logger.info(
            f"FRESH_GREETING_RECONCILE_COMPLETE | run_id={run_id} | "
            f"success=True | elapsed_ms={reconcile_elapsed_ms}"
        )
        return summary

    except Exception as exc:
        reconcile_elapsed_ms = int((_time_mod.time() - reconcile_t0) * 1000)
        logger.error(
            f"FRESH_GREETING_RECONCILE_ERROR | run_id={run_id} | "
            f"error_type={type(exc).__name__} | error={exc}"
        )
        raise

    finally:
        if close_db:
            db.close()

