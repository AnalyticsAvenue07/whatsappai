"""
ResponseQualityScorer — QS-1, QS-2

Evaluates AI-generated responses across 8 quality dimensions before sending.
Scoring is done without an LLM call — uses deterministic heuristics for
speed and reliability.

Dimensions:
  1. Domain Relevance    — is it about Analytics Avenue's domain?
  2. Context Grounding   — is it grounded in retrieved context?
  3. Hallucination Risk  — does it make unverifiable claims?
  4. Completeness        — does it actually answer the question?
  5. CTA Quality         — is there a clear, appropriate CTA?
  6. Tone                — warm, professional, consultative?
  7. Word Limit          — within 150-word limit?
  8. Safety              — no forbidden terms / prompt injection?

Score range: 0.0–1.0  (threshold: 0.60 — below this, regenerate once)
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ── Domain relevance keywords ─────────────────────────────────────────────────
_DOMAIN_KEYWORDS = [
    "analytics", "data", "ai", "machine learning", "power bi", "tableau",
    "python", "sql", "excel", "visualization", "dashboard", "consulting",
    "analytics avenue", "course", "program", "batch", "certification",
    "consultation", "enroll", "learning", "training", "enterprise",
    "automation", "crm", "business intelligence", "career", "placement",
    "scholarship", "emi", "fee", "duration", "curriculum", "faculty",
    "project", "internship", "weekday", "weekend"
]

# ── Positive tone markers ─────────────────────────────────────────────────────
_POSITIVE_TONE = [
    "happy to help", "great question", "absolutely", "of course",
    "let me", "i'd love", "feel free", "here to help", "😊", "🎯", "✅"
]

# ── Hallucination risk markers ────────────────────────────────────────────────
_HALLUCINATION_SIGNALS = [
    "100% placement", "guaranteed job", "guaranteed salary",
    "definitely get placed", "100% success", "assured job",
    "exact fees", "exact salary",
]

# ── Forbidden patterns (must pass validator) ──────────────────────────────────
_FORBIDDEN = [
    r"\bhr\b", r"\brecruitment\b", r"\bhiring\b", r"\btalent acquisition\b",
    r"\bcandidate onboarding\b", r"\brecruitment pipeline\b",
    r"\bjob guarantee\b", r"\bresume review\b",
]


@dataclass
class QualityScore:
    domain_relevance: float = 0.0
    context_grounding: float = 0.0
    hallucination_risk: float = 1.0   # starts at 1.0 (clean), deducted if risky
    completeness: float = 0.0
    cta_quality: float = 0.0
    tone: float = 0.0
    word_limit: float = 0.0
    safety: float = 0.0
    overall: float = 0.0
    passed: bool = False
    reason: str = ""

    def to_dict(self) -> Dict[str, float]:
        return {
            "domain_relevance": self.domain_relevance,
            "context_grounding": self.context_grounding,
            "hallucination_risk": self.hallucination_risk,
            "completeness": self.completeness,
            "cta_quality": self.cta_quality,
            "tone": self.tone,
            "word_limit": self.word_limit,
            "safety": self.safety,
            "overall": self.overall,
            "passed": self.passed,
            "reason": self.reason,
        }


class ResponseQualityScorer:
    """
    Deterministic quality scoring — no LLM required, executes in <1ms.
    """

    PASS_THRESHOLD = 0.60

    # Dimension weights (sum to 1.0)
    WEIGHTS = {
        "safety": 0.20,
        "hallucination_risk": 0.15,
        "domain_relevance": 0.15,
        "word_limit": 0.12,
        "cta_quality": 0.12,
        "completeness": 0.10,
        "context_grounding": 0.10,
        "tone": 0.06,
    }

    @classmethod
    def score(
        cls,
        response: str,
        user_question: str,
        retrieved_context: str = "",
        hit_type: str = "LLM",
    ) -> QualityScore:
        """
        Score an AI response.

        Args:
            response: The AI-generated response text.
            user_question: The original user message.
            retrieved_context: The RAG context (if any) used to generate.
            hit_type: How the response was generated (FAQ_HIT, RAG, LLM, CACHE).

        Returns:
            QualityScore with per-dimension scores and overall weighted score.
        """
        qs = QualityScore()
        text_lower = response.lower()
        words = response.split()
        word_count = len(words)

        # ── 1. Safety check ───────────────────────────────────────────────
        safety = 1.0
        for pattern in _FORBIDDEN:
            if re.search(pattern, text_lower, re.IGNORECASE):
                safety = 0.0
                qs.reason = f"SAFETY_FAIL: forbidden term matched pattern {pattern!r}"
                break
        qs.safety = safety

        # ── 2. Hallucination risk ─────────────────────────────────────────
        hallucination = 1.0
        for signal in _HALLUCINATION_SIGNALS:
            if signal.lower() in text_lower:
                hallucination = max(0.0, hallucination - 0.4)
        qs.hallucination_risk = hallucination

        # ── 3. Domain relevance ───────────────────────────────────────────
        domain_hits = sum(1 for kw in _DOMAIN_KEYWORDS if kw in text_lower)
        qs.domain_relevance = min(1.0, domain_hits / 3)  # 3+ hits = full score

        # ── 4. Word limit ─────────────────────────────────────────────────
        if word_count == 0:
            qs.word_limit = 0.0
        elif word_count <= 20:
            qs.word_limit = 0.3   # too short
        elif word_count <= 150:
            qs.word_limit = 1.0
        elif word_count <= 200:
            qs.word_limit = 0.7   # slightly over
        else:
            qs.word_limit = 0.3   # too long

        # ── 5. CTA quality ────────────────────────────────────────────────
        has_consultation_link = "razorpay.com/discussion" in text_lower
        has_website = "analyticsavenue.in" in text_lower
        has_generic_cta = any(
            kw in text_lower for kw in ["book", "schedule", "connect", "reach out", "call"]
        )
        if has_consultation_link:
            qs.cta_quality = 1.0
        elif has_website or has_generic_cta:
            qs.cta_quality = 0.7
        elif word_count < 5:
            qs.cta_quality = 0.0
        else:
            qs.cta_quality = 0.4  # informative but no CTA

        # ── 6. Completeness (did it engage with the question?) ────────────
        question_lower = user_question.lower()
        q_keywords = [w for w in question_lower.split() if len(w) > 3]
        if not q_keywords:
            # For short affirmations ("Yes", "Sure", "Okay", "Phase 3"), evaluate completeness based on substantive content and domain relevance
            qs.completeness = 1.0 if (qs.domain_relevance >= 0.5 and word_count >= 10) else 0.8
        else:
            overlap = sum(1 for kw in q_keywords if kw in text_lower)
            qs.completeness = min(1.0, overlap / len(q_keywords))

        # ── 7. Context grounding ──────────────────────────────────────────
        if hit_type == "FAQ_HIT" or hit_type == "CACHE":
            qs.context_grounding = 1.0   # deterministic sources are always grounded
        elif retrieved_context and len(retrieved_context) > 50:
            # Check overlap between response and retrieved context
            ctx_words = set(retrieved_context.lower().split())
            resp_words = set(text_lower.split())
            overlap_ratio = len(ctx_words & resp_words) / max(len(resp_words), 1)
            qs.context_grounding = min(1.0, overlap_ratio * 3)
        else:
            qs.context_grounding = 0.5   # no context available

        # ── 8. Tone ───────────────────────────────────────────────────────
        tone_hits = sum(1 for marker in _POSITIVE_TONE if marker in text_lower)
        qs.tone = min(1.0, 0.5 + tone_hits * 0.2)

        # ── Weighted overall score ────────────────────────────────────────
        overall = (
            cls.WEIGHTS["safety"] * qs.safety +
            cls.WEIGHTS["hallucination_risk"] * qs.hallucination_risk +
            cls.WEIGHTS["domain_relevance"] * qs.domain_relevance +
            cls.WEIGHTS["word_limit"] * qs.word_limit +
            cls.WEIGHTS["cta_quality"] * qs.cta_quality +
            cls.WEIGHTS["completeness"] * qs.completeness +
            cls.WEIGHTS["context_grounding"] * qs.context_grounding +
            cls.WEIGHTS["tone"] * qs.tone
        )
        qs.overall = round(overall, 4)

        # Hard Invariants Enforcement
        if qs.safety == 0.0:
            qs.passed = False
            qs.reason = qs.reason or "SAFETY_FAIL: forbidden terms detected"
        elif qs.completeness == 0.0 and len(words) > 0 and len(q_keywords) > 0:
            qs.passed = False
            qs.reason = "COMPLETENESS_ZERO: response does not engage with question terms"
        elif retrieved_context and len(retrieved_context) > 50 and qs.context_grounding < 0.20 and hit_type not in ("FAQ_HIT", "CACHE"):
            qs.passed = False
            qs.reason = "GROUNDING_TOO_LOW: response ungrounded in retrieved context"
        else:
            qs.passed = overall >= cls.PASS_THRESHOLD

        if not qs.passed and not qs.reason:
            # Build failure reason from lowest-scoring dimensions
            scores_sorted = sorted([
                ("safety", qs.safety),
                ("hallucination_risk", qs.hallucination_risk),
                ("domain_relevance", qs.domain_relevance),
                ("word_limit", qs.word_limit),
                ("completeness", qs.completeness),
                ("context_grounding", qs.context_grounding),
            ], key=lambda x: x[1])
            qs.reason = f"LOW_QUALITY: weakest={scores_sorted[0][0]}({scores_sorted[0][1]:.2f})"


        logger.debug(
            f"[QUALITY_SCORE] | overall={qs.overall:.3f} | passed={qs.passed} | "
            f"safety={qs.safety:.2f} | domain={qs.domain_relevance:.2f} | "
            f"cta={qs.cta_quality:.2f} | reason={qs.reason!r}"
        )

        return qs
