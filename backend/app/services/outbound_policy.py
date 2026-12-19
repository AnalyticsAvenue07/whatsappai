"""
Outbound Message Policy & Notification Decision Engine.

Enforces centralized rules:
1. Source validation (allowed modules, email workflow isolation).
2. Recipient validation (phone formats, group guards).
3. Channel validation.
4. Notification eligibility (via NotificationEligibility).
5. Duplicate suppression (sliding time cache).
6. Rate limiting (max messages per sliding window).
7. Idempotency (composed keys).
8. Consistent classification.

Logs all outbound state transitions to structured JSON format.
"""

from __future__ import annotations
import hashlib
import logging
import re
import time
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy.orm import Session
from sqlalchemy import or_

from app import crud, models
from app.config import settings
from app.utils.structured_logger import get_logger

logger = get_logger("outbound_policy")

# In-memory deduplication cache: maps (recipient, msg_hash) -> timestamp
_SENT_DEDUP_CACHE: Dict[Tuple[str, str], float] = {}

# In-memory sliding window rate limits: maps phone -> list of timestamps
_RECIPIENT_RATE_LIMITS: Dict[str, List[float]] = {}

class MessageCategory(str, Enum):
    AI_REPLY = "AI_REPLY"
    USER_REPLY = "USER_REPLY"
    CRM_NOTIFICATION = "CRM_NOTIFICATION"
    HUMAN_HANDOFF_ALERT = "HUMAN_HANDOFF_ALERT"
    PIPELINE_FAILURE_ALERT = "PIPELINE_FAILURE_ALERT"
    WELCOME_MESSAGE = "WELCOME_MESSAGE"
    CAMPAIGN = "CAMPAIGN"
    FOLLOW_UP = "FOLLOW_UP"
    MANUAL = "MANUAL"


_PROACTIVE_CAMPAIGN_MODULES = frozenset({
    "campaign_scheduler",
    "followup_scheduler",
    "follow_up_scheduler",
    "lead_processor",
    "awareness_email_scheduler",
    "catchup_campaign_service",
    "historical_telecrm_campaign_service",
})

class OutboundPolicyManager:
    @classmethod
    def log_outbound_state(
        cls,
        event_type: str,
        correlation_id: str,
        conversation_id: str,
        lead_id: Optional[int],
        phone_or_group: str,
        category: MessageCategory,
        trigger_source: str,
        originating_module: str,
        queue_id: Optional[int],
        retry_count: int,
        idempotency_key: Optional[str],
        delivery_status: str,
        details: Optional[str] = None
    ) -> None:
        """Emits a structured JSON log for outbound lifecycle observability."""
        logger.info(
            event_type,
            correlation_id=correlation_id,
            conversation_id=conversation_id,
            lead_id=lead_id or 0,
            phone_or_group=phone_or_group,
            message_category=category.value if isinstance(category, MessageCategory) else str(category),
            trigger_source=trigger_source or "unknown",
            originating_module=originating_module,
            queue_id=queue_id or 0,
            retry_count=retry_count,
            idempotency_key=idempotency_key or "none",
            delivery_status=delivery_status,
            details=details or ""
        )

    @classmethod
    def validate_and_log_outbound(
        cls,
        db: Session,
        to: str,
        message: str,
        category: MessageCategory,
        originating_module: str,
        request_id: str,
        lead_id: Optional[int] = None,
        trigger_source: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        queue_id: Optional[int] = None,
        retry_count: int = 0,
        correlation_id: Optional[str] = None,
        intent: Optional[str] = None,
        requirements: Optional[List[Any]] = None,
        answer_source: Optional[str] = None,
        evidence_ids: Optional[List[str]] = None,
        final_response_contract: Optional[Dict[str, Any]] = None,
        inbound_wamid: Optional[str] = None,
        has_inbound_context: Optional[bool] = None,
    ) -> Tuple[bool, str]:
        """
        Validates outgoing messages against Centralized Outbound Policy.
        Returns: (is_valid: bool, reason_description: str)
        """
        phone_or_group = to or "unknown"
        correlation_id = correlation_id or request_id or f"out_{int(time.time())}"
        conversation_id = phone_or_group
        lead = None

        # Resolve lead details if lead_id is provided
        if lead_id:
            lead = crud.get_lead(db, lead_id)
            if lead and lead.phone:
                conversation_id = lead.phone

        # Log requested state
        cls.log_outbound_state(
            event_type="OUTBOUND_REQUESTED",
            correlation_id=correlation_id,
            conversation_id=conversation_id,
            lead_id=lead_id,
            phone_or_group=phone_or_group,
            category=category,
            trigger_source=trigger_source or "inbound_event",
            originating_module=originating_module,
            queue_id=queue_id,
            retry_count=retry_count,
            idempotency_key=idempotency_key,
            delivery_status="REQUESTED"
        )

        # ── 1. Source Validation ──
        allowed_modules = {
            "ai_gateway",
            "message_handler",
            "message_handler_watchdog",
            "lead_processor",
            "campaign_scheduler",
            "handoff_lifecycle",
            "langgraph_orchestrator",
            "webhooks",
            "telecrm_service",
            "manual_api",
            "outbound_queue",
            "whatsapp_pacing_scheduler",
            "followup_scheduler",
            "follow_up_scheduler",
            "followup_arbiter",
        }
        if originating_module not in allowed_modules:
            reason = f"Unauthorized originating module: {originating_module}"
            cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
            return False, reason

        # Lead-level source validation (e.g. Email isolation)
        if lead and lead.source:
            is_email_lead = lead.source.lower() == "email"
            if is_email_lead:
                # Email workflows never generate WhatsApp unless explicitly configured or genuine consultation request
                is_allowed_by_config = getattr(settings, "ALLOW_EMAIL_LEAD_WHATSAPP", False)
                is_consultation_request = lead.conversation_state == "CONSULTATION" and category in (MessageCategory.HUMAN_HANDOFF_ALERT, MessageCategory.CRM_NOTIFICATION)
                
                if not (is_allowed_by_config or is_consultation_request):
                    reason = f"Email lead isolated from WhatsApp. State={lead.conversation_state}, Config ALLOW_EMAIL_LEAD_WHATSAPP={is_allowed_by_config}"
                    cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
                    return False, reason

        # ── 2. Recipient & Channel Validation ──
        valid_crm_groups = {
            settings.CRM_NEW_LEAD_GROUP.strip().lower(),
            settings.CRM_UPDATES_GROUP.strip().lower(),
            settings.CRM_UPDATES_GROUP_NAME.strip().lower(),
            settings.CRM_TESTING_GROUP_NAME.strip().lower(),
            settings.CRM_TESTING_GROUP_JID.strip().lower(),
        }
        dest_clean = phone_or_group.strip().lower()
        is_group = "@g.us" in dest_clean or dest_clean in valid_crm_groups
        
        if is_group:
            # CRM group must ONLY receive operational notifications
            allowed_group_categories = {
                MessageCategory.CRM_NOTIFICATION,
                MessageCategory.HUMAN_HANDOFF_ALERT,
                MessageCategory.PIPELINE_FAILURE_ALERT
            }
            if category not in allowed_group_categories:
                reason = f"Group chat {phone_or_group} cannot receive non-operational category: {category}"
                cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
                return False, reason
            
            # Recipient validation: must match configured CRM groups
            is_crm_target = dest_clean in valid_crm_groups or "@g.us" in dest_clean
            if not is_crm_target:
                reason = f"Group message targeted to unmanaged group: {phone_or_group}"
                cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
                return False, reason
        else:
            # Personal number validation
            clean_phone = phone_or_group.replace("whatsapp:", "").replace("+", "").replace(" ", "").replace("-", "")
            if not clean_phone.isdigit() or len(clean_phone) < 8:
                reason = f"Invalid E.164 phone format for personal chat: {phone_or_group}"
                cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
                return False, reason

            # Customer must NOT receive internal operational updates
            blocked_customer_categories = {
                MessageCategory.CRM_NOTIFICATION,
                MessageCategory.HUMAN_HANDOFF_ALERT,
                MessageCategory.PIPELINE_FAILURE_ALERT
            }
            if category in blocked_customer_categories:
                reason = f"Customer chat cannot receive internal operational category: {category}"
                cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
                return False, reason

            # Centralized Consent & Platform Policy Enforcement:
            # 1. Marketing / proactive outreach (WELCOME_MESSAGE, FOLLOW_UP, CAMPAIGN)
            #    ALWAYS requires explicit channel-specific marketing opt-in consent
            #    with valid source + timestamp provenance (fail-closed) and honors
            #    opted_out, marketing_opted_out, and consent revocation.
            # 2. Live conversational replies (AI_REPLY, USER_REPLY) respond directly
            #    to an inbound customer request inside WhatsApp's 24h Customer Service
            #    Window and are transactional/service replies — NOT unsolicited marketing.
            #    They do NOT require marketing opt-in, but are NEVER blindly whitelisted:
            #    they must originate from conversational modules, target a valid active
            #    non-opted-out recipient, and be backed by an actual inbound conversation.
            # 3. Internal operational categories remain strictly blocked above.
            from app.services.consent_service import ConsentService
            marketing_categories = {
                MessageCategory.WELCOME_MESSAGE,
                MessageCategory.FOLLOW_UP,
                MessageCategory.CAMPAIGN,
            }
            live_reply_categories = {
                MessageCategory.AI_REPLY,
                MessageCategory.USER_REPLY,
            }
            if category in marketing_categories:
                consent_eval = ConsentService.evaluate_for_recipient(
                    db,
                    channel="whatsapp",
                    lead=lead,
                    lead_id=lead_id,
                    phone=phone_or_group,
                )
                if not consent_eval.granted:
                    reason = (
                        f"WhatsApp marketing consent rejected: {consent_eval.exclusion_reason or consent_eval.status}"
                    )
                    cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
                    return False, reason
            elif category in live_reply_categories:
                if originating_module in _PROACTIVE_CAMPAIGN_MODULES:
                    reason = f"Live conversational reply cannot originate from proactive/campaign module: {originating_module}"
                    cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
                    return False, reason

                inferred_inbound = has_inbound_context
                if inferred_inbound is None and inbound_wamid:
                    inferred_inbound = True

                reply_eval = ConsentService.evaluate_reply_eligibility(
                    db,
                    lead=lead,
                    lead_id=lead_id,
                    has_inbound_context=inferred_inbound,
                )
                if not reply_eval.granted:
                    reason = (
                        f"Live conversational reply rejected: {reply_eval.exclusion_reason or reply_eval.status}"
                    )
                    cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
                    return False, reason
            elif lead and getattr(lead, "opted_out", False):
                reason = "Candidate recipient has globally opted out (opted_out=True)"
                cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
                return False, reason
            elif lead and (getattr(lead, "deleted", False) or getattr(lead, "is_duplicate", False)):
                reason = "Candidate recipient lead is deleted or duplicate"
                cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
                return False, reason

        # ── 3. Notification Eligibility ──
        if category in (MessageCategory.HUMAN_HANDOFF_ALERT, MessageCategory.PIPELINE_FAILURE_ALERT):
            from app.services.notification_eligibility import NotificationEligibility
            notif_type = "pipeline_failure" if category == MessageCategory.PIPELINE_FAILURE_ALERT else "handoff_alert"
            failure_reason = "Pipeline exception" if category == MessageCategory.PIPELINE_FAILURE_ALERT else None
            
            eligible, el_reason = NotificationEligibility.is_eligible(
                lead=lead,
                channel="email" if originating_module in ("email_poller", "email_conversation_handler") else "whatsapp",
                notification_type=notif_type,
                failure_reason=failure_reason
            )
            if not eligible:
                reason = f"Notification eligibility filter: {el_reason}"
                cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, idempotency_key)
                return False, reason

        # ── 4. Idempotency Key check ──
        # Build composite idempotency key if not explicitly provided
        resolved_idemp_key = idempotency_key
        if not resolved_idemp_key and lead_id:
            cat_str = category.value if hasattr(category, "value") else str(category)
            if category in (MessageCategory.AI_REPLY, MessageCategory.USER_REPLY) and correlation_id:
                resolved_idemp_key = f"whatsapp:{lead_id}:ai_reply:{correlation_id}"
            elif category == MessageCategory.CRM_NOTIFICATION and correlation_id:
                resolved_idemp_key = f"crm_notification:{lead_id}:{correlation_id}"
            else:
                msg_hash = hashlib.md5(message.encode("utf-8")).hexdigest()[:16]
                if correlation_id:
                    resolved_idemp_key = f"wa_out:{lead_id}:{correlation_id}:{cat_str}:{msg_hash}"
                else:
                    resolved_idemp_key = f"wa_out:{lead_id}:{cat_str}:{msg_hash}"

        # ── Provenance & Integrity Gate (Phase 24) ──
        if category in (MessageCategory.AI_REPLY, MessageCategory.USER_REPLY):
            if answer_source and answer_source in ("PRIMARY_RAG", "CANONICAL_FAQ", "CANONICAL_FACT") and not evidence_ids:
                logger.warning(
                    f"OUTBOUND_PROVENANCE_MISMATCH | correlation_id={correlation_id} | "
                    f"answer_source={answer_source} but evidence_ids are empty"
                )

        # ── Final Customer Response Contract Safety Boundary Check (Bug 5, 26, 31) ──
        if category in (MessageCategory.AI_REPLY, MessageCategory.USER_REPLY):
            from app.services.customer_response_validator import CustomerResponseValidator
            contract_res = CustomerResponseValidator.validate(message)
            if not contract_res.is_safe:
                if contract_res.stripped_response:
                    message = contract_res.stripped_response
                    logger.info(f"[{correlation_id}] OUTBOUND_POLICY_RECOVERED | applied stripped response")
                else:
                    # Replace with deterministic domain-safe fallback so customer is NEVER silently suppressed
                    message = CustomerResponseValidator.get_safe_fallback(user_question="")
                    logger.warning(
                        f"[{correlation_id}] OUTBOUND_POLICY_SAFE_FALLBACK | "
                        f"contract_reason={contract_res.reason} | action=delivering_safe_fallback"
                    )

        # ── 4. Owner-Aware Idempotency Key check ──
        if resolved_idemp_key:
            from app.models import IdempotencyKey, CommunicationEvent
            try:
                is_queue_execution = (trigger_source == "queue_execution" or originating_module == "outbound_queue")
                current_event_id = queue_id

                crm_event_subtype = None
                inbound_msg_id = "unknown"
                if resolved_idemp_key.startswith("crm_notification:"):
                    parts = resolved_idemp_key.split(":")
                    if len(parts) >= 3:
                        inbound_msg_id = parts[-1]
                        crm_event_subtype = parts[2].lower()
                elif ":ai_reply:" in resolved_idemp_key:
                    inbound_msg_id = resolved_idemp_key.split(":ai_reply:")[-1]
                elif resolved_idemp_key.startswith("conv_start:"):
                    inbound_msg_id = resolved_idemp_key.split(":")[-1]
                    crm_event_subtype = "conv_start"
                elif resolved_idemp_key.startswith("consultation:"):
                    inbound_msg_id = resolved_idemp_key.split(":")[-1]
                    crm_event_subtype = "consultation"
                elif resolved_idemp_key.startswith("interest:"):
                    inbound_msg_id = resolved_idemp_key.split(":")[-1]
                    crm_event_subtype = "interest"
                elif resolved_idemp_key.startswith("handoff:"):
                    inbound_msg_id = resolved_idemp_key.split(":")[-1]
                    crm_event_subtype = "handoff"
                elif resolved_idemp_key.startswith("newlead:"):
                    inbound_msg_id = resolved_idemp_key.split(":")[-1]
                    crm_event_subtype = "newlead"
                elif resolved_idemp_key.startswith("failure:"):
                    inbound_msg_id = resolved_idemp_key.split(":")[-1]
                    crm_event_subtype = "failure"

                CRM_SUBTYPE_TO_MSG_TYPES = {
                    "conv_start": ["CRM_CONVERSATION_STARTED", "CONVERSATION_STARTED", "CRM_NOTIFICATION"],
                    "reply": ["CRM_CONVERSATION_STARTED", "LEAD_REPLY", "CANDIDATE_REPLY", "CRM_NOTIFICATION"],
                    "consultation": ["CRM_CONSULTATION", "CONSULTATION", "CONSULTATION_REQUESTED"],
                    "interest": ["CRM_HIGH_INTEREST", "HIGH_INTEREST", "STRONG_INTEREST", "STRONG_INTEREST_SIGNAL"],
                    "handoff": ["HUMAN_HANDOFF_ALERT", "CRM_HANDOFF", "HUMAN_HANDOFF"],
                    "newlead": ["CRM_NEW_LEAD", "NEW_LEAD"],
                    "failure": ["PIPELINE_FAILURE_ALERT", "PIPELINE_FAILURE"],
                }

                existing_key = db.query(IdempotencyKey).filter(models.IdempotencyKey.key == resolved_idemp_key).first()

                if is_queue_execution and current_event_id:
                    # Queue execution stage: worker has popped the task with queue_id (current_event_id)
                    # Check who owns the reservation
                    if existing_key:
                        # Find other events that may conflict with the current task for the same inbound message
                        other_conflict_event = None
                        if lead_id:
                            # Look for any OTHER event for this lead that is already SENT, DELIVERED, or actively PROCESSING by another worker
                            query = db.query(CommunicationEvent).filter(
                                models.CommunicationEvent.lead_id == lead_id,
                                models.CommunicationEvent.id != current_event_id,
                                models.CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "PROCESSING"])
                            )
                            # Match channel or message_type and inbound message identity if applicable
                            if category == MessageCategory.CRM_NOTIFICATION:
                                query = query.filter(models.CommunicationEvent.channel == "crm_group")
                                if crm_event_subtype and crm_event_subtype in CRM_SUBTYPE_TO_MSG_TYPES:
                                    allowed_types = CRM_SUBTYPE_TO_MSG_TYPES[crm_event_subtype]
                                    query = query.filter(models.CommunicationEvent.message_type.in_(allowed_types))
                                if inbound_msg_id and inbound_msg_id != "unknown":
                                    query = query.filter(models.CommunicationEvent.message_version == inbound_msg_id)
                            elif category in (MessageCategory.AI_REPLY, MessageCategory.USER_REPLY):
                                query = query.filter(models.CommunicationEvent.message_type.in_(["AI_REPLY", "USER_REPLY"]))
                                if inbound_msg_id and inbound_msg_id != "unknown":
                                    query = query.filter(models.CommunicationEvent.message_version == inbound_msg_id)
                            elif category == MessageCategory.WELCOME_MESSAGE:
                                query = query.filter(models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "WELCOME_MESSAGE"]))
                            elif category == MessageCategory.CAMPAIGN:
                                is_pres = bool(re.search(r"pres(?:entation)?_sched|pres_step|aa_pres", resolved_idemp_key, re.IGNORECASE))
                                is_fee = bool(re.search(r"fee_pending|aa_fee", resolved_idemp_key, re.IGNORECASE))
                                if is_pres:
                                    step_match = re.search(r"(?:day|step)_?(\d+)", resolved_idemp_key, re.IGNORECASE)
                                    step_num = step_match.group(1) if step_match else ""
                                    query = query.filter(
                                        or_(
                                            models.CommunicationEvent.template_name.like(f"%pres%day%{step_num}%"),
                                            models.CommunicationEvent.template_name.like(f"%pres%step_{step_num}%"),
                                            models.CommunicationEvent.template_name.like(f"%presentation_schedule_day_{step_num}%"),
                                            models.CommunicationEvent.template_name.like("%pres_sched%"),
                                            models.CommunicationEvent.message_type.like(f"%PRES%{step_num}%"),
                                        )
                                    )
                                elif is_fee:
                                    step_match = re.search(r"(?:day|step)_?(\d+)", resolved_idemp_key, re.IGNORECASE)
                                    step_num = step_match.group(1) if step_match else ""
                                    query = query.filter(
                                        or_(
                                            models.CommunicationEvent.template_name.like(f"%fee%day%{step_num}%"),
                                            models.CommunicationEvent.template_name.like("%fee_pending%"),
                                            models.CommunicationEvent.message_type.like(f"%FEE%{step_num}%"),
                                        )
                                    )
                                else:
                                    camp_match = re.search(r"day_?(\d+)", resolved_idemp_key, re.IGNORECASE)
                                    if camp_match:
                                        day_num = camp_match.group(1)
                                        query = query.filter(
                                            models.CommunicationEvent.message_type == f"CAMPAIGN_DAY_{day_num}",
                                            models.CommunicationEvent.template_name.notlike("%pres%"),
                                            models.CommunicationEvent.template_name.notlike("%fee%"),
                                        )
                                    else:
                                        query = query.filter(
                                            models.CommunicationEvent.message_type.like("CAMPAIGN_%"),
                                            models.CommunicationEvent.template_name.notlike("%pres%"),
                                            models.CommunicationEvent.template_name.notlike("%fee%"),
                                        )
                            elif category == MessageCategory.HUMAN_HANDOFF_ALERT:
                                query = query.filter(models.CommunicationEvent.message_type == "HUMAN_HANDOFF_ALERT")
                            elif category == MessageCategory.PIPELINE_FAILURE_ALERT:
                                query = query.filter(models.CommunicationEvent.message_type == "PIPELINE_FAILURE_ALERT")
                            elif category == MessageCategory.FOLLOW_UP:
                                fu_match = re.search(r"(INITIAL_\w+|\w+_FOLLOWUP|FOLLOW_UP)", resolved_idemp_key, re.IGNORECASE)
                                if fu_match:
                                    query = query.filter(models.CommunicationEvent.message_type == fu_match.group(1).upper())
                                else:
                                    query = query.filter(models.CommunicationEvent.message_type.in_(["FOLLOW_UP", "INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]))

                            other_conflict_event = query.order_by(models.CommunicationEvent.created_at.desc()).first()

                        if other_conflict_event:
                            status_str = other_conflict_event.delivery_status
                            # If another event is already SENT/DELIVERED -> duplicate suppression
                            if status_str in ("SENT", "DELIVERED", "sent"):
                                decision = "DUPLICATE_SUPPRESS"
                                logger.info(
                                    f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                                    f"idempotency_key={resolved_idemp_key} | current_event_id={current_event_id} | "
                                    f"existing_event_id={other_conflict_event.id} | existing_status={status_str} | "
                                    f"inbound_message_id={inbound_msg_id} | decision={decision}"
                                )
                                reason = f"Duplicate suppressed (already sent by event_id={other_conflict_event.id}, delivery_status={status_str})"
                                cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, resolved_idemp_key)
                                return False, reason

                            # If another event is PROCESSING: check if stale
                            if status_str == "PROCESSING":
                                now_dt = datetime.now(timezone.utc)
                                event_created = other_conflict_event.created_at
                                if event_created and event_created.tzinfo is None:
                                    event_created = event_created.replace(tzinfo=timezone.utc)
                                is_stale = event_created and (now_dt - event_created).total_seconds() > 300.0

                                if is_stale:
                                    decision = "STALE_PROCESSING_RECOVER"
                                    logger.info(
                                        f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                                        f"idempotency_key={resolved_idemp_key} | current_event_id={current_event_id} | "
                                        f"existing_event_id={other_conflict_event.id} | existing_status={status_str} | "
                                        f"inbound_message_id={inbound_msg_id} | decision={decision}"
                                    )
                                else:
                                    decision = "DUPLICATE_SUPPRESS"
                                    logger.info(
                                        f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                                        f"idempotency_key={resolved_idemp_key} | current_event_id={current_event_id} | "
                                        f"existing_event_id={other_conflict_event.id} | existing_status={status_str} | "
                                        f"inbound_message_id={inbound_msg_id} | decision={decision}"
                                    )
                                    reason = f"Duplicate suppressed (concurrent active processing by event_id={other_conflict_event.id})"
                                    cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, resolved_idemp_key)
                                    return False, reason

                        # No conflicting OTHER event exists -> This reservation belongs to CURRENT task!
                        decision = "OWNER_MATCH_ALLOW"
                        logger.info(
                            f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                            f"idempotency_key={resolved_idemp_key} | current_event_id={current_event_id} | "
                            f"existing_event_id={current_event_id} | existing_status=PROCESSING | "
                            f"inbound_message_id={inbound_msg_id} | decision={decision}"
                        )
                    else:
                        # Idempotency key not in DB yet: create reservation and allow
                        decision = "NEW_RESERVATION"
                        logger.info(
                            f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                            f"idempotency_key={resolved_idemp_key} | current_event_id={current_event_id} | "
                            f"existing_event_id=None | existing_status=NONE | "
                            f"inbound_message_id={inbound_msg_id} | decision={decision}"
                        )
                        db.add(IdempotencyKey(key=resolved_idemp_key))
                        db.commit()
                else:
                    # Queue push / direct enqueue stage
                    if existing_key:
                        related_event = None
                        if lead_id:
                            query = db.query(CommunicationEvent).filter(
                                models.CommunicationEvent.lead_id == lead_id
                            )
                            if category == MessageCategory.CRM_NOTIFICATION:
                                query = query.filter(models.CommunicationEvent.channel == "crm_group")
                                if crm_event_subtype and crm_event_subtype in CRM_SUBTYPE_TO_MSG_TYPES:
                                    allowed_types = CRM_SUBTYPE_TO_MSG_TYPES[crm_event_subtype]
                                    query = query.filter(models.CommunicationEvent.message_type.in_(allowed_types))
                                if inbound_msg_id and inbound_msg_id != "unknown":
                                    query = query.filter(models.CommunicationEvent.message_version == inbound_msg_id)
                            elif category in (MessageCategory.AI_REPLY, MessageCategory.USER_REPLY):
                                query = query.filter(models.CommunicationEvent.message_type.in_(["AI_REPLY", "USER_REPLY"]))
                                if inbound_msg_id and inbound_msg_id != "unknown":
                                    query = query.filter(models.CommunicationEvent.message_version == inbound_msg_id)
                            elif category == MessageCategory.WELCOME_MESSAGE:
                                query = query.filter(models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "WELCOME_MESSAGE"]))
                            elif category == MessageCategory.CAMPAIGN:
                                is_pres = bool(re.search(r"pres(?:entation)?_sched|pres_step|aa_pres", resolved_idemp_key, re.IGNORECASE))
                                is_fee = bool(re.search(r"fee_pending|aa_fee", resolved_idemp_key, re.IGNORECASE))
                                if is_pres:
                                    step_match = re.search(r"(?:day|step)_?(\d+)", resolved_idemp_key, re.IGNORECASE)
                                    step_num = step_match.group(1) if step_match else ""
                                    query = query.filter(
                                        or_(
                                            models.CommunicationEvent.template_name.like(f"%pres%day%{step_num}%"),
                                            models.CommunicationEvent.template_name.like(f"%pres%step_{step_num}%"),
                                            models.CommunicationEvent.template_name.like(f"%presentation_schedule_day_{step_num}%"),
                                            models.CommunicationEvent.template_name.like("%pres_sched%"),
                                            models.CommunicationEvent.message_type.like(f"%PRES%{step_num}%"),
                                        )
                                    )
                                elif is_fee:
                                    step_match = re.search(r"(?:day|step)_?(\d+)", resolved_idemp_key, re.IGNORECASE)
                                    step_num = step_match.group(1) if step_match else ""
                                    query = query.filter(
                                        or_(
                                            models.CommunicationEvent.template_name.like(f"%fee%day%{step_num}%"),
                                            models.CommunicationEvent.template_name.like("%fee_pending%"),
                                            models.CommunicationEvent.message_type.like(f"%FEE%{step_num}%"),
                                        )
                                    )
                                else:
                                    camp_match = re.search(r"day_?(\d+)", resolved_idemp_key, re.IGNORECASE)
                                    if camp_match:
                                        day_num = camp_match.group(1)
                                        query = query.filter(
                                            models.CommunicationEvent.message_type == f"CAMPAIGN_DAY_{day_num}",
                                            models.CommunicationEvent.template_name.notlike("%pres%"),
                                            models.CommunicationEvent.template_name.notlike("%fee%"),
                                        )
                                    else:
                                        query = query.filter(
                                            models.CommunicationEvent.message_type.like("CAMPAIGN_%"),
                                            models.CommunicationEvent.template_name.notlike("%pres%"),
                                            models.CommunicationEvent.template_name.notlike("%fee%"),
                                        )
                            elif category == MessageCategory.HUMAN_HANDOFF_ALERT:
                                query = query.filter(models.CommunicationEvent.message_type == "HUMAN_HANDOFF_ALERT")
                            elif category == MessageCategory.PIPELINE_FAILURE_ALERT:
                                query = query.filter(models.CommunicationEvent.message_type == "PIPELINE_FAILURE_ALERT")
                            elif category == MessageCategory.FOLLOW_UP:
                                fu_match = re.search(r"(INITIAL_\w+|\w+_FOLLOWUP|FOLLOW_UP)", resolved_idemp_key, re.IGNORECASE)
                                if fu_match:
                                    query = query.filter(models.CommunicationEvent.message_type == fu_match.group(1).upper())
                                else:
                                    query = query.filter(models.CommunicationEvent.message_type.in_(["FOLLOW_UP", "INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]))
                            related_event = query.order_by(models.CommunicationEvent.created_at.desc()).first()

                        status_str = related_event.delivery_status if related_event else "UNKNOWN"

                        # Check if this is the same event (owner match)
                        if related_event and current_event_id and related_event.id == current_event_id:
                            decision = "OWNER_MATCH_ALLOW"
                            logger.info(
                                f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                                f"idempotency_key={resolved_idemp_key} | current_event_id={current_event_id} | "
                                f"existing_event_id={current_event_id} | existing_status={status_str} | "
                                f"inbound_message_id={inbound_msg_id} | decision={decision}"
                            )
                        # If already sent -> duplicate suppress
                        elif status_str in ("SENT", "DELIVERED", "sent"):
                            decision = "DUPLICATE_SUPPRESS"
                            logger.info(
                                f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                                f"idempotency_key={resolved_idemp_key} | current_event_id=None | "
                                f"existing_event_id={related_event.id if related_event else None} | existing_status={status_str} | "
                                f"inbound_message_id={inbound_msg_id} | decision={decision}"
                            )
                            reason = f"Duplicate suppressed (DB idempotency key exists: {resolved_idemp_key}, created_at: {existing_key.created_at}, delivery_status: {status_str})"
                            cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, resolved_idemp_key)
                            return False, reason

                        # If in QUEUED or PROCESSING: check if stale
                        if status_str in ("QUEUED", "PROCESSING"):
                            now_dt = datetime.now(timezone.utc)
                            event_created = related_event.created_at if related_event else None
                            if event_created and event_created.tzinfo is None:
                                event_created = event_created.replace(tzinfo=timezone.utc)
                            is_stale = event_created and (now_dt - event_created).total_seconds() > 300.0

                            if is_stale:
                                decision = "STALE_PROCESSING_RECOVER"
                                logger.info(
                                    f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                                    f"idempotency_key={resolved_idemp_key} | current_event_id=None | "
                                    f"existing_event_id={related_event.id if related_event else None} | existing_status={status_str} | "
                                    f"inbound_message_id={inbound_msg_id} | decision={decision}"
                                )
                            else:
                                decision = "DUPLICATE_SUPPRESS"
                                logger.info(
                                    f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                                    f"idempotency_key={resolved_idemp_key} | current_event_id=None | "
                                    f"existing_event_id={related_event.id if related_event else None} | existing_status={status_str} | "
                                    f"inbound_message_id={inbound_msg_id} | decision={decision}"
                                )
                                reason = f"Duplicate suppressed (Task already in queue/processing with status: {status_str})"
                                cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, resolved_idemp_key)
                                return False, reason
                        else:
                            # FAILED / SUPPRESSED previous run
                            is_perm_suppressed = False
                            if related_event and related_event.delivery_status == "SUPPRESSED":
                                supp_reason = getattr(related_event, "suppression_reason", "") or ""
                                if any(r in supp_reason.lower() for r in ("invalid", "opt_out", "not_allowlisted", "recipient_refused")):
                                    is_perm_suppressed = True

                            if is_perm_suppressed:
                                decision = "PERMANENT_SUPPRESS"
                                logger.info(
                                    f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                                    f"idempotency_key={resolved_idemp_key} | current_event_id=None | "
                                    f"existing_event_id={related_event.id if related_event else None} | existing_status={status_str} | "
                                    f"inbound_message_id={inbound_msg_id} | decision={decision}"
                                )
                                reason = f"Suppressed (Previous run permanently suppressed: {related_event.suppression_reason if related_event else 'unknown'})"
                                cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, resolved_idemp_key)
                                return False, reason

                            decision = "NEW_RESERVATION"
                            logger.info(
                                f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                                f"idempotency_key={resolved_idemp_key} | current_event_id=None | "
                                f"existing_event_id={related_event.id if related_event else None} | existing_status={status_str} | "
                                f"inbound_message_id={inbound_msg_id} | decision={decision}"
                            )
                    else:
                        decision = "NEW_RESERVATION"
                        logger.info(
                            f"[{correlation_id}] CRM_NOTIFICATION_IDEMPOTENCY_CHECK | "
                            f"idempotency_key={resolved_idemp_key} | current_event_id=None | "
                            f"existing_event_id=None | existing_status=NONE | "
                            f"inbound_message_id={inbound_msg_id} | decision={decision}"
                        )
            except Exception as e:
                logger.error(f"Error checking DB idempotency: {e}")

        # ── 5. Duplicate Suppression (Sliding Window Cache check) ──
        now = time.time()
        msg_hash = hashlib.md5(message.encode("utf-8")).hexdigest()
        dedup_key = (phone_or_group, msg_hash)
        
        # Evict old dedup entries (> 5 seconds)
        for k, ts in list(_SENT_DEDUP_CACHE.items()):
            if now - ts > 5.0:
                _SENT_DEDUP_CACHE.pop(k, None)

        # BUG-5 FIX: Skip cache READ at queue_execution.
        # The cache entry was written when the same message was validated at queue_push
        # (enqueue time). Re-reading it at queue_execution (send time) — seconds later
        # within the same two-phase lifecycle — is a false positive: the message has NOT
        # actually been sent yet, so it is not a duplicate. Only compare against the cache
        # when this is a genuinely independent second request (not the scheduled delivery
        # of a message we already accepted into the queue).
        is_queue_execution = (trigger_source == "queue_execution")
        if not is_queue_execution and dedup_key in _SENT_DEDUP_CACHE:
            reason = "Duplicate suppressed (identical content to same recipient within 5s)"
            cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, resolved_idemp_key)
            return False, reason

        # ── 6. Rate Limiting (sliding window per personal phone) ──
        if not is_group and trigger_source != "queue_push":
            limit_max = settings.OUTBOUND_RATE_LIMIT_MAX
            limit_window = settings.OUTBOUND_RATE_LIMIT_WINDOW
            
            timestamps = _RECIPIENT_RATE_LIMITS.get(phone_or_group, [])
            # Filter timestamps outside window
            timestamps = [ts for ts in timestamps if now - ts < limit_window]
            _RECIPIENT_RATE_LIMITS[phone_or_group] = timestamps
            
            if len(timestamps) >= limit_max:
                reason = f"Rate limit exceeded for {phone_or_group} (max {limit_max} per {limit_window}s)"
                cls._suppress_and_log(reason, correlation_id, conversation_id, lead_id, phone_or_group, category, trigger_source, originating_module, queue_id, retry_count, resolved_idemp_key)
                return False, reason
            
            # Record sending attempt timestamp
            _RECIPIENT_RATE_LIMITS[phone_or_group].append(now)

        # ── Save Idempotency Key to DB on success (atomic) ──
        if resolved_idemp_key:
            try:
                crud.check_and_set_idempotency_key(db, resolved_idemp_key)
            except Exception as e:
                logger.error(f"Error persisting idempotency key: {e}")
                try:
                    db.rollback()
                except Exception:
                    pass

        # BUG-5 FIX: Only write to the content-dedup cache at queue_execution (actual send
        # time), NOT at queue_push (enqueue validation time). This ensures the cache tracks
        # messages that have been *sent*, not messages that are merely queued. Writing at
        # queue_push caused the cache to contain an entry for a message that hadn't been sent
        # yet, making the subsequent queue_execution validation see a false duplicate.
        if trigger_source != "queue_push":
            _SENT_DEDUP_CACHE[dedup_key] = now

        # Log validated state
        cls.log_outbound_state(
            event_type="OUTBOUND_VALIDATED",
            correlation_id=correlation_id,
            conversation_id=conversation_id,
            lead_id=lead_id,
            phone_or_group=phone_or_group,
            category=category,
            trigger_source=trigger_source or "inbound_event",
            originating_module=originating_module,
            queue_id=queue_id,
            retry_count=retry_count,
            idempotency_key=resolved_idemp_key,
            delivery_status="VALIDATED"
        )
        return True, "Valid outbound message"

    @classmethod
    def _suppress_and_log(
        cls,
        reason: str,
        correlation_id: str,
        conversation_id: str,
        lead_id: Optional[int],
        phone_or_group: str,
        category: MessageCategory,
        trigger_source: Optional[str],
        originating_module: str,
        queue_id: Optional[int],
        retry_count: int,
        idempotency_key: Optional[str]
    ) -> None:
        cls.log_outbound_state(
            event_type="OUTBOUND_SUPPRESSED",
            correlation_id=correlation_id,
            conversation_id=conversation_id,
            lead_id=lead_id,
            phone_or_group=phone_or_group,
            category=category,
            trigger_source=trigger_source or "inbound_event",
            originating_module=originating_module,
            queue_id=queue_id,
            retry_count=retry_count,
            idempotency_key=idempotency_key,
            delivery_status="SUPPRESSED",
            details=reason
        )
        logger.warning(f"[{correlation_id}] OUTBOUND_SUPPRESSED | recipient={phone_or_group} | reason={reason}")


class NotificationDecisionEngine:
    """
    Decides whether and where to route system events/notifications.
    Incoming Event ──> Classify ──> Customer/Consultation/Newsletter/Spam/Pipeline Failure ──> Recipient/Channel
    """
    @classmethod
    def route_event(
        cls,
        db: Session,
        event_name: str,
        lead_id: Optional[int],
        details: Dict[str, Any]
    ) -> Tuple[bool, Optional[str], Optional[str], Optional[MessageCategory]]:
        """
        Processes system events, classifies, and returns routing targets.
        Returns: (should_send: bool, channel: str, recipient: str, category: MessageCategory)
        """
        lead = crud.get_lead(db, lead_id) if lead_id else None
        
        # 1. Classification
        if event_name == "CONSULTATION_REQUESTED":
            if lead and lead.handoff_active:
                return False, None, None, None  # Human handoff is already active
            
            # Route consultation requests to the internal CRM updates group
            return True, "whatsapp", settings.CRM_UPDATES_GROUP_NAME, MessageCategory.HUMAN_HANDOFF_ALERT

        elif event_name == "strong_interest_detected":
            # Route strong interest alerts to the internal CRM updates group
            return True, "whatsapp", settings.CRM_UPDATES_GROUP_NAME, MessageCategory.CRM_NOTIFICATION

        elif event_name == "ESCALATION_TRIGGERED":
            # Route pipeline failures and escalation to CRM updates group
            return True, "whatsapp", settings.CRM_UPDATES_GROUP_NAME, MessageCategory.HUMAN_HANDOFF_ALERT

        elif event_name == "PIPELINE_FAILURE":
            # Classification of pipeline failures
            failure_reason = details.get("reason", "unknown")
            non_actionable = ["validation_deflection", "spam_detected", "rate_limit_exceeded"]
            if any(na in failure_reason.lower() for na in non_actionable):
                return False, None, None, None  # Non-actionable or internal warning
            
            return True, "whatsapp", settings.CRM_UPDATES_GROUP_NAME, MessageCategory.PIPELINE_FAILURE_ALERT

        return False, None, None, None
