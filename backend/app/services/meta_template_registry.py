"""
meta_template_registry.py — Authoritative Meta WhatsApp Cloud API Template Registry.

Provides:
  1. Canonical stage-to-template mapping for all CRM pipeline stages.
  2. Authoritative parameter count and variable definitions matching Meta WABA catalog.
  3. Preflight validation before ANY Meta template call (fail-closed, logs CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED).
  4. Blacklist guarding against invalid/deprecated template names (e.g., aa_freshlead_day2_v1).
  5. Live WABA template catalog verification helper.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MetaTemplateSpec:
    """Specification of an approved Meta WhatsApp Cloud API template."""
    stage: str
    meta_template_name: str
    category: str
    language: str
    expected_param_count: int
    variables: List[str]
    description: str
    status: str = "APPROVED"


class MetaTemplateRegistry:
    """
    Central Authoritative Registry for Meta WhatsApp Cloud API templates.
    No hardcoded template names should exist outside this registry.
    """

    # ── Known Invalid / Blacklisted Template Names ────────────────────────────
    # Calls attempting these names fail closed immediately.
    KNOWN_INVALID_TEMPLATES: Set[str] = {
        "aa_freshlead_day2_v1",
        "aa_freshlead_day3_v1",
        "aa_pres_sched_day2",
        "aa_pres_sched_day3",
        "aa_won_onboarding",
        "aa_won_onboarding_v1",
        "aa_won_onboarding_v2",
    }

    # ── Canonical Stage to Template Specification Mapping ─────────────────────
    # Matches live Meta WABA catalog
    _REGISTRY: Dict[str, MetaTemplateSpec] = {
        # Fresh Lead Welcome (Intake)
        "fresh_lead_welcome": MetaTemplateSpec(
            stage="fresh_lead_welcome",
            meta_template_name="aa_freshlead_welcome_v1",
            category="MARKETING",
            language="en_US",
            expected_param_count=2,
            variables=["lead_name", "consultant_name"],
            description="Fresh lead welcome message upon new lead creation",
        ),
        "fresh_lead_welcome_v2": MetaTemplateSpec(
            stage="fresh_lead_welcome_v2",
            meta_template_name="aa_freshlead_welcome_v2",
            category="MARKETING",
            language="en_US",
            expected_param_count=2,
            variables=["lead_name", "consultant_name"],
            description="Fresh lead welcome message v2 alias",
        ),
        "welcome": MetaTemplateSpec(
            stage="welcome",
            meta_template_name="aa_freshlead_welcome_v1",
            category="MARKETING",
            language="en_US",
            expected_param_count=2,
            variables=["lead_name", "consultant_name"],
            description="Fresh lead welcome message alias",
        ),

        # Fresh Lead Drip Follow-ups
        "fresh_lead_day_1": MetaTemplateSpec(
            stage="fresh_lead_day_1",
            meta_template_name="aa_freshlead_day1_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Fresh lead Day 1 follow up — profile collection & consultation scheduling",
        ),
        "fresh_lead_day_1_v2": MetaTemplateSpec(
            stage="fresh_lead_day_1_v2",
            meta_template_name="aa_freshlead_day1_followup_v2",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Fresh lead Day 1 follow up v2 — profile collection & consultation scheduling",
        ),
        "fresh_lead_day_2": MetaTemplateSpec(
            stage="fresh_lead_day_2",
            meta_template_name="aa_freshlead_day2_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=1,
            variables=["lead_name"],
            description="Fresh lead Day 2 follow up — career transition social proof & consultation booking",
        ),
        "fresh_lead_day_2_v2": MetaTemplateSpec(
            stage="fresh_lead_day_2_v2",
            meta_template_name="aa_freshlead_day2_followup_v2",
            category="MARKETING",
            language="en_US",
            expected_param_count=1,
            variables=["lead_name"],
            description="Fresh lead Day 2 follow up v2 — career transition social proof",
        ),
        "fresh_lead_day_3": MetaTemplateSpec(
            stage="fresh_lead_day_3",
            meta_template_name="aa_freshlead_day3_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Fresh lead Day 3 follow up — practical project proof & PG diploma comparison",
        ),
        "fresh_lead_day_4": MetaTemplateSpec(
            stage="fresh_lead_day_4",
            meta_template_name="aa_freshlead_day4_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=1,
            variables=["lead_name"],
            description="Fresh lead Day 4 follow up — project practicality & expert appointment hook",
        ),
        "fresh_lead_day_10": MetaTemplateSpec(
            stage="fresh_lead_day_10",
            meta_template_name="aa_freshlead_day10_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Fresh lead Day 10 follow up — Vibin Raj career transition success story",
        ),
        "fresh_lead_day_14": MetaTemplateSpec(
            stage="fresh_lead_day_14",
            meta_template_name="aa_freshlead_day14_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Fresh lead Day 14 follow up — Prabhu Srinivas layoff to eBay success story",
        ),
        "fresh_lead_day_25": MetaTemplateSpec(
            stage="fresh_lead_day_25",
            meta_template_name="aa_freshlead_day25_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Fresh lead Day 25 follow up — Maithreyan international placement success story",
        ),
        "fresh_lead_day_40": MetaTemplateSpec(
            stage="fresh_lead_day_40",
            meta_template_name="aa_freshlead_day40_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Fresh lead Day 40 follow up — LangChain & AI dashboard practical application",
        ),

        # Presentation Schedule Follow-ups
        "presentation_schedule_day_1": MetaTemplateSpec(
            stage="presentation_schedule_day_1",
            meta_template_name="aa_pres_sched_day1_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=1,
            variables=["lead_name"],
            description="Presentation schedule Day 1 follow up — booking confirmation & agenda overview",
        ),
        "presentation_schedule_day_1_v2": MetaTemplateSpec(
            stage="presentation_schedule_day_1_v2",
            meta_template_name="aa_pres_sched_day1_followup_v2",
            category="MARKETING",
            language="en_US",
            expected_param_count=1,
            variables=["lead_name"],
            description="Presentation schedule Day 1 follow up v2 — booking confirmation & agenda overview",
        ),
        "presentation_schedule_day_2": MetaTemplateSpec(
            stage="presentation_schedule_day_2",
            meta_template_name="aa_pres_sched_day2_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=5,
            variables=["lead_name", "date", "time", "meeting_link", "consultant_name"],
            description="Presentation schedule Day 2 follow up — 2 days reminder with salary benchmarks",
        ),
        "presentation_schedule_day_3": MetaTemplateSpec(
            stage="presentation_schedule_day_3",
            meta_template_name="aa_pres_sched_day3_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Presentation schedule Day 3 follow up — Prabhu Srinivas success story & consultation reminder",
        ),
        "presentation_done_day_4": MetaTemplateSpec(
            stage="presentation_done_day_4",
            meta_template_name="aa_pres_done_day4_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=4,
            variables=["lead_name", "time", "hours_remaining", "meeting_link"],
            description="Presentation Day follow up — today's the day reminder with countdown",
        ),
        "presentation_schedule_day_5": MetaTemplateSpec(
            stage="presentation_schedule_day_5",
            meta_template_name="aa_pres_sched_day5_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=1,
            variables=["lead_name"],
            description="Presentation schedule Day 5 follow up — Subramani Data Scientist consultation hook",
        ),
        "presentation_schedule_day_10": MetaTemplateSpec(
            stage="presentation_schedule_day_10",
            meta_template_name="aa_pres_sched_day10_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Presentation schedule Day 10 follow up — AI marketing dashboard & placements hook",
        ),
        "presentation_schedule_day_14": MetaTemplateSpec(
            stage="presentation_schedule_day_14",
            meta_template_name="aa_pres_sched_day14_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Presentation schedule Day 14 follow up — last 2 days panel availability & 8-25 LPA",
        ),
        "presentation_schedule_day_30": MetaTemplateSpec(
            stage="presentation_schedule_day_30",
            meta_template_name="aa_pres_sched_day30_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Presentation schedule Day 30 follow up — Maithreyan international success story",
        ),

        # Call Not Picked Follow-ups
        "call_not_picked": MetaTemplateSpec(
            stage="call_not_picked",
            meta_template_name="aa_call_not_picked",
            category="MARKETING",
            language="en_US",
            expected_param_count=2,
            variables=["lead_name", "consultant_name"],
            description="Call not picked Day 1 follow up — reschedule or reply DETAILS",
        ),
        "call_not_picked_day_1": MetaTemplateSpec(
            stage="call_not_picked_day_1",
            meta_template_name="aa_call_not_picked_day1",
            category="MARKETING",
            language="en_US",
            expected_param_count=2,
            variables=["lead_name", "consultant_name"],
            description="Call not picked Day 1 follow up alias",
        ),
        "call_not_picked_day_3": MetaTemplateSpec(
            stage="call_not_picked_day_3",
            meta_template_name="aa_call_not_picked_day3",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Call not picked Day 3 follow up — AI dashboard practical project hook",
        ),
        "call_not_picked_day_7": MetaTemplateSpec(
            stage="call_not_picked_day_7",
            meta_template_name="aa_call_not_picked_day7",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Call not picked Day 7 follow up — 7+ sector background profile request",
        ),
        "call_not_picked_day_14": MetaTemplateSpec(
            stage="call_not_picked_day_14",
            meta_template_name="aa_call_not_picked_day14",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Call not picked Day 14 follow up — final call Subramani panel consultation",
        ),
        "call_not_picked_day_30": MetaTemplateSpec(
            stage="call_not_picked_day_30",
            meta_template_name="aa_call_not_picked_day30",
            category="MARKETING",
            language="en_US",
            expected_param_count=0,
            variables=[],
            description="Call not picked Day 30 follow up — Maithreyan international placement story",
        ),

        # Fee Pending Reminders
        "fee_pending_reminder": MetaTemplateSpec(
            stage="fee_pending_reminder",
            meta_template_name="aa_fee_pending_reminder",
            category="MARKETING",
            language="en_US",
            expected_param_count=5,
            variables=["lead_name", "amount", "due_date", "payment_link", "support_contact"],
            description="Fee pending gentle reminder — amount due, date, pay link, support contact",
        ),
        "fee_pending_day_1": MetaTemplateSpec(
            stage="fee_pending_day_1",
            meta_template_name="aa_fee_pending_reminder",
            category="MARKETING",
            language="en_US",
            expected_param_count=5,
            variables=["lead_name", "amount", "due_date", "payment_link", "support_contact"],
            description="Fee pending Day 1 gentle reminder alias",
        ),
        "fee_pending_day_2": MetaTemplateSpec(
            stage="fee_pending_day_2",
            meta_template_name="aa_fee_pending_day2_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=2,
            variables=["lead_name", "consultant_name"],
            description="Fee pending Day 2 follow up — 2 weeks pending with EMI & scholarship support",
        ),
        "fee_pending_day_4": MetaTemplateSpec(
            stage="fee_pending_day_4",
            meta_template_name="aa_fee_pending_day4_followup",
            category="MARKETING",
            language="en_US",
            expected_param_count=2,
            variables=["lead_name", "consultant_name"],
            description="Fee pending Day 4 follow up — 1 month pending with personal call offer",
        ),

        # Won Onboarding
        "won_onboarding": MetaTemplateSpec(
            stage="won_onboarding",
            meta_template_name="aa_won_onboarding_v3",
            category="MARKETING",
            language="en_US",
            expected_param_count=8,
            variables=[
                "lead_name", "batch_group_link", "first_class_date",
                "first_class_time", "prereading_link", "mentor_name",
                "mentor_contact", "consultant_name",
            ],
            description="Won lead welcome & onboarding checklist",
        ),
        "won_onboarding_v3": MetaTemplateSpec(
            stage="won_onboarding_v3",
            meta_template_name="aa_won_onboarding_v3",
            category="MARKETING",
            language="en_US",
            expected_param_count=8,
            variables=[
                "lead_name", "batch_group_link", "first_class_date",
                "first_class_time", "prereading_link", "mentor_name",
                "mentor_contact", "consultant_name",
            ],
            description="Won lead welcome & onboarding checklist v3",
        ),
        "won_onboarding_v4": MetaTemplateSpec(
            stage="won_onboarding_v4",
            meta_template_name="aa_won_onboarding_v4",
            category="MARKETING",
            language="en_US",
            expected_param_count=8,
            variables=[
                "lead_name", "batch_group_link", "first_class_date",
                "first_class_time", "prereading_link", "mentor_name",
                "mentor_contact", "consultant_name",
            ],
            description="Won lead welcome & onboarding checklist v4",
        ),

        # Smart Intake Follow-ups (5m, 30m, 1h, 6h)
        "followup_5m": MetaTemplateSpec(
            stage="followup_5m",
            meta_template_name="aa_followup_5m",
            category="MARKETING",
            language="en_US",
            expected_param_count=1,
            variables=["lead_name"],
            description="Smart intake 5-minute follow-up",
        ),
        "followup_30m": MetaTemplateSpec(
            stage="followup_30m",
            meta_template_name="aa_followup_30m",
            category="MARKETING",
            language="en_US",
            expected_param_count=1,
            variables=["lead_name"],
            description="Smart intake 30-minute follow-up",
        ),
        "followup_1h": MetaTemplateSpec(
            stage="followup_1h",
            meta_template_name="aa_followup_1h",
            category="MARKETING",
            language="en_US",
            expected_param_count=1,
            variables=["lead_name"],
            description="Smart intake 1-hour follow-up",
        ),
        "followup_6h": MetaTemplateSpec(
            stage="followup_6h",
            meta_template_name="aa_followup_6h",
            category="MARKETING",
            language="en_US",
            expected_param_count=1,
            variables=["lead_name"],
            description="Smart intake 6-hour follow-up",
        ),

        # Admin CRM Alert (Utility — internal alerts use Baileys; not verified on WABA)
        "crm_alert": MetaTemplateSpec(
            stage="crm_alert",
            meta_template_name="aa_crm_alert_v1",
            category="UTILITY",
            language="en",
            expected_param_count=1,
            variables=["alert_message"],
            description="Admin CRM notification alert",
            status="UNVERIFIED",
        ),
    }

    # Reverse lookup by Meta template name
    _BY_META_NAME: Dict[str, MetaTemplateSpec] = {
        spec.meta_template_name: spec for spec in _REGISTRY.values()
    }

    # Authoritative Meta Template Parameter Counts
    PARAM_SPECS: Dict[str, int] = {
        spec.meta_template_name: spec.expected_param_count
        for spec in _REGISTRY.values()
    }

    @classmethod
    def get_spec_for_stage(cls, stage: str) -> Optional[MetaTemplateSpec]:
        """Resolve a MetaTemplateSpec by canonical stage name."""
        clean_stage = (stage or "").strip().lower()
        return cls._REGISTRY.get(clean_stage)

    @classmethod
    def get_spec_by_meta_name(cls, meta_name: str) -> Optional[MetaTemplateSpec]:
        """Resolve a MetaTemplateSpec by Meta template name."""
        clean_name = (meta_name or "").strip()
        return cls._BY_META_NAME.get(clean_name)

    @classmethod
    def is_invalid_template(cls, template_name: str) -> bool:
        """Check if a template name is blacklisted/invalid."""
        clean_name = (template_name or "").strip()
        return clean_name in cls.KNOWN_INVALID_TEMPLATES

    @classmethod
    def get_all_specs(cls) -> Dict[str, MetaTemplateSpec]:
        """Return full copy of registry specs."""
        return dict(cls._REGISTRY)

    @classmethod
    def validate_preflight(
        cls,
        template_name: str,
        language_code: Optional[str] = None,
        params: Optional[List[str]] = None,
        stage: Optional[str] = None,
        lead_id: Optional[int] = None,
        request_id: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """
        FAIL-CLOSED Pre-flight validation before ANY Meta Cloud API template call.
        Guarantees:
          1. Blacklisted / deprecated template names are rejected immediately.
          2. Template name exists in the approved catalog.
          3. params is NEVER None when parameters are expected.
          4. Parameter count matches expected parameter count exactly.
          5. Parameter elements are non-null.

        Emits structured CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED log on any rejection.
        """
        req_prefix = f"[{request_id}] " if request_id else ""
        tmpl_clean = (template_name or "").strip()

        # 1. Blacklist check
        if cls.is_invalid_template(tmpl_clean):
            err_msg = f"Template '{tmpl_clean}' is blacklisted and unapproved in Meta WABA"
            logger.error(
                f"{req_prefix}CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED | template={tmpl_clean} | "
                f"stage={stage} | lead_id={lead_id} | error_code=132001 | reason=blacklisted_template"
            )
            return False, err_msg

        # 2. Existence check
        spec = cls.get_spec_by_meta_name(tmpl_clean)
        if not spec:
            err_msg = f"Template '{tmpl_clean}' does not exist in canonical MetaTemplateRegistry"
            logger.error(
                f"{req_prefix}CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED | template={tmpl_clean} | "
                f"stage={stage} | lead_id={lead_id} | error_code=132001 | reason=unregistered_template"
            )
            return False, err_msg

        # 2b. Approval status check
        if (spec.status or "").strip().upper() != "APPROVED":
            err_msg = f"Template '{tmpl_clean}' is not APPROVED (status={spec.status})"
            logger.error(
                f"{req_prefix}CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED | template={tmpl_clean} | "
                f"stage={stage} | lead_id={lead_id} | status={spec.status} | error_code=132001 | reason=template_not_approved"
            )
            return False, err_msg

        # 2c. Language code check (when explicitly provided by caller)
        if language_code is not None and str(language_code).strip():
            lang_clean = str(language_code).strip()
            if lang_clean != spec.language:
                err_msg = (
                    f"Language mismatch for '{tmpl_clean}': expected '{spec.language}', got '{lang_clean}'"
                )
                logger.error(
                    f"{req_prefix}CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED | template={tmpl_clean} | "
                    f"stage={stage} | lead_id={lead_id} | expected_lang={spec.language} | actual_lang={lang_clean} | "
                    f"error_code=132001 | reason=language_mismatch"
                )
                return False, err_msg

        # 3. Parameters must not be None when expected_count > 0
        expected = spec.expected_param_count
        if expected > 0 and params is None:
            err_msg = f"Template '{tmpl_clean}' expects {expected} parameters but got params=None"
            logger.error(
                f"{req_prefix}CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED | template={tmpl_clean} | "
                f"stage={stage} | lead_id={lead_id} | error_code=132000 | reason=params_none"
            )
            return False, err_msg

        actual = len(params) if params is not None else 0
        if actual != expected:
            err_msg = f"Parameter count mismatch for '{tmpl_clean}': expected {expected}, got {actual}"
            logger.error(
                f"{req_prefix}CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED | template={tmpl_clean} | "
                f"stage={stage} | lead_id={lead_id} | expected={expected} | actual={actual} | "
                f"params={params} | error_code=132000 | reason=param_count_mismatch"
            )
            return False, err_msg

        # 4. Check for None or empty/whitespace-only elements within params
        if params:
            for idx, p in enumerate(params):
                if p is None:
                    err_msg = f"Parameter at index {idx} is None for template '{tmpl_clean}'"
                    logger.error(
                        f"{req_prefix}CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED | template={tmpl_clean} | "
                        f"stage={stage} | lead_id={lead_id} | reason=null_parameter_element"
                    )
                    return False, err_msg
                if not str(p).strip():
                    err_msg = f"Parameter at index {idx} is empty for template '{tmpl_clean}'"
                    logger.error(
                        f"{req_prefix}CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED | template={tmpl_clean} | "
                        f"stage={stage} | lead_id={lead_id} | reason=empty_parameter_element"
                    )
                    return False, err_msg

        logger.info(
            f"{req_prefix}CAMPAIGN_TEMPLATE_PREFLIGHT_PASSED | template={tmpl_clean} | "
            f"stage={stage} | lead_id={lead_id} | language={spec.language} | param_count={actual}"
        )
        return True, "PREFLIGHT_PASSED"

    @classmethod
    def extract_parameters_for_template(
        cls,
        template_name: str,
        lead: Any,
        extra_data: Optional[Dict[str, Any]] = None,
    ) -> Tuple[MetaTemplateSpec, List[str]]:
        """
        Resolve authoritative MetaTemplateSpec and positional parameters by Meta template name.
        Raises ValueError if template is blacklisted, unregistered, unapproved, or param count mismatches.
        """
        tmpl_clean = (template_name or "").strip()
        if cls.is_invalid_template(tmpl_clean):
            raise ValueError(f"Template '{tmpl_clean}' is blacklisted in MetaTemplateRegistry")

        spec = cls.get_spec_by_meta_name(tmpl_clean)
        if not spec:
            raise ValueError(f"Template '{tmpl_clean}' is not registered in MetaTemplateRegistry")

        if (spec.status or "").strip().upper() != "APPROVED":
            raise ValueError(f"Template '{tmpl_clean}' is not APPROVED (status={spec.status})")

        params = cls.extract_parameters_for_stage(spec.stage, lead, extra_data=extra_data)
        if len(params) != spec.expected_param_count:
            raise ValueError(
                f"Extracted param count {len(params)} does not match expected {spec.expected_param_count} "
                f"for template '{tmpl_clean}' (variables={spec.variables})"
            )
        return spec, params

    @classmethod
    def extract_parameters_for_stage(
        cls,
        stage: str,
        lead: Any,
        extra_data: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """
        Extracts canonical positional parameter list for any registered stage.
        """
        from app.services.knowledge_base import AvyKnowledgeProvider
        from app.utils.comm_utils import normalize_name

        extra = extra_data or {}
        raw_data = getattr(lead, "data", {}) if hasattr(lead, "data") else {}
        if not isinstance(raw_data, dict):
            raw_data = {}
        fields = raw_data.get("fields", {}) if isinstance(raw_data.get("fields"), dict) else {}

        def _find_field(*keys: str, default: str = "") -> str:
            for k in keys:
                if k in extra and extra[k]:
                    return str(extra[k]).strip()
                if k in fields and fields[k]:
                    return str(fields[k]).strip()
                if k in raw_data and raw_data[k]:
                    return str(raw_data[k]).strip()
            return default

        lead_name = normalize_name(getattr(lead, "name", "") or "") if getattr(lead, "name", None) else "there"
        lead_id = getattr(lead, "id", 0) or 0
        consultant_name = (
            _find_field("rep_name", "consultant_name", "assignee_name", "caller", "counselor")
            or AvyKnowledgeProvider.get_consultant_name(lead_id)
            or "Lokha"
        )

        clean_stage = (stage or "").strip().lower()

        if clean_stage in ("fresh_lead_welcome", "welcome", "fresh_lead_welcome_v2"):
            return [lead_name, consultant_name]

        elif clean_stage in (
            "fresh_lead_day_1", "fresh_lead_day_1_v2",
            "fresh_lead_day_3", "fresh_lead_day_10", "fresh_lead_day_14", "fresh_lead_day_25", "fresh_lead_day_40",
            "presentation_schedule_day_3", "presentation_schedule_day_10", "presentation_schedule_day_14", "presentation_schedule_day_30",
            "call_not_picked_day_3", "call_not_picked_day_7", "call_not_picked_day_14", "call_not_picked_day_30",
        ):
            return []

        elif clean_stage in (
            "fresh_lead_day_2", "fresh_lead_day_2_v2", "fresh_lead_day_4",
            "presentation_schedule_day_1", "presentation_schedule_day_1_v2",
            "presentation_schedule_day_5",
            "followup_5m", "followup_30m", "followup_1h", "followup_6h"
        ):
            return [lead_name]

        elif clean_stage == "presentation_schedule_day_2":
            p_date = _find_field("date", "presentation_date", "demo_date", default="In 2 Days")
            p_time = _find_field("time", "presentation_time", "demo_time", default="Scheduled Time")
            p_link = _find_field("link", "meeting_link", "demo_link", default="https://analyticsavenue.in")
            return [lead_name, p_date, p_time, p_link, consultant_name]

        elif clean_stage == "presentation_done_day_4":
            p_time = _find_field("time", "presentation_time", default="Today")
            hours_left = _find_field("hours_remaining", "hours_left", "hours", default="a few")
            p_link = _find_field("link", "meeting_link", "demo_link", default="https://analyticsavenue.in")
            return [lead_name, p_time, hours_left, p_link]

        elif clean_stage in ("call_not_picked", "call_not_picked_day_1"):
            return [lead_name, consultant_name]

        elif clean_stage in ("fee_pending_reminder", "fee_pending_day_1"):
            amount = _find_field("amount", "fee_amount", "pending_amount", default="25,000")
            due_date = _find_field("due_date", "date", default="Upcoming Batch")
            pay_link = _find_field("pay_link", "payment_link", "link", default="https://analyticsavenue.in")
            contact = _find_field("support_contact", "contact", default="+91 98408 09548")
            return [lead_name, amount, due_date, pay_link, contact]

        elif clean_stage in ("fee_pending_day_2", "fee_pending_day_4"):
            return [lead_name, consultant_name]

        elif clean_stage in ("won_onboarding", "won_onboarding_v3", "won_onboarding_v4"):
            batch_link = _find_field("batch_group_link", "whatsapp_group_link", "group_link", default="https://chat.whatsapp.com/AnalyticsAvenue")
            class_date = _find_field("first_class_date", "class_date", "start_date", default="Upcoming Saturday")
            class_time = _find_field("first_class_time", "class_time", default="7:00 PM IST")
            prep_link = _find_field("prereading_link", "prep_link", "portal_link", default="https://portal.analyticsavenue.in")
            mentor_name = _find_field("mentor_name", "mentor", default="Lead Mentor")
            mentor_contact = _find_field("mentor_contact", "mentor_phone", default="+91 98408 09548")
            return [
                lead_name, batch_link, class_date, class_time,
                prep_link, mentor_name, mentor_contact, consultant_name,
            ]

        elif clean_stage == "crm_alert":
            return [_find_field("alert_message", default="Alert")]

        return [lead_name]

    _LIVE_WABA_CACHE: Dict[str, Any] = {"fetched_at": 0.0, "details": {}}
    _LIVE_WABA_CACHE_TTL_SECONDS: float = 300.0

    @classmethod
    async def verify_with_meta_waba(cls, waba_id: str, access_token: str) -> Dict[str, Any]:
        """
        Diagnostic helper to query Meta Graph API for template status.
        Returns live verification results from Meta WABA.
        """
        if not waba_id or not access_token:
            return {"status": "UNKNOWN", "reason": "missing_credentials"}

        import re
        url = f"https://graph.facebook.com/v21.0/{waba_id}/message_templates?limit=100"
        headers = {"Authorization": f"Bearer {access_token}"}
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    data = resp.json().get("data", [])
                    catalog = {}
                    details = {}
                    for t in data:
                        name = t.get("name")
                        status = t.get("status")
                        lang = t.get("language")
                        body_params = 0
                        for comp in t.get("components", []) or []:
                            if comp.get("type") == "BODY":
                                nums = [int(m) for m in re.findall(r"\{\{(\d+)\}\}", comp.get("text", "") or "")]
                                body_params = max(nums) if nums else 0
                        catalog[name] = status
                        details[name] = {
                            "status": status,
                            "language": lang,
                            "category": t.get("category"),
                            "body_param_count": body_params,
                        }
                    return {"status": "SUCCESS", "catalog": catalog, "details": details}
                return {"status": "ERROR", "code": resp.status_code, "data": resp.json()}
        except Exception as e:
            return {"status": "ERROR", "error": str(e)}

    @classmethod
    async def verify_template_live_approval(
        cls,
        template_name: str,
        *,
        expected_language: Optional[str] = None,
        waba_id: Optional[str] = None,
        access_token: Optional[str] = None,
        force_refresh: bool = False,
    ) -> Tuple[bool, str]:
        """
        Verify a template's real approval status, language, and param count against Meta WABA
        using a short-lived in-memory cache (5 minutes). Fails closed if template is absent,
        not APPROVED, language-mismatched, or parameter-count-mismatched.
        """
        import time
        from app.config import settings

        tmpl_clean = (template_name or "").strip()
        spec = cls.get_spec_by_meta_name(tmpl_clean)
        if not spec:
            return False, f"Template '{tmpl_clean}' not in MetaTemplateRegistry"

        eff_waba = waba_id if waba_id is not None else getattr(settings, "META_WABA_ID", "")
        eff_token = access_token if access_token is not None else getattr(settings, "WHATSAPP_CLOUD_ACCESS_TOKEN", "")
        if not eff_waba or not eff_token:
            return False, "meta_waba_credentials_missing"

        now_mono = time.monotonic()
        cached_details = cls._LIVE_WABA_CACHE.get("details") or {}
        cache_age = now_mono - float(cls._LIVE_WABA_CACHE.get("fetched_at") or 0.0)
        if force_refresh or not cached_details or cache_age > cls._LIVE_WABA_CACHE_TTL_SECONDS:
            res = await cls.verify_with_meta_waba(eff_waba, eff_token)
            if res.get("status") != "SUCCESS":
                return False, f"meta_waba_verification_failed:{res.get('code') or res.get('error') or res.get('reason')}"
            details_map = res.get("details")
            if not isinstance(details_map, dict):
                # Support simplified {catalog: {name: status}} mocks
                details_map = {
                    k: {"status": v, "language": spec.language if k == tmpl_clean else None, "body_param_count": None}
                    for k, v in (res.get("catalog") or {}).items()
                }
            cls._LIVE_WABA_CACHE = {"fetched_at": now_mono, "details": details_map}
            cached_details = details_map

        meta_info = cached_details.get(tmpl_clean)
        if not meta_info:
            return False, f"Template '{tmpl_clean}' not found on Meta WABA (132001)"

        meta_status = str(meta_info.get("status") or "").strip().upper()
        if meta_status != "APPROVED":
            return False, f"Template '{tmpl_clean}' live Meta status is '{meta_status}', expected 'APPROVED'"

        meta_lang = meta_info.get("language")
        target_lang = expected_language or spec.language
        if meta_lang and target_lang and str(meta_lang).strip() != str(target_lang).strip():
            return False, f"Template '{tmpl_clean}' live Meta language '{meta_lang}' != '{target_lang}'"

        meta_params = meta_info.get("body_param_count")
        if meta_params is not None and int(meta_params) != spec.expected_param_count:
            return False, (
                f"Template '{tmpl_clean}' live Meta param count {meta_params} != registry {spec.expected_param_count}"
            )

        return True, "LIVE_WABA_APPROVED"
