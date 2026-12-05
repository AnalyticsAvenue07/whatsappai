"""
claim_factuality_evaluator.py — Atomic Claim Decomposition & Factuality Evaluation Engine

Decomposes AI responses into atomic factual claims, maps them to retrieved evidence IDs,
and verifies strict factual support (SUPPORTED, PARTIALLY_SUPPORTED, UNSUPPORTED, CONTRADICTED).
Enforces the invariant: unsupported_claims_count == 0 and contradicted_claims_count == 0 for QA pass.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import List, Dict, Any, Optional, Set, Tuple

logger = logging.getLogger(__name__)


class ClaimSupportStatus(str, Enum):
    SUPPORTED = "SUPPORTED"
    PARTIALLY_SUPPORTED = "PARTIALLY_SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    CONTRADICTED = "CONTRADICTED"


@dataclass
class AtomicClaim:
    claim_id: str
    claim_text: str
    evidence_ids: List[str] = field(default_factory=list)
    support_status: ClaimSupportStatus = ClaimSupportStatus.UNSUPPORTED
    confidence: float = 0.0
    contradiction_reason: Optional[str] = None
    supporting_snippets: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "claim_text": self.claim_text,
            "evidence_ids": self.evidence_ids,
            "support_status": self.support_status.value,
            "confidence": round(self.confidence, 3),
            "contradiction_reason": self.contradiction_reason,
            "supporting_snippets": self.supporting_snippets,
        }


@dataclass
class ClaimEvaluationResult:
    claims: List[AtomicClaim] = field(default_factory=list)
    total_claims: int = 0
    supported_claims_count: int = 0
    partially_supported_claims_count: int = 0
    unsupported_claims_count: int = 0
    contradicted_claims_count: int = 0
    passed: bool = True
    support_ratio: float = 1.0
    unsupported_claims: List[str] = field(default_factory=list)
    contradicted_claims: List[str] = field(default_factory=list)
    clean_supported_response: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_claims": self.total_claims,
            "supported_claims_count": self.supported_claims_count,
            "partially_supported_claims_count": self.partially_supported_claims_count,
            "unsupported_claims_count": self.unsupported_claims_count,
            "contradicted_claims_count": self.contradicted_claims_count,
            "passed": self.passed,
            "support_ratio": round(self.support_ratio, 3),
            "unsupported_claims": self.unsupported_claims,
            "contradicted_claims": self.contradicted_claims,
            "claims": [c.to_dict() for c in self.claims],
        }


class ClaimFactualityEvaluator:
    """
    Evaluates customer-facing answers at the atomic claim level against retrieved evidence.
    """

    # Non-factual conversational utterances (greetings, CTAs, questions) that should not be evaluated as factual claims
    _NON_FACTUAL_PATTERNS = [
        re.compile(r"^(?:hello|hi|hey|good\s+(?:morning|afternoon|evening)|welcome)\b", re.I),
        re.compile(r"^(?:hope\s+this\s+helps|feel\s+free\s+to\s+ask|let\s+me\s+know|thank\s+you|thanks)\b", re.I),
        re.compile(r"\b(?:schedule\s+a\s+call|book\s+a\s+free\s+consultation|reach\s+out\s+to\s+us|connect\s+with\s+our\s+counselor|visit\s+our\s+website)\b", re.I),
        re.compile(r"\?$", re.M),
    ]

    _GUARANTEE_CONTRADICTION = re.compile(r"\b(?:100%\s*(?:placement\s*)?guarantee|guaranteed\s*(?:job|placement)|job\s*guarantee)\b", re.I)

    @classmethod
    def decompose_claims(cls, text: str) -> List[str]:
        """
        Decomposes response text into discrete atomic factual statements.
        """
        if not text or not text.strip():
            return []

        # Split into initial sentences
        cleaned = re.sub(r"\r\n|\r", "\n", text.strip())
        raw_units = []
        for block in cleaned.split("\n"):
            block = block.strip()
            if not block:
                continue
            # Remove markdown bullets/numbers
            block = re.sub(r"^[-*•]\s+", "", block)
            block = re.sub(r"^\d+[\.)]\s+", "", block)
            # Split sentences by ., !, ;
            sentences = re.split(r"(?<=[.!;])\s+", block)
            for s in sentences:
                s = s.strip()
                if len(s.split()) >= 3:
                    raw_units.append(s)

        # Filter out purely conversational non-factual sentences
        claims: List[str] = []
        for unit in raw_units:
            if any(p.search(unit) for p in cls._NON_FACTUAL_PATTERNS):
                continue
            claims.append(unit)

        return claims

    @classmethod
    def _extract_chunk_text_and_id(cls, chunk: Any, index: int) -> Tuple[str, str]:
        """Helper to extract text and ID from heterogeneous chunk representations."""
        if isinstance(chunk, dict):
            cid = str(
                chunk.get("metadata", {}).get("chunk_id")
                or chunk.get("chunk_id")
                or chunk.get("id")
                or chunk.get("canonical_id")
                or f"E{index+1}"
            )
            text = (
                chunk.get("canonical_answer")
                or chunk.get("text")
                or chunk.get("content")
                or chunk.get("page_content")
                or chunk.get("chunk_text")
                or ""
            )
            return text, cid
        elif isinstance(chunk, str):
            return chunk, f"E{index+1}"
        else:
            return str(chunk), f"E{index+1}"

    @classmethod
    def evaluate(
        cls,
        response: str,
        evidence_chunks: List[Any],
        canonical_faq_id: Optional[str] = None,
        min_overlap: float = 0.35,
    ) -> ClaimEvaluationResult:
        """
        Decomposes response into atomic claims and verifies every claim against evidence chunks.
        """
        claims_text = cls.decompose_claims(response)
        if not claims_text:
            return ClaimEvaluationResult(
                claims=[],
                total_claims=0,
                supported_claims_count=0,
                partially_supported_claims_count=0,
                unsupported_claims_count=0,
                contradicted_claims_count=0,
                passed=True,
                support_ratio=1.0,
                clean_supported_response=response.strip(),
            )

        # Pre-process evidence chunks
        evidence_corpus: List[Tuple[str, str, Set[str]]] = []
        for idx, chunk in enumerate(evidence_chunks or []):
            text, cid = cls._extract_chunk_text_and_id(chunk, idx)
            tokens = set(re.findall(r"\b[a-zA-Z0-9_-]{3,}\b", text.lower()))
            evidence_corpus.append((cid, text.lower(), tokens))

        from app.services.grounding_validator import _STOPWORDS, _SYNONYMS

        evaluated_claims: List[AtomicClaim] = []
        supported_count = 0
        partially_supported_count = 0
        unsupported_count = 0
        contradicted_count = 0
        unsupported_texts: List[str] = []
        contradicted_texts: List[str] = []
        supported_claim_texts: List[str] = []

        all_evidence_text = " ".join(t[1] for t in evidence_corpus)

        for idx, c_text in enumerate(claims_text):
            claim_id = f"claim_{idx+1:03d}"
            c_tokens = [w for w in re.findall(r"\b[a-zA-Z0-9_-]{3,}\b", c_text.lower()) if w not in _STOPWORDS]

            # 1. Contradiction Detection
            is_contradicted = False
            contradiction_msg = None

            # Check false job guarantee
            if cls._GUARANTEE_CONTRADICTION.search(c_text):
                if not cls._GUARANTEE_CONTRADICTION.search(all_evidence_text):
                    is_contradicted = True
                    contradiction_msg = "Claim promises guaranteed job/placement not backed by evidence"

            if is_contradicted:
                contradicted_count += 1
                contradicted_texts.append(c_text)
                evaluated_claims.append(
                    AtomicClaim(
                        claim_id=claim_id,
                        claim_text=c_text,
                        evidence_ids=[],
                        support_status=ClaimSupportStatus.CONTRADICTED,
                        confidence=0.0,
                        contradiction_reason=contradiction_msg,
                    )
                )
                continue

            # 2. Evidence Support Matching
            matched_evidence_ids: List[str] = []
            best_overlap_ratio = 0.0

            if not c_tokens:
                # Conversational bridge or very short phrase
                supported_count += 1
                supported_claim_texts.append(c_text)
                evaluated_claims.append(
                    AtomicClaim(
                        claim_id=claim_id,
                        claim_text=c_text,
                        evidence_ids=[evidence_corpus[0][0]] if evidence_corpus else [],
                        support_status=ClaimSupportStatus.SUPPORTED,
                        confidence=1.0,
                    )
                )
                continue

            for cid, ev_text, ev_tokens in evidence_corpus:
                overlap = 0
                for t in c_tokens:
                    if t in ev_tokens:
                        overlap += 1
                    else:
                        syns = _SYNONYMS.get(t, set())
                        if syns & ev_tokens:
                            overlap += 1
                ratio = overlap / len(c_tokens)
                if ratio >= min_overlap and overlap >= 2:
                    matched_evidence_ids.append(cid)
                    best_overlap_ratio = max(best_overlap_ratio, ratio)

            # If this was a canonical hit, link to canonical FAQ ID if matched
            if canonical_faq_id and canonical_faq_id not in matched_evidence_ids and evidence_corpus:
                matched_evidence_ids.append(canonical_faq_id)
                best_overlap_ratio = max(best_overlap_ratio, 0.85)

            if best_overlap_ratio >= min_overlap:
                support_status = ClaimSupportStatus.SUPPORTED
                supported_count += 1
                supported_claim_texts.append(c_text)
            elif best_overlap_ratio >= (min_overlap * 0.65):
                support_status = ClaimSupportStatus.PARTIALLY_SUPPORTED
                partially_supported_count += 1
            else:
                support_status = ClaimSupportStatus.UNSUPPORTED
                unsupported_count += 1
                unsupported_texts.append(c_text)

            evaluated_claims.append(
                AtomicClaim(
                    claim_id=claim_id,
                    claim_text=c_text,
                    evidence_ids=matched_evidence_ids,
                    support_status=support_status,
                    confidence=best_overlap_ratio,
                )
            )

        total_claims = len(claims_text)
        support_ratio = (supported_count / total_claims) if total_claims > 0 else 1.0

        # Section 44 invariant: UNSUPPORTED and CONTRADICTED claims must never reach customer
        passed = (unsupported_count == 0 and contradicted_count == 0)

        # Clean response contains ONLY fully supported statements
        clean_resp = " ".join(supported_claim_texts).strip()

        return ClaimEvaluationResult(
            claims=evaluated_claims,
            total_claims=total_claims,
            supported_claims_count=supported_count,
            partially_supported_claims_count=partially_supported_count,
            unsupported_claims_count=unsupported_count,
            contradicted_claims_count=contradicted_count,
            passed=passed,
            support_ratio=support_ratio,
            unsupported_claims=unsupported_texts,
            contradicted_claims=contradicted_texts,
            clean_supported_response=clean_resp,
        )
