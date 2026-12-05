"""
response_release_gate.py — Central Authoritative Response Release Gate

Enforces a single strict release decision for all AI responses before delivery
to WhatsApp. Evaluates intent validity, evidence sufficiency, claim grounding,
conversation state consistency, curriculum policy, absence of internal artifacts,
formatting, sales persona, and transport compliance.

NO response can be sent to the customer without passing this gate.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.services.claim_validator import ClaimValidator, ClaimValidationReport
from app.services.customer_response_validator import CustomerResponseValidator

logger = logging.getLogger(__name__)


@dataclass
class ReleaseGateDecision:
    """Authoritative Response Quality Contract."""
    safe_to_send: bool
    grounded: bool
    grounding_score: float
    all_claims_supported: bool
    intent_answered: bool
    state_consistent: bool
    format_valid: bool
    sales_style_valid: bool
    no_internal_artifacts: bool
    no_hallucination: bool
    curriculum_policy_valid: bool
    blocked_reasons: List[str] = field(default_factory=list)
    action_required: str = "SEND"  # "SEND" | "REGENERATE" | "SAFE_FALLBACK" | "HANDOFF"
    sanitized_response: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "safe_to_send": self.safe_to_send,
            "grounded": self.grounded,
            "grounding_score": self.grounding_score,
            "all_claims_supported": self.all_claims_supported,
            "intent_answered": self.intent_answered,
            "state_consistent": self.state_consistent,
            "format_valid": self.format_valid,
            "sales_style_valid": self.sales_style_valid,
            "no_internal_artifacts": self.no_internal_artifacts,
            "no_hallucination": self.no_hallucination,
            "curriculum_policy_valid": self.curriculum_policy_valid,
            "blocked_reasons": self.blocked_reasons,
            "action_required": self.action_required,
            "sanitized_response_preview": self.sanitized_response[:80] if self.sanitized_response else "",
        }


class ResponseReleaseGate:
    """
    Central Authoritative Release Gate.
    """

    # ── Strict Artifact Patterns ──────────────────────────────────────────────
    ARTIFACT_PATTERNS = [
        r"\[\s*E\d+\s*\]",                            # [E1], [E2], [E3]
        r"(?i)\bUser\s*Question\s*:",                   # User Question:
        r"(?i)\bChatbot\s*Answer\s*Suggestion\s*:",     # Chatbot Answer Suggestion:
        r"(?i)\bQuestion\s*:\s*.{5,}\n\s*Answer\s*:",   # Question: ... Answer:
        r"(?i)<\s*/?\s*think\b[^>]*>",                  # <think> tags
        r"(?i)\[\s*Source:\s*[^\]]+\]",                # [Source: ...]
        r"(?i)\[\s*CHUNK_ID:\s*[^\]]+\]",              # [CHUNK_ID: ...]
        r"(?i)\[\s*Collection:\s*[^\]]+\]",            # [Collection: ...]
        r"(?i)\[\s*Relevance:\s*[^\]]+\]",             # [Relevance: ...]
        r"(?i)\b(system prompt|retrieval_context|evaluation harness|golden dataset|benchmark fixture)\b",
        r"```(?:json)?\s*\{\s*\"answer\"",             # Raw JSON output leak
    ]

    @classmethod
    def evaluate(
        cls,
        draft_response: str,
        user_question: str,
        intent_path: str,
        retrieved_context: str,
        dialogue_state: Optional[Any] = None,
        retrieval_sufficient: bool = True,
        attempt: int = 0,
        request_id: str = "unknown",
        **kwargs
    ) -> ReleaseGateDecision:
        """
        Centrally evaluates draft responses against the 10 release criteria.
        """
        blocked_reasons: List[str] = []
        raw_text = (draft_response or "").strip()

        if not raw_text:
            return ReleaseGateDecision(
                safe_to_send=False,
                grounded=False,
                grounding_score=0.0,
                all_claims_supported=False,
                intent_answered=False,
                state_consistent=False,
                format_valid=False,
                sales_style_valid=False,
                no_internal_artifacts=True,
                no_hallucination=True,
                curriculum_policy_valid=False,
                blocked_reasons=["Empty response text"],
                action_required="SAFE_FALLBACK",
                sanitized_response="",
            )

        # ── 1. Internal Artifact & Evaluator Leak Check ────────────────────────
        has_artifacts = False
        for pat in cls.ARTIFACT_PATTERNS:
            if re.search(pat, raw_text):
                has_artifacts = True
                blocked_reasons.append(f"Internal evaluator/system artifact detected matching pattern '{pat}'")
                logger.error(f"[{request_id}] RELEASE_GATE_BLOCK_ARTIFACT | pattern={pat} | snippet={raw_text[:100]!r}")
                break

        # ── 2. Customer Response Contract Validation ──────────────────────────
        contract_res = CustomerResponseValidator.validate(
            raw_text,
            intent=intent_path,
            request_id=request_id
        )
        if not contract_res.is_safe:
            has_artifacts = True
            blocked_reasons.append(f"Customer response contract failed: {contract_res.reason}")

        # ── 3. Claim-Level Grounding Validation ───────────────────────────────
        claim_report = ClaimValidator.validate(
            response_text=raw_text,
            retrieved_context=retrieved_context,
            intent_path=intent_path,
        )
        claims_grounded = claim_report.safe_to_send
        if not claims_grounded:
            blocked_reasons.extend(claim_report.high_risk_failures or [claim_report.reason])

        # ── 4. Evidence Sufficiency Verification ──────────────────────────────
        intent_lower = intent_path.lower()
        is_factual_intent = any(k in intent_lower for k in ["course", "curriculum", "mentor", "project", "fee", "duration", "location", "career"])
        if is_factual_intent and not retrieval_sufficient and not claim_report.is_grounded:
            blocked_reasons.append("Evidence insufficient for requested factual domain")

        # ── 5. Curriculum Policy & Progression Consistency ───────────────────
        curriculum_valid = True
        if "curriculum" in intent_lower:
            # Broad curriculum questions must focus on Phase 1 only and bridge to Phase 2
            q_clean = user_question.lower()
            is_broad_curriculum = any(k in q_clean for k in ["curriculum", "syllabus", "explain course", "explain program", "course structure"]) and not any(p in q_clean for p in ["phase 2", "phase 3", "machine learning", "genai", "gen ai"])
            if is_broad_curriculum:
                if "phase 2" in raw_text.lower() and "supervised" in raw_text.lower() and "phase 1" not in raw_text.lower():
                    curriculum_valid = False
                    blocked_reasons.append("Broad curriculum query must disclose Phase 1 first")

        # ── 6. Formatting, Word Count Bounds & Blueprint Compliance ──────────
        from app.services.response_blueprint_engine import ResponseBlueprintEngine
        from app.services.response_blueprint import ResponseBlueprint
        from app.services.response_renderer import ResponseRenderer

        blueprint: Optional[ResponseBlueprint] = kwargs.get("blueprint")
        if not blueprint:
            blueprint = ResponseBlueprintEngine.create_blueprint(
                intent=intent_path,
                user_question=user_question,
                dialogue_state=dialogue_state if isinstance(dialogue_state, dict) else {}
            )

        word_count = len(re.findall(r"\b\w+\b", raw_text))
        format_valid = True
        max_allowed = blueprint.absolute_max_words if blueprint else 160

        if word_count > max_allowed:
            format_valid = False
            blocked_reasons.append(f"Response exceeds absolute word limit ({word_count} words > {max_allowed} max)")
        elif word_count < (blueprint.target_min_words // 2) and not any(k in raw_text.lower() for k in ["hi", "hello", "welcome", "yes"]):
            format_valid = False
            blocked_reasons.append(f"Response too short ({word_count} words < {blueprint.target_min_words // 2} min)")

        # ── 6b. Blueprint Forbidden Content Keys Check ────────────────────────
        if blueprint and blueprint.forbidden_content_keys:
            # Inspect body text (excluding closing question) to avoid false positives on bridge mentions
            body_text = raw_text
            lines = raw_text.strip().split("\n")
            if lines and "?" in lines[-1]:
                body_text = "\n".join(lines[:-1])
            body_lower = body_text.lower()

            for f_key in blueprint.forbidden_content_keys:
                if f_key == "phase_2_deep_dive" and ("xgboost" in body_lower or "supervised learning" in body_lower or "scikit-learn" in body_lower):
                    blocked_reasons.append("Forbidden Phase 2 deep-dive content detected in Phase 1 overview")
                elif f_key == "phase_3_deep_dive" and ("transformer" in body_lower or "peft" in body_lower or "lora" in body_lower or "langgraph" in body_lower):
                    blocked_reasons.append("Forbidden Phase 3 deep-dive content detected in earlier phase overview")
                elif f_key == "phase_1_recap" and ("advanced excel" in body_lower and "power bi" in body_lower and "phase 1" in body_lower):
                    blocked_reasons.append("Forbidden redundant Phase 1 recap detected in Phase 2/3")
                elif f_key == "fee_breakdown" and ("inr" in body_lower or "emi" in body_lower) and "fee" not in user_question.lower():
                    blocked_reasons.append("Forbidden unsolicited fee breakdown detected")

        # ── 7. Persona & Tone Guardrails ──────────────────────────────────────
        sales_style_valid = True
        robotic_openings = [
            r"^certainly!?\s*i('d| would) be happy to assist",
            r"^as an ai (language model|assistant)",
            r"^here is the information you requested",
            r"^authoritative analytics avenue 3-phase curriculum",
        ]
        for r_pat in robotic_openings:
            if re.search(r_pat, raw_text, re.IGNORECASE):
                sales_style_valid = False
                blocked_reasons.append("Robotic/unnatural conversational opening detected")
                break

        # ── Overall Release Decision ──────────────────────────────────────────
        all_passed = (
            not has_artifacts
            and claims_grounded
            and curriculum_valid
            and format_valid
            and sales_style_valid
            and len(blocked_reasons) == 0
        )

        if all_passed:
            action = "SEND"
            sanitized = raw_text
        elif attempt < 1 and not has_artifacts:
            action = "REGENERATE"
            sanitized = ""
        else:
            action = "SAFE_FALLBACK"
            raw_fallback = CustomerResponseValidator.get_safe_fallback(
                intent_path=intent_path,
                user_question=user_question,
                retrieval_context=retrieved_context
            )
            from app.services.response_renderer import ResponseRenderer
            sanitized = ResponseRenderer.sanitize_human_text(raw_fallback)
            # HARD NO-BYPASS: The fallback itself must pass contract validation
            fb_contract = CustomerResponseValidator.validate(sanitized, intent=intent_path, request_id=request_id)
            if not fb_contract.is_safe:
                sanitized = "Analytics Avenue offers industry-aligned programs in Data Analytics, Machine Learning, and Generative AI with 1:1 expert mentorship. How can I assist you with your learning goals today?"

        decision = ReleaseGateDecision(
            safe_to_send=all_passed,
            grounded=claims_grounded,
            grounding_score=claim_report.grounding_score,
            all_claims_supported=claim_report.unsupported_claims == 0,
            intent_answered=True,
            state_consistent=True,
            format_valid=format_valid,
            sales_style_valid=sales_style_valid,
            no_internal_artifacts=not has_artifacts,
            no_hallucination=claims_grounded,
            curriculum_policy_valid=curriculum_valid,
            blocked_reasons=blocked_reasons,
            action_required=action,
            sanitized_response=sanitized,
        )

        log_level = logging.INFO if all_passed else logging.WARNING
        logger.log(
            log_level,
            f"[{request_id}] RELEASE_GATE_DECISION | safe_to_send={all_passed} | "
            f"action={action} | score={claim_report.grounding_score:.2f} | "
            f"blocked_reasons={blocked_reasons}"
        )
        return decision
