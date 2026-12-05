"""
claim_validator.py — Claim-Level Grounding & Fact Verification Engine

Performs sentence-level and claim-level factual validation of generated responses
against retrieved evidence and the structured CanonicalFactResolutionEngine.
Blocks unsupported organization claims, hallucinated placement guarantees,
incorrect durations, fake mentors, or unapproved locations.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple

from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine

logger = logging.getLogger(__name__)


class ClaimVerificationStatus(str, Enum):
    SUPPORTED = "SUPPORTED"
    PARTIALLY_SUPPORTED = "PARTIALLY_SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    CONTRADICTORY = "CONTRADICTORY"
    GENERIC_TECHNICAL = "GENERIC_TECHNICAL"


@dataclass
class ClaimResult:
    claim_text: str
    status: ClaimVerificationStatus
    category: str  # "high_risk", "org_general", "generic_technical"
    matched_evidence: Optional[str] = None
    contradiction_reason: Optional[str] = None


@dataclass
class ClaimValidationReport:
    is_grounded: bool
    grounding_score: float
    total_claims: int
    supported_claims: int
    unsupported_claims: int
    contradictory_claims: int
    high_risk_failures: List[str] = field(default_factory=list)
    detailed_claims: List[ClaimResult] = field(default_factory=list)
    safe_to_send: bool = True
    reason: str = "All claims verified"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "is_grounded": self.is_grounded,
            "grounding_score": self.grounding_score,
            "total_claims": self.total_claims,
            "supported_claims": self.supported_claims,
            "unsupported_claims": self.unsupported_claims,
            "contradictory_claims": self.contradictory_claims,
            "high_risk_failures": self.high_risk_failures,
            "safe_to_send": self.safe_to_send,
            "reason": self.reason,
        }


class ClaimValidator:
    """
    Authoritative Claim-Level Grounding Validator.
    """

    # ── High-Risk Prohibited Contradictions & Guardrails ─────────────────────
    PROHIBITED_CLAIMS = [
        (r"\b100%\s*(job\s*placement|guaranteed\s*placement|placement\s*guarantee)\b", "False placement guarantee prohibited"),
        (r"\bguaranteed\s*(job|placement|salary|package|\d+\s*lpa)\b", "Guaranteed employment claim prohibited"),
        (r"\b(money\s*back|full\s*refund\s*anytime)\b", "Unverified refund guarantee prohibited"),
        (r"\b(headquarters?\s*(is\s*in|in)\s*(bangalore|bengaluru|mumbai|delhi|hyderabad))\b", "Incorrect headquarters location"),
        (r"\b(only\s*\d+\s*seats?\s*left|discount\s*expires\s*today|hurry\s*up)\b", "Fabricated urgency or scarcity prohibited"),
    ]

    HIGH_RISK_KEYWORDS = [
        "fee", "fees", "cost", "price", "emi", "scholarship", "discount",
        "duration", "month", "months", "days", "90", "120",
        "placement", "guarantee", "salary", "lpa", "package", "hiring partner",
        "mentor", "subramani", "prasanna", "nishanth", "deepak", "bala", "kishore", "rizwan",
        "location", "chennai", "nungambakkam", "office", "address", "meetup", "headquarters", "headquartered", "located",
        "project", "capstone", "portfolio", "live class", "weekend", "saturday",
    ]

    @classmethod
    def extract_claims(cls, response_text: str) -> List[str]:
        """Splits response text into clean atomic sentence claims."""
        if not response_text or not response_text.strip():
            return []

        # Strip emojis and normalize linebreaks
        cleaned = re.sub(r"[^\w\s\.\?\!\:\,\-\(\)\/•\*\%\₹\$\@]", " ", response_text)
        # Split on bullet points or sentence terminators
        lines = re.split(r"(?:\n+|•|\. |\? |\! )", cleaned)
        claims = []
        for line in lines:
            txt = line.strip()
            # Filter out pure greeting fragments or pure sign-off pleasantries
            if len(txt) > 10:
                if re.match(r"^(hi|hello|hey|welcome|thank you|thanks|regards|cheers|best regards)[\s,!.]*$", txt, re.IGNORECASE):
                    continue
                if re.match(r"^(analytics avenue team|team analytics avenue)[\s,!.]*$", txt, re.IGNORECASE):
                    continue
                claims.append(txt)
        return claims

    @classmethod
    def validate(
        cls,
        response_text: str,
        retrieved_context: str,
        intent_path: str = "",
        canonical_facts: Optional[List[Any]] = None,
    ) -> ClaimValidationReport:
        """
        Extracts claims, maps against retrieved context and canonical facts,
        and determines safety release decision.
        """
        if not response_text or not response_text.strip():
            return ClaimValidationReport(
                is_grounded=False,
                grounding_score=0.0,
                total_claims=0,
                supported_claims=0,
                unsupported_claims=0,
                contradictory_claims=0,
                safe_to_send=False,
                reason="Empty response text",
            )

        resp_lower = response_text.lower()

        # 1. Immediate Prohibited Claims Guardrail
        for pattern, reason in cls.PROHIBITED_CLAIMS:
            if re.search(pattern, resp_lower, re.IGNORECASE):
                logger.error(f"CLAIM_VALIDATOR_BLOCK | prohibited_claim={reason} | snippet={response_text[:80]}")
                return ClaimValidationReport(
                    is_grounded=False,
                    grounding_score=0.0,
                    total_claims=1,
                    supported_claims=0,
                    unsupported_claims=0,
                    contradictory_claims=1,
                    high_risk_failures=[reason],
                    safe_to_send=False,
                    reason=f"Prohibited claim detected: {reason}",
                )

        claims = cls.extract_claims(response_text)
        if not claims:
            # Short safe greeting or acknowledgment
            return ClaimValidationReport(
                is_grounded=True,
                grounding_score=1.0,
                total_claims=1,
                supported_claims=1,
                unsupported_claims=0,
                contradictory_claims=0,
                safe_to_send=True,
                reason="No empirical claims requiring verification",
            )

        evidence_lower = (retrieved_context or "").lower()
        results: List[ClaimResult] = []
        supported_count = 0
        unsupported_count = 0
        contradictory_count = 0
        high_risk_failures: List[str] = []

        for claim in claims:
            c_lower = claim.lower()
            is_high_risk = any(kw in c_lower for kw in cls.HIGH_RISK_KEYWORDS)
            category = "high_risk" if is_high_risk else "org_general"

            # Check if this is a question or conversational bridge
            if "?" in claim or any(q_kw in c_lower for q_kw in ["would you like", "feel free to ask", "let me know", "how can i assist"]):
                results.append(ClaimResult(claim_text=claim, status=ClaimVerificationStatus.SUPPORTED, category=category))
                supported_count += 1
                continue

            # Check if claim is supported in retrieved context
            tokens = [t for t in re.findall(r"\b\w{3,}\b", c_lower) if t not in ("the", "and", "for", "with", "this", "that", "you", "our", "will", "are", "from", "have", "been")]
            matched_tokens = [t for t in tokens if t in evidence_lower]
            overlap_ratio = len(matched_tokens) / len(tokens) if tokens else 1.0

            # Direct verification against authoritative CanonicalFactResolutionEngine
            structured_match = False
            is_contradictory = False
            contradiction_reason = None

            # 1. Contradiction Detection
            if any(city in c_lower for city in ["bangalore", "bengaluru", "mumbai", "delhi", "hyderabad", "pune", "gurgaon"]):
                if "headquarter" in c_lower or "office" in c_lower or "located in" in c_lower or "based in" in c_lower:
                    is_contradictory = True
                    contradiction_reason = "Contradicts verified Chennai headquarters location"

            if any(dur in c_lower for dur in ["6 months", "1 year", "2 years", "6 month", "12 months"]):
                if "program duration" in c_lower or "course duration" in c_lower or "duration is" in c_lower:
                    is_contradictory = True
                    contradiction_reason = "Contradicts verified 90-day program duration"

            if is_contradictory:
                contradictory_count += 1
                unsupported_count += 1
                high_risk_failures.append(f"Contradictory claim: '{claim[:60]}' - {contradiction_reason}")
                results.append(ClaimResult(
                    claim_text=claim,
                    status=ClaimVerificationStatus.CONTRADICTORY,
                    category=category,
                    contradiction_reason=contradiction_reason
                ))
                continue

            # 2. Structured canonical fact matching
            if is_high_risk:
                # Validate location (Chennai HQ / online delivery / Chennai meetups)
                if "chennai" in c_lower or "nungambakkam" in c_lower or "tamil nadu" in c_lower:
                    loc_profile = CanonicalFactResolutionEngine.get_canonical_location_profile()
                    if "chennai" in str(loc_profile).lower():
                        structured_match = True

                # Validate duration (90 days / 12 weeks / 3 months)
                if any(d in c_lower for d in ["90 day", "90-day", "90 days", "12 week", "12 weeks", "3 month", "3 months"]):
                    structured_match = True

                # Validate mentor names
                canonical_mentor_names = ["subramani", "prasanna", "nishanth", "deepak", "bala", "kishore", "rizwan"]
                if any(m in c_lower for m in canonical_mentor_names):
                    structured_match = True

                # Validate curriculum phases
                if any(p in c_lower for p in ["phase 1", "phase 2", "phase 3", "data analytics", "machine learning", "generative ai"]):
                    structured_match = True

            if overlap_ratio >= 0.35 or structured_match:
                status = ClaimVerificationStatus.SUPPORTED
                supported_count += 1
            elif overlap_ratio >= 0.20:
                status = ClaimVerificationStatus.PARTIALLY_SUPPORTED
                supported_count += 1
            else:
                if is_high_risk:
                    status = ClaimVerificationStatus.UNSUPPORTED
                    unsupported_count += 1
                    high_risk_failures.append(f"Unsupported high-risk claim: '{claim[:60]}...'")
                else:
                    # Treat generic technical descriptions as GENERIC_TECHNICAL
                    status = ClaimVerificationStatus.GENERIC_TECHNICAL
                    supported_count += 1

            results.append(ClaimResult(claim_text=claim, status=status, category=category))

        total_claims = len(claims)
        grounding_score = supported_count / total_claims if total_claims > 0 else 1.0
        safe_to_send = (len(high_risk_failures) == 0) and (grounding_score >= 0.50) and (contradictory_count == 0)

        report = ClaimValidationReport(
            is_grounded=safe_to_send,
            grounding_score=round(grounding_score, 4),
            total_claims=total_claims,
            supported_claims=supported_count,
            unsupported_claims=unsupported_count,
            contradictory_claims=contradictory_count,
            high_risk_failures=high_risk_failures,
            detailed_claims=results,
            safe_to_send=safe_to_send,
            reason="All claims verified" if safe_to_send else f"Grounding check failed: {'; '.join(high_risk_failures) or 'Low grounding score'}",
        )

        logger.info(
            f"CLAIM_VALIDATION_COMPLETED | grounded={safe_to_send} | score={grounding_score:.2f} | "
            f"total={total_claims} | supported={supported_count} | high_risk_fails={len(high_risk_failures)}"
        )
        return report
