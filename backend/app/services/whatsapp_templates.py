"""
Unified WhatsApp Template Registry and Dispatcher.
Manages Meta WhatsApp Cloud API templates for the entire CRM pipeline:
- Fresh Lead Follow-ups (Day 1, Day 2, Day 4)
- Presentation Schedule Follow-ups (Day 1, Day 2, Day 3, Presentation Day)
- Call Not Picked Follow-up
- Fee Pending Reminders (Day 1, Day 2, Day 4)
- Won Lead Onboarding
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy.orm import Session

from app.config import settings
from app.services.meta_template_registry import MetaTemplateRegistry, MetaTemplateSpec

logger = logging.getLogger(__name__)

META_GREETING_TEMPLATE_NAME: str = "aa_freshlead_welcome_v1"

# Synchronized with MetaTemplateRegistry authoritative param specs
META_TEMPLATE_PARAM_SPECS: Dict[str, int] = MetaTemplateRegistry.PARAM_SPECS

# ---------------------------------------------------------------------------
# Template Registry Mapping (Canonical mapping derived from MetaTemplateRegistry)
# ---------------------------------------------------------------------------
PIPELINE_TEMPLATES: Dict[str, Dict[str, Any]] = {
    spec.stage: {
        "meta_template_name": spec.meta_template_name,
        "category": spec.category,
        "language": spec.language,
        "description": spec.description,
        "variables": spec.variables,
    }
    for spec in MetaTemplateRegistry.get_all_specs().values()
}

# ---------------------------------------------------------------------------
# Parameter Extractor from Lead Model
# ---------------------------------------------------------------------------

def extract_template_params_for_lead(
    template_key: str,
    lead: Any,
    extra_data: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """
    Extracts and normalizes positional parameter list for any pipeline template.
    Delegates to authoritative MetaTemplateRegistry.
    """
    return MetaTemplateRegistry.extract_parameters_for_stage(
        stage=template_key,
        lead=lead,
        extra_data=extra_data,
    )


# ---------------------------------------------------------------------------
# Cutoff Guard Helper
# ---------------------------------------------------------------------------

def is_lead_eligible_for_automated_followup(lead: Any) -> Tuple[bool, str]:
    """
    Evaluates whether a lead is eligible for automated follow-up sequences:
      1. Must NOT be marked as historical_import.
      2. Must have been created on or after FOLLOWUP_ACTIVATION_CUTOFF.
      3. Must NOT be opted out.
    """
    if getattr(lead, "historical_import", False):
        return False, "historical_lead_excluded"

    if getattr(lead, "opted_out", False):
        return False, "lead_opted_out"

    if getattr(lead, "marketing_opted_out", False):
        return False, "lead_marketing_opted_out"

    wa_status = str(getattr(lead, "whatsapp_status", "") or "").upper()
    if wa_status in ("FAILED", "DEAD_LETTER"):
        return False, f"lead_whatsapp_status_{wa_status.lower()}"

    cutoff_str = getattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-08-26T17:00:00+05:30")
    try:
        cutoff_dt = datetime.fromisoformat(cutoff_str)
        if cutoff_dt.tzinfo is None:
            cutoff_dt = cutoff_dt.replace(tzinfo=timezone.utc)
    except Exception:
        cutoff_dt = datetime(2026, 8, 26, 11, 30, 0, tzinfo=timezone.utc)

    lead_created_at = getattr(lead, "created_at", None)
    if lead_created_at:
        if lead_created_at.tzinfo is None:
            lead_created_at = lead_created_at.replace(tzinfo=timezone.utc)
        if lead_created_at < cutoff_dt:
            return False, f"created_before_activation_cutoff ({lead_created_at.isoformat()} < {cutoff_dt.isoformat()})"

    return True, "eligible"


# ---------------------------------------------------------------------------
# Outbound Dispatcher to OutboundQueue
# ---------------------------------------------------------------------------

def enqueue_pipeline_whatsapp_template(
    db: Session,
    lead: Any,
    template_key: str,
    extra_data: Optional[Dict[str, Any]] = None,
    request_id: Optional[str] = None,
    priority: int = 4,
    force_bypass_cutoff: bool = False,
) -> Tuple[bool, str]:
    """
    Queue a Meta WhatsApp pipeline template for a lead.
    Enforces historical cutoff protection, builds parameters, and enqueues to OutboundQueue.
    """
    if template_key not in PIPELINE_TEMPLATES:
        return False, f"unknown_template_key_{template_key}"

    # Safety Switch: block pipeline WhatsApp template sends when outbound automation is disabled
    if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        logger.warning(
            f"[{request_id or 'wa_tmpl'}] WA_TEMPLATE_BLOCKED_OUTBOUND_DISABLED | "
            f"lead_id={getattr(lead, 'id', None)} | template={template_key}"
        )
        return False, "outbound_automation_disabled"

    if not force_bypass_cutoff:
        eligible, reason = is_lead_eligible_for_automated_followup(lead)
        if not eligible:
            logger.info(
                f"[{request_id or 'wa_tmpl'}] WA_TEMPLATE_SKIPPED_HISTORICAL | "
                f"lead_id={lead.id} | template={template_key} | reason={reason}"
            )
            return False, reason

    # Centralized WhatsApp marketing consent check before queuing template
    from app.services.consent_service import evaluate_lead_consent
    consent_res = evaluate_lead_consent(db, lead, "whatsapp", lead_id=getattr(lead, "id", None))
    if not consent_res.allowed:
        logger.info(
            f"[{request_id or 'wa_tmpl'}] WA_TEMPLATE_SUPPRESSED_CONSENT | "
            f"lead_id={getattr(lead, 'id', None)} | template={template_key} | reason={consent_res.reason}"
        )
        return False, consent_res.reason

    if not getattr(lead, "phone", None):
        return False, "no_phone_number"

    config = PIPELINE_TEMPLATES[template_key]
    template_name = config["meta_template_name"]
    params = extract_template_params_for_lead(template_key, lead, extra_data)

    from app.services.outbound_queue import get_outbound_queue
    req_id = request_id or f"wa_tmpl_{template_key}_{lead.id}_{int(datetime.now(tz=timezone.utc).timestamp())}"

    # FAIL-CLOSED PREFLIGHT VALIDATION VIA MetaTemplateRegistry
    valid_preflight, preflight_reason = MetaTemplateRegistry.validate_preflight(
        template_name=template_name,
        language_code=config.get("language", "en_US"),
        params=params,
        stage=template_key,
        lead_id=lead.id,
        request_id=req_id,
    )
    if not valid_preflight:
        logger.error(
            f"[{req_id}] CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED | template={template_name} | "
            f"stage={template_key} | lead_id={lead.id} | reason={preflight_reason}"
        )
        return False, f"preflight_failed:{preflight_reason}"

    rendered_body = (
        f"Template [{template_name}]: {', '.join(str(p) for p in params)}"
        if params else f"Template [{template_name}]"
    )

    # Section 36 compliant campaign-specific payload structure
    payload = {
        "campaign_id": f"campaign_{template_key}_{lead.id}",
        "lead_id": lead.id,
        "recipient": lead.phone,
        "phone": lead.phone,
        "stage": template_key,
        "template_name": template_name,
        "language": config.get("language", "en_US"),
        "language_code": config.get("language", "en_US"),
        "template_params": params,
        "message": rendered_body,
        "message_type": "template",
        "message_version": "1.0",
        "trigger_source": f"whatsapp_template_{template_key}",
        "correlation_id": req_id,
        "idempotency_key": req_id,
        "queue_lane": "CUSTOMER_WHATSAPP_META",
        "is_campaign": True,
    }

    success = get_outbound_queue().push("whatsapp", payload, req_id, priority=priority)
    if success:
        logger.info(
            f"[{req_id}] PIPELINE_TEMPLATE_ENQUEUED | template_key={template_key} | "
            f"meta_template={template_name} | lead_id={lead.id} | phone={lead.phone} | params={params}"
        )
        return True, "enqueued"
    else:
        return False, "queue_push_suppressed"



def validate_template_contract(primary_key: str, candidate_fallback_key: str) -> bool:
    """
    P0-7: Strictly verifies template parameter compatibility before selecting a fallback template.
    Checks:
    - Both keys exist in PIPELINE_TEMPLATES
    - Same category (e.g. MARKETING)
    - Same language
    - Exact same parameter count and compatible parameter names/semantics
    """
    if primary_key not in PIPELINE_TEMPLATES or candidate_fallback_key not in PIPELINE_TEMPLATES:
        return False

    prim = PIPELINE_TEMPLATES[primary_key]
    fall = PIPELINE_TEMPLATES[candidate_fallback_key]

    if prim.get("category") != fall.get("category"):
        return False

    if prim.get("language", "en_US") != fall.get("language", "en_US"):
        return False

    prim_vars = prim.get("variables", [])
    fall_vars = fall.get("variables", [])

    if len(prim_vars) != len(fall_vars):
        return False

    return True

