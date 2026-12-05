"""
answer_planner.py — Answer Planning Engine & Mandatory Slot Contract Layer

Generates structured answer plans with intent-specific mandatory factual slots
before LLM generation, ensuring the model has a deterministic schema to fulfill
and preventing slot-coverage failures.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger(__name__)


@dataclass
class AnswerPlan:
    """Structured Answer Plan with required and forbidden factual slots and scope boundaries."""
    intent_path: str
    target_topic: str
    requested_entity: str = ""
    curriculum_phase: Optional[int] = None
    required_facts: List[str] = field(default_factory=list)
    optional_facts: List[str] = field(default_factory=list)
    forbidden_facts: List[str] = field(default_factory=list)
    response_mode: str = "direct"  # "direct" | "progressive" | "consultative"
    next_action: str = ""
    cta_ownership: str = "blueprint"  # "blueprint" (LLM does not invent bridge) | "open"
    suggested_bridge: Optional[str] = None
    max_target_words: int = 110
    requires_bullets: bool = True
    high_risk_intent: bool = False
    is_satisfiable: bool = True
    missing_mandatory_slots: List[str] = field(default_factory=list)
    slot_evidence_map: Dict[str, Any] = field(default_factory=dict)

    # Backward compatibility alias
    @property
    def mandatory_slots(self) -> List[str]:
        return self.required_facts

    @property
    def optional_slots(self) -> List[str]:
        return self.optional_facts

    @property
    def forbidden_slots(self) -> List[str]:
        return self.forbidden_facts

    def to_dict(self) -> Dict[str, Any]:
        return {
            "intent_path": self.intent_path,
            "target_topic": self.target_topic,
            "requested_entity": self.requested_entity,
            "curriculum_phase": self.curriculum_phase,
            "required_facts": self.required_facts,
            "optional_facts": self.optional_facts,
            "forbidden_facts": self.forbidden_facts,
            "response_mode": self.response_mode,
            "next_action": self.next_action,
            "cta_ownership": self.cta_ownership,
            "suggested_bridge": self.suggested_bridge,
            "max_target_words": self.max_target_words,
            "requires_bullets": self.requires_bullets,
            "high_risk_intent": self.high_risk_intent,
            "is_satisfiable": self.is_satisfiable,
            "missing_mandatory_slots": self.missing_mandatory_slots,
        }


class AnswerPlanner:
    """
    Constructs and verifies Answer Plans before LLM generation.
    Deterministic. The LLM must only verbalize the AnswerPlan and not redefine answer scope.
    """

    # ── Intent to Mandatory Slots Mapping ─────────────────────────────────────
    SLOT_DEFINITIONS: Dict[str, Dict[str, Any]] = {
        "COURSE.curriculum_phase1": {
            "phase": 1,
            "required": ["phase_name", "core_modules", "tools", "practical_application"],
            "optional": ["project_mention"],
            "forbidden": ["phase_2_deep_dive", "phase_3_deep_dive", "fee_breakdown", "full_mentor_roster"],
            "response_mode": "progressive",
            "next_action": "phase_2_ml",
            "cta_ownership": "blueprint",
            "suggested_bridge": "Would you like me to walk you through Phase 2 — Machine Learning?",
            "max_words": 90,
            "high_risk": True,
        },
        "COURSE.curriculum_phase2": {
            "phase": 2,
            "required": ["phase_name", "core_modules", "tools", "practical_application"],
            "optional": ["project_mention"],
            "forbidden": ["phase_1_recap", "phase_3_deep_dive", "fee_breakdown"],
            "response_mode": "progressive",
            "next_action": "phase_3_genai",
            "cta_ownership": "blueprint",
            "suggested_bridge": "Would you like me to walk you through Phase 3 — Generative AI?",
            "max_words": 90,
            "high_risk": True,
        },
        "COURSE.curriculum_phase3": {
            "phase": 3,
            "required": ["phase_name", "core_modules", "tools", "practical_application"],
            "optional": ["agentic_ai_mention", "peft_lora_mention"],
            "forbidden": ["phase_1_recap", "phase_2_recap", "fee_breakdown"],
            "response_mode": "progressive",
            "next_action": "program_synthesis",
            "cta_ownership": "blueprint",
            "suggested_bridge": "Would you like me to explain how the 90-day program brings these three phases together through projects?",
            "max_words": 90,
            "high_risk": True,
        },
        "COURSE.curriculum_synthesis": {
            "phase": 4,
            "required": ["journey_overview", "phase_integration", "portfolio_projects"],
            "optional": ["placement_support_overview"],
            "forbidden": ["individual_tool_breakdowns"],
            "response_mode": "consultative",
            "next_action": "consultation",
            "cta_ownership": "blueprint",
            "suggested_bridge": "Would you like to schedule a quick 1:1 consultation with our senior data scientists to evaluate your profile?",
            "max_words": 90,
            "high_risk": True,
        },
        "COURSE.curriculum": {
            "phase": 1,
            "required": ["phase_name", "core_modules", "tools", "practical_application"],
            "optional": ["portfolio_mention"],
            "forbidden": ["phase_2_deep_dive", "phase_3_deep_dive", "fee_breakdown", "full_mentor_roster"],
            "response_mode": "progressive",
            "next_action": "phase_2_ml",
            "cta_ownership": "blueprint",
            "suggested_bridge": "Would you like me to walk you through Phase 2 — Machine Learning?",
            "max_words": 90,
            "high_risk": True,
        },
        "SUPPORT.mentors": {
            "phase": None,
            "required": ["mentor_names", "mentor_roles_and_experience", "mentor_relevance"],
            "optional": ["mentorship_bridge"],
            "forbidden": ["full_curriculum_dump", "fee_breakdown"],
            "response_mode": "direct",
            "next_action": "projects",
            "cta_ownership": "blueprint",
            "suggested_bridge": "Would you like to know about the practical projects you will work on under their guidance?",
            "max_words": 85,
            "high_risk": True,
        },
        "PROJECT.list": {
            "phase": None,
            "required": ["candidate_project_examples", "candidate_vs_org_distinction", "practical_skills"],
            "optional": ["project_bridge"],
            "forbidden": ["full_curriculum_dump", "full_mentor_roster"],
            "response_mode": "direct",
            "next_action": "curriculum_overview",
            "cta_ownership": "blueprint",
            "suggested_bridge": "Would you like to see how these projects fit into the curriculum phases?",
            "max_words": 85,
            "high_risk": True,
        },
        "COURSE.duration": {
            "phase": None,
            "required": ["duration_timeline", "learning_journey", "schedule_mode"],
            "optional": ["duration_bridge"],
            "forbidden": ["fee_breakdown"],
            "response_mode": "direct",
            "next_action": "phase_1_curriculum",
            "cta_ownership": "blueprint",
            "suggested_bridge": "Would you like me to walk you through our Phase 1 Data Analytics curriculum?",
            "max_words": 70,
            "high_risk": True,
        },
        "ENROLLMENT.fees": {
            "phase": None,
            "required": ["fee_policy_custom_track", "emi_option", "consultation_link"],
            "optional": ["scholarship_assessment"],
            "forbidden": ["full_curriculum_dump", "invented_discount"],
            "response_mode": "consultative",
            "next_action": "consultation",
            "cta_ownership": "blueprint",
            "suggested_bridge": "Would you like to speak with our admissions team to explore scholarship and EMI options?",
            "max_words": 75,
            "high_risk": True,
        },
        "SUPPORT.location": {
            "phase": None,
            "required": ["chennai_headquarters", "nationwide_online_mode", "monthly_meetups"],
            "optional": ["location_bridge"],
            "forbidden": ["full_curriculum_dump", "fee_breakdown"],
            "response_mode": "direct",
            "next_action": "consultation",
            "cta_ownership": "open",
            "suggested_bridge": None,
            "max_words": 70,
            "high_risk": True,
        },
        "CAREER.placement": {
            "phase": None,
            "required": ["placement_support_modes", "interview_prep_and_portals", "no_false_guarantees"],
            "optional": ["career_transition_advice"],
            "forbidden": ["false_guarantees"],
            "response_mode": "consultative",
            "next_action": "consultation",
            "cta_ownership": "blueprint",
            "suggested_bridge": "Would you like to speak with our admissions panel regarding the upcoming batch?",
            "max_words": 85,
            "high_risk": True,
        },
    }

    @classmethod
    def create_plan(
        cls,
        intent_path: str,
        user_question: str = "",
        retrieved_chunks: Optional[List[Dict[str, Any]]] = None,
        retrieved_facts: Optional[List[Any]] = None,
        active_topic: str = "",
        pending_action: str = "",
    ) -> AnswerPlan:
        """
        Creates an AnswerPlan tailored to the resolved intent and checks evidence sufficiency.
        """
        chunks = retrieved_chunks or []
        intent_key = intent_path
        if intent_key not in cls.SLOT_DEFINITIONS:
            matched_key = None
            for k in cls.SLOT_DEFINITIONS:
                if k in intent_path or intent_path in k:
                    matched_key = k
                    break
            intent_key = matched_key or "default"

        config = cls.SLOT_DEFINITIONS.get(intent_key, {
            "phase": None,
            "required": ["direct_answer", "helpful_explanation"],
            "optional": [],
            "forbidden": [],
            "response_mode": "direct",
            "next_action": "",
            "cta_ownership": "open",
            "suggested_bridge": None,
            "max_words": 110,
            "high_risk": False,
        })

        required_facts: List[str] = list(config.get("required", config.get("mandatory", [])))
        optional_facts: List[str] = list(config.get("optional", []))
        forbidden_facts: List[str] = list(config.get("forbidden", []))
        suggested_bridge = config.get("suggested_bridge")
        next_action = config.get("next_action", "")
        phase_num = config.get("phase")

        if pending_action == "phase_2_ml":
            suggested_bridge = "Would you like me to walk you through Phase 3 — Generative AI?"
            next_action = "phase_3_genai"
        elif pending_action == "phase_3_genai":
            suggested_bridge = "Would you like me to explain how the 90-day program brings these three phases together through projects?"
            next_action = "program_synthesis"
        elif pending_action == "program_synthesis":
            suggested_bridge = "Would you like to schedule a 1:1 consultation with our senior data scientists to discuss batch timings and admission?"
            next_action = "consultation"

        all_evidence_text = " ".join([c.get("text", "") for c in chunks]).lower()
        if retrieved_facts:
            all_evidence_text += " " + " ".join([str(f) for f in retrieved_facts]).lower()

        slot_evidence_map: Dict[str, Any] = {}
        missing_slots: List[str] = []

        for slot in required_facts:
            satisfied = cls._verify_slot_evidence(slot, all_evidence_text, intent_key)
            slot_evidence_map[slot] = satisfied
            if not satisfied and config.get("high_risk", False):
                missing_slots.append(slot)

        is_satisfiable = len(missing_slots) == 0

        plan = AnswerPlan(
            intent_path=intent_path,
            target_topic=active_topic or intent_key,
            requested_entity=active_topic or intent_key,
            curriculum_phase=phase_num,
            required_facts=required_facts,
            optional_facts=optional_facts,
            forbidden_facts=forbidden_facts,
            response_mode=config.get("response_mode", "direct"),
            next_action=next_action,
            cta_ownership=config.get("cta_ownership", "blueprint"),
            suggested_bridge=suggested_bridge,
            max_target_words=config.get("max_words", 110),
            requires_bullets=True,
            high_risk_intent=config.get("high_risk", False),
            is_satisfiable=is_satisfiable,
            missing_mandatory_slots=missing_slots,
            slot_evidence_map=slot_evidence_map,
        )

        logger.info(
            f"ANSWER_PLAN_CREATED | intent={intent_path} | phase={phase_num} | satisfiable={is_satisfiable} | "
            f"required={required_facts} | forbidden={forbidden_facts}"
        )
        return plan

    @classmethod
    def filter_evidence_for_plan(
        cls,
        plan: AnswerPlan,
        retrieved_chunks: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        Filters retrieved chunks to ONLY include evidence relevant to the AnswerPlan.
        Strictly strips chunks containing forbidden topics prior to LLM prompt generation.
        """
        if not retrieved_chunks:
            return []

        filtered: List[Dict[str, Any]] = []
        forbidden_set = set(plan.forbidden_facts)

        for chunk in retrieved_chunks:
            txt = chunk.get("text", "").lower()
            meta = chunk.get("metadata", {})
            chunk_phase = meta.get("phase")

            # If answering a specific phase, filter out other phase deep-dives
            if plan.curriculum_phase is not None and chunk_phase is not None:
                if chunk_phase != plan.curriculum_phase:
                    continue

            # Check forbidden keywords
            is_forbidden = False
            if "phase_2_deep_dive" in forbidden_set and ("scikit-learn" in txt or "supervised learning" in txt or "xgboost" in txt):
                is_forbidden = True
            elif "phase_3_deep_dive" in forbidden_set and ("langchain" in txt or "langgraph" in txt or "peft" in txt or "transformers" in txt):
                is_forbidden = True
            elif "fee_breakdown" in forbidden_set and ("inr" in txt or "payment plan" in txt or "tuition" in txt) and "fee" not in plan.intent_path.lower():
                is_forbidden = True
            elif "full_mentor_roster" in forbidden_set and ("rizwan" in txt and "prasanna" in txt and "subramani" in txt) and "mentor" not in plan.intent_path.lower():
                is_forbidden = True

            if not is_forbidden:
                filtered.append(chunk)

        # Fallback to original if filtering pruned everything
        return filtered if filtered else retrieved_chunks

    @classmethod
    def _verify_slot_evidence(cls, slot: str, evidence_text: str, intent_key: str) -> bool:
        """Heuristic check to ensure required factual concepts exist in retrieved evidence."""
        if slot in ("next_phase_bridge", "synthesis_bridge", "consultation_bridge", "closing_or_bridge", "duration_bridge", "location_bridge", "project_bridge", "mentorship_bridge"):
            return True

        if not evidence_text.strip():
            return False

        slot_keywords = {
            "phase_name": ["phase", "data analytics", "machine learning", "generative ai", "curriculum"],
            "core_modules": ["python", "sql", "power bi", "excel", "supervised", "transformers", "module", "scikit", "pandas", "spark"],
            "tools": ["python", "sql", "power bi", "excel", "langchain", "faiss", "scikit-learn", "xgboost", "spark", "databricks", "transformers", "langgraph"],
            "practical_application": ["project", "capstone", "portfolio", "real-world", "business", "analytics", "dashboard", "model", "rag", "agent", "workflow", "fine-tuning", "peft", "lora"],
            "journey_overview": ["90", "120", "journey", "program", "foundation", "advanced"],
            "phase_integration": ["phase", "integrate", "analytics", "ml", "genai", "portfolio"],
            "portfolio_projects": ["project", "deliverable", "portfolio", "capstone", "business"],
            "mentor_names": ["subramani", "prasanna", "nishanth", "deepak", "bala", "kishore", "rizwan", "mentor"],
            "mentor_roles_and_experience": ["founder", "scientist", "engineer", "lead", "analyst", "experience", "years", "mnc"],
            "mentor_relevance": ["mentorship", "guidance", "practical", "industry", "support", "1:1"],
            "candidate_project_examples": ["marketing", "supply chain", "churn", "predictive", "rag", "agent", "dashboard", "project"],
            "candidate_vs_org_distinction": ["you will build", "candidate", "portfolio", "hands-on", "students"],
            "practical_skills": ["power bi", "python", "sql", "scikit-learn", "langchain", "spark"],
            "duration_timeline": ["90", "120", "days", "months", "job-ready"],
            "learning_journey": ["phase", "curriculum", "weekend", "live", "hands-on"],
            "schedule_mode": ["online", "weekend", "saturday", "live", "interactive"],
            "fee_policy_custom_track": ["fee", "track", "customized", "varies", "consultation", "program"],
            "emi_option": ["emi", "installment", "0%", "zero percent", "flexible"],
            "consultation_link": ["razorpay", "discussion", "consultation", "link", "pages.razorpay.com"],
            "chennai_headquarters": ["chennai", "nungambakkam", "awfis", "tamil nadu"],
            "nationwide_online_mode": ["online", "nationwide", "live", "interactive", "india"],
            "monthly_meetups": ["meetup", "workshop", "offline", "chennai", "monthly"],
            "placement_support_modes": ["3 mode", "interview", "support", "career", "guidance", "mock"],
            "interview_prep_and_portals": ["job portal", "portal", "resume", "interview", "support"],
            "no_false_guarantees": ["placement", "support", "assistance"],
            "direct_answer": ["analytics avenue", "course", "program", "python", "sql", "ai"],
            "helpful_explanation": ["analytics", "data", "ai", "program"],
        }

        kws = slot_keywords.get(slot, [])
        if not kws:
            return True
        return any(kw in evidence_text for kw in kws)
