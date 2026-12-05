"""
quality_gate.py — Central Quality Gate & Hard Invariants Evaluator (Phase 3 & 4)

Enforces that quality_passed and final delivery invariants are evaluated centrally
in a single, authoritative function rather than being mutated ad-hoc across graph nodes.
"""

from __future__ import annotations

import logging
from typing import Dict, Any, Tuple
from app.services.agent_state import (
    AgentState,
    ResponseMode,
    RetrievalStatus,
    EvidenceStatus,
    CoverageStatus,
    GroundingStatus,
    AnswerValidationStatus,
    GenerationStatus,
    AnswerSource,
    AnswerStatus,
)

logger = logging.getLogger(__name__)


class QualityGate:
    """
    Central Quality Gate for all response modes.
    Enforces that RAG, Canonical, Handoff, Greeting, and Fallback responses
    satisfy explicit, non-contradictory invariant rules.
    """

    @classmethod
    def evaluate_response_quality(cls, state: AgentState) -> Tuple[bool, str]:
        """
        Centrally evaluate state and determine quality_passed and status description.
        Returns (quality_passed, reason_string).
        """
        mode_val = state.get("response_mode", ResponseMode.RAG_SINGLE.value)
        try:
            mode = ResponseMode(mode_val) if isinstance(mode_val, str) else mode_val
        except Exception:
            mode = ResponseMode.RAG_SINGLE

        # ── 1. GREETING MODE ──────────────────────────────────────────────────
        if mode == ResponseMode.GREETING:
            # GREETING does not require RAG retrieval or grounding
            return True, "Greeting response valid (deterministic zero-RAG)"

        # ── 2. HANDOFF MODE ───────────────────────────────────────────────────
        if mode == ResponseMode.HANDOFF:
            # HANDOFF does not require RAG retrieval or grounding
            handoff_valid = bool(
                state.get("handoff_eligible", False)
                or state.get("wants_consultation", False)
                or state.get("sales_intent")
                or state.get("handoff_triggered", False)
                or state.get("intent_path") in ("SUPPORT.consultation", "SUPPORT.callback")
            )
            if not handoff_valid:
                return False, "Handoff mode active without valid handoff intent or eligibility"
            return True, "Handoff policy verified and action enqueued"

        # ── 3. CANONICAL MODE ─────────────────────────────────────────────────
        if mode == ResponseMode.CANONICAL:
            has_canonical_answer = bool(state.get("canonical_answer") or state.get("response"))
            ans_val_ok = state.get("answer_validation_status") in (
                AnswerValidationStatus.PASSED.value,
                "PASSED",
                AnswerValidationStatus.NOT_REQUIRED.value,
                "NOT_REQUIRED",
            )
            canonical_valid = has_canonical_answer and ans_val_ok
            if not canonical_valid:
                reasons = []
                if not has_canonical_answer:
                    reasons.append("missing_canonical_answer")
                if not ans_val_ok:
                    reasons.append(f"answer_val_{state.get('answer_validation_status')}")
                return False, f"Canonical contract failed: {', '.join(reasons)}"
            return True, "Canonical FAQ response verified"

        # ── 4. SAFE FALLBACK MODE ─────────────────────────────────────────────
        if mode == ResponseMode.SAFE_FALLBACK:
            # Safe fallbacks deliver a safe message but must never report quality_passed = True
            return False, "Safe fallback delivered"

        # ── 5. RAG RESPONSES (RAG_SINGLE, RAG_MULTI, YES_NO) ──────────────────
        cov_status = state.get("coverage_status", CoverageStatus.PENDING.value)
        grd_status = state.get("grounding_status", GroundingStatus.PENDING.value)
        ans_status = state.get("answer_validation_status", AnswerValidationStatus.PENDING.value)
        ev_status = state.get("evidence_status", EvidenceStatus.PENDING.value)
        ret_status = state.get("retrieval_status", RetrievalStatus.NOT_STARTED.value)

        # Invariant 1: Evidence requirement satisfied (must be FULLY_SUPPORTED or verified deterministic recovery)
        is_evidence_ok = (
            ev_status in (EvidenceStatus.FULLY_SUPPORTED.value, "FULLY_SUPPORTED", "SUFFICIENT")
            and ret_status not in (RetrievalStatus.FAILED.value, "FAILED")
        )

        # Invariant 2: Coverage must be complete
        is_coverage_ok = cov_status in (CoverageStatus.COMPLETE.value, "COMPLETE")

        # Invariant 3: Grounding must be passed
        is_grounding_ok = grd_status in (GroundingStatus.PASSED.value, "PASSED")

        # Invariant 4: Answer validation must be passed
        is_ans_val_ok = ans_status in (AnswerValidationStatus.PASSED.value, "PASSED")

        # Invariant 5: Customer contract safety
        is_contract_ok = state.get("customer_response_valid", True)

        rag_passed = (
            is_evidence_ok
            and is_coverage_ok
            and is_grounding_ok
            and is_ans_val_ok
            and is_contract_ok
        )

        if not rag_passed:
            reasons = []
            if not is_evidence_ok:
                reasons.append(f"evidence_status={ev_status}")
            if not is_coverage_ok:
                reasons.append(f"coverage_status={cov_status}")
            if not is_grounding_ok:
                reasons.append(f"grounding_status={grd_status}")
            if not is_ans_val_ok:
                reasons.append(f"answer_validation_status={ans_status}")
            if not is_contract_ok:
                reasons.append("customer_contract_invalid")
            return False, f"RAG quality gate failed: {', '.join(reasons)}"

        return True, "RAG response satisfied all evidence, coverage, grounding, and validation requirements"


def evaluate_response_quality(state: AgentState) -> Tuple[bool, str]:
    """Top-level convenience function for evaluating central response quality."""
    return QualityGate.evaluate_response_quality(state)
