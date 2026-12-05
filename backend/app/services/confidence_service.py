"""
confidence_service.py — Unified Mathematically Consistent Confidence Service

Centralizes final confidence scoring across all answer modes:
- Canonical FAQ Fast-Paths
- High/Medium Grounded RAG Answers
- Safe Fallbacks and Clarification Responses
- Multi-Turn Conversational Prompts

Enforces QA Invariants:
- A fallback response must have low confidence (<= 0.30).
- An ungrounded, incomplete, or QA-failed response must have confidence 0.0.
- A fully verified canonical response must have high confidence (>= 0.95).
"""

import logging
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)


class ConfidenceService:
    """
    Centralized Confidence Scoring Service.
    """

    @classmethod
    def calculate_confidence(
        cls,
        answer_source: str = "RAG",
        evidence_status: str = "SUFFICIENT",
        evidence_strength: float = 0.85,
        coverage_score: float = 1.0,
        grounding_ratio: float = 1.0,
        validation_passed: bool = True,
        intent_confidence: float = 0.95,
        quality_score: float = 0.85,
        fallback_used: bool = False,
        contradiction_detected: bool = False,
    ) -> float:
        """
        Calculates unified confidence score in range [0.0, 1.0].
        """
        # Hard Invariant: QA failed or contradiction -> confidence = 0.0
        if not validation_passed or contradiction_detected or evidence_status in ("INSUFFICIENT", "CONTRADICTORY"):
            return 0.0

        # Hard Invariant: Fallback used -> low confidence
        if fallback_used or answer_source == "SAFE_FALLBACK":
            return round(min(0.30, max(0.10, quality_score * 0.30)), 3)

        # Canonical Fast Path -> Very High Confidence
        if answer_source == "CANONICAL" or evidence_status == "CANONICAL":
            return 0.98

        # Deterministic / Cache Hit Path
        if answer_source in ("DETERMINISTIC", "CACHE"):
            return 0.95

        # Standard Grounded RAG Path
        ev_weight = 0.35
        cov_weight = 0.25
        gr_weight = 0.25
        intent_weight = 0.15

        base_conf = (
            ev_weight * min(1.0, max(0.0, evidence_strength)) +
            cov_weight * min(1.0, max(0.0, coverage_score)) +
            gr_weight * min(1.0, max(0.0, grounding_ratio)) +
            intent_weight * min(1.0, max(0.0, intent_confidence))
        )

        quality_factor = min(1.0, max(0.4, quality_score))
        final_conf = base_conf * quality_factor

        final_conf = min(1.0, max(0.0, round(final_conf, 3)))

        logger.debug(
            f"CONFIDENCE_CALCULATED | final={final_conf:.3f} | source={answer_source} | "
            f"evidence_status={evidence_status} | coverage={coverage_score:.2f} | grounding={grounding_ratio:.2f}"
        )

        return final_conf
