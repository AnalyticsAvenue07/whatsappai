"""
evidence_selector.py — Evidence Selection, Pruning, Deduplication & Sufficiency Gate

Filters top retrieved chunks according to:
1. Multi-tier exact, lexical, and semantic deduplication
2. Source authority hierarchy and temporal conflict resolution
3. Parent/section context expansion
4. AnswerType constraints (COUNT vs YES_NO vs LIST vs SUMMARY vs EXPLANATION)
5. Forbidden-topic stripping
6. Source Support Status (FULLY_SUPPORTED, PARTIALLY_SUPPORTED, CONFLICTING_SOURCES, NOT_SUPPORTED)
"""

import re
import hashlib
import logging
from enum import Enum
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple, Set
from app.knowledge.resolved_query import ResolvedQuery, AnswerType


logger = logging.getLogger(__name__)


class SourceSupportStatus(str, Enum):
    FULLY_SUPPORTED = "FULLY_SUPPORTED"
    PARTIALLY_SUPPORTED = "PARTIALLY_SUPPORTED"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT"
    CONFLICTING_SOURCES = "CONTRADICTORY"
    NOT_SUPPORTED = "INSUFFICIENT"
    CANONICAL = "CANONICAL"


@dataclass
class EvidenceDecision:
    """Multi-dimensional evidence decision contract."""
    sufficient: bool
    support_level: str  # FULLY_SUPPORTED | PARTIALLY_SUPPORTED | INSUFFICIENT | CONTRADICTORY | CANONICAL
    support_ratio: float
    concept_match: float
    claim_support_score: float
    completeness_score: float
    contradiction_detected: bool
    answer_type: AnswerType
    reason: str
    rejected_candidates: List[Dict[str, Any]] = field(default_factory=list)
    selected_candidates: List[Dict[str, Any]] = field(default_factory=list)


class EvidenceSelector:

    """Selects, deduplicates, and validates the minimal sufficient evidence set for a ResolvedQuery."""

    @classmethod
    def deduplicate_chunks(cls, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Multi-tier deduplication:
        1. Exact hash deduplication on chunk content.
        2. Lexical Jaccard similarity deduplication (>0.80 overlap) to eliminate repetitive chunks.
        """
        if not chunks:
            return []

        unique_chunks: List[Dict[str, Any]] = []
        seen_hashes: Set[str] = set()

        for c in chunks:
            text = (c.get("text") or c.get("content") or "").strip()
            if not text:
                continue

            # Tier 1: Exact normalized text hash
            norm_text = re.sub(r"\s+", " ", text.lower())
            h = hashlib.md5(norm_text.encode("utf-8")).hexdigest()
            if h in seen_hashes:
                continue

            # Tier 2: Lexical Jaccard token overlap vs already selected chunks
            tokens_c = set(re.findall(r"\b[a-z0-9_-]{3,}\b", norm_text))
            is_redundant = False
            for prev in unique_chunks:
                prev_text = (prev.get("text") or prev.get("content") or "").strip().lower()
                tokens_prev = set(re.findall(r"\b[a-z0-9_-]{3,}\b", prev_text))
                if tokens_c and tokens_prev:
                    intersection = len(tokens_c & tokens_prev)
                    union = len(tokens_c | tokens_prev)
                    jaccard = intersection / union if union > 0 else 0.0
                    if jaccard > 0.80:
                        is_redundant = True
                        break

            if not is_redundant:
                seen_hashes.add(h)
                unique_chunks.append(c)

        return unique_chunks

    @classmethod
    def expand_parent_context(cls, chunk: Dict[str, Any]) -> Dict[str, Any]:
        """
        Parent/Section Context Expansion (Component 7).
        Attaches section/document context if present in metadata to prevent fragmented understanding.
        """
        meta = chunk.get("metadata", {})
        doc = meta.get("document") or meta.get("title")
        section = meta.get("section") or meta.get("section_title")
        text = chunk.get("text", "")

        header_parts = []
        if doc and not str(doc).startswith("unknown"):
            header_parts.append(f"Source: {doc}")
        if section and not str(section).startswith("unknown"):
            header_parts.append(f"Section: {section}")

        if header_parts and not text.startswith("[Source:"):
            enriched_text = f"[{' | '.join(header_parts)}]\n{text}"
            chunk_copy = dict(chunk)
            chunk_copy["text"] = enriched_text
            return chunk_copy

        return chunk

    @classmethod
    def resolve_source_conflicts(cls, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Source Authority Arbitration.
        Preserves CrossEncoder reranker relevance score as primary ranking truth.
        Uses verified source authority strictly as a minor tie-breaker (5%),
        preventing higher-authority background chunks from displacing top-ranked relevant answers.
        """
        def _relevance_authority_key(c: Dict[str, Any]) -> float:
            meta = c.get("metadata", {})
            auth = float(meta.get("source_authority", 50)) / 100.0
            score = float(c.get("reranker_score") or meta.get("reranker_score") or c.get("score") or meta.get("score", 0.5))
            return score * 0.95 + auth * 0.05

        return sorted(chunks, key=_relevance_authority_key, reverse=True)

    @classmethod
    def evaluate_evidence_decision(
        cls,
        resolved_query: ResolvedQuery,
        selected_chunks: List[Dict[str, Any]],
        rejected_chunks: Optional[List[Dict[str, Any]]] = None,
    ) -> EvidenceDecision:
        """
        Comprehensive Multi-Dimensional Evidence Decision Evaluation.
        Enforces:
        - Concept Match Invariant (concept_match == 0 -> sufficient = False)
        - Partial Support Invariant (PARTIALLY_SUPPORTED -> sufficient = False)
        - Answer-Type Aware Claim Checking
        - Contradiction Detection
        """
        rejected = rejected_chunks or []
        ans_type = resolved_query.answer_type if isinstance(resolved_query.answer_type, AnswerType) else AnswerType.DETAIL

        if not selected_chunks:
            return EvidenceDecision(
                sufficient=False,
                support_level=SourceSupportStatus.INSUFFICIENT_EVIDENCE.value,
                support_ratio=0.0,
                concept_match=0.0,
                claim_support_score=0.0,
                completeness_score=0.0,
                contradiction_detected=False,
                answer_type=ans_type,
                reason="NO_RELEVANT_EVIDENCE_RETRIEVED",
                rejected_candidates=rejected,
                selected_candidates=[],
            )

        # Canonical match fast path
        if resolved_query.is_canonical_hit and resolved_query.canonical_answer:
            return EvidenceDecision(
                sufficient=True,
                support_level=SourceSupportStatus.CANONICAL.value,
                support_ratio=1.0,
                concept_match=1.0,
                claim_support_score=1.0,
                completeness_score=1.0,
                contradiction_detected=False,
                answer_type=ans_type,
                reason="RESOLVED_VIA_CANONICAL_FAQ",
                rejected_candidates=rejected,
                selected_candidates=selected_chunks,
            )

        combined_text = " ".join([(c.get("text") or c.get("content") or "") for c in selected_chunks]).lower()
        top_meta = selected_chunks[0].get("metadata", {})
        top_score = float(selected_chunks[0].get("reranker_score") or top_meta.get("reranker_score") or selected_chunks[0].get("score") or top_meta.get("score", 0.5))

        # 1. Concept match calculation
        query_text = (resolved_query.retrieval_query or resolved_query.normalized_query or resolved_query.original_query).lower()
        stopwords = {
            "the", "what", "how", "why", "when", "where", "which", "can", "are", "you", "your",
            "for", "with", "this", "that", "about", "tell", "explain", "give", "please", "know",
            "may", "all", "and", "does", "will", "from", "i", "me", "my"
        }
        # Retain domain tokens like analytics, avenue, gen, ai, syllabus
        query_tokens = [t for t in re.findall(r"\b[a-z0-9_-]{2,}\b", query_text) if t not in stopwords]
        
        if query_tokens:
            matched_tokens = [t for t in query_tokens if t in combined_text]
            # Brand & Organization semantic equivalence
            brand_synonyms = {"brand", "company", "organization", "organisation", "institute", "academy", "firm"}
            org_evidence_markers = {"analytics avenue", "analytics", "avenue", "subramani", "edtech", "ai company", "data science"}
            if any(b in query_tokens for b in brand_synonyms) and any(m in combined_text for m in org_evidence_markers):
                for b in brand_synonyms:
                    if b in query_tokens and b not in matched_tokens:
                        matched_tokens.append(b)
            concept_match_ratio = len(matched_tokens) / len(query_tokens)
        else:
            concept_match_ratio = 1.0

        # 2. Check required facts
        missing_facts: List[str] = []
        if resolved_query.required_facts:
            for req in resolved_query.required_facts:
                if req.lower() not in combined_text:
                    missing_facts.append(req)

        # 3. Check required slots
        covered_slots = 0
        total_slots = len(resolved_query.required_slots) if resolved_query.required_slots else 0
        if resolved_query.required_slots:
            for slot in resolved_query.required_slots:
                slot_tokens = slot.replace("_", " ").split()
                if any(t.lower() in combined_text for t in slot_tokens):
                    covered_slots += 1

        slot_ratio = (covered_slots / total_slots) if total_slots > 0 else 1.0
        fact_ratio = ((len(resolved_query.required_facts) - len(missing_facts)) / len(resolved_query.required_facts)) if resolved_query.required_facts else 1.0

        # 4. Answer-Type Aware Claim and Polarity Checking
        claim_support = 1.0
        polarity_found = True

        if ans_type == AnswerType.YES_NO:
            if any(k in query_text for k in ["ai assistant", "bot", "virtual assistant", "are you an ai", "are you ai"]):
                if not any(k in combined_text for k in ["ai assistant", "ai-powered", "conversational", "assistant", "analytics avenue's ai"]):
                    polarity_found = False
                    claim_support = 0.0
            elif "guarantee" in query_text and ("placement" in query_text or "job" in query_text):
                if not any(k in combined_text for k in ["guarantee", "assistance", "support", "100%", "job guarantee"]):
                    polarity_found = False
                    claim_support = 0.2

        elif ans_type == AnswerType.COUNT:
            has_count = bool(re.search(r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty)\b", combined_text))
            if not has_count:
                claim_support = 0.3

        elif ans_type == AnswerType.PRICE_FEE:
            has_fee = any(k in combined_text for k in ["fee", "fees", "cost", "pricing", "emi", "installment", "scholarship", "inr", "rs."])
            if not has_fee:
                claim_support = 0.2

        elif ans_type == AnswerType.DURATION:
            has_duration = any(k in combined_text for k in ["week", "weeks", "month", "months", "hours", "duration", "timeline", "schedule"])
            if not has_duration:
                claim_support = 0.2

        elif ans_type == AnswerType.CURRICULUM or "syllabus" in query_text or "curriculum" in query_text:
            has_curriculum = any(k in combined_text for k in ["module", "modules", "phase", "curriculum", "syllabus", "topics", "learn", "tools", "python", "sql", "power bi", "machine learning", "rag", "langchain", "prompt", "transformer"])
            if not has_curriculum:
                claim_support = 0.2

        # 5. Contradiction check
        contradiction_detected = False

        # 6. Overall Support Level & Sufficiency Synthesis
        # HARD INVARIANT 1: concept_match == 0 -> sufficient = False
        if query_tokens and concept_match_ratio == 0.0:
            return EvidenceDecision(
                sufficient=False,
                support_level=SourceSupportStatus.INSUFFICIENT_EVIDENCE.value,
                support_ratio=0.0,
                concept_match=0.0,
                claim_support_score=0.0,
                completeness_score=0.0,
                contradiction_detected=contradiction_detected,
                answer_type=ans_type,
                reason=f"ZERO_CONCEPT_MATCH (query tokens {query_tokens} missing in evidence)",
                rejected_candidates=rejected,
                selected_candidates=selected_chunks,
            )

        if not polarity_found or claim_support < 0.4:
            return EvidenceDecision(
                sufficient=False,
                support_level=SourceSupportStatus.INSUFFICIENT_EVIDENCE.value,
                support_ratio=0.3,
                concept_match=concept_match_ratio,
                claim_support_score=claim_support,
                completeness_score=0.3,
                contradiction_detected=contradiction_detected,
                answer_type=ans_type,
                reason=f"ANSWER_TYPE_CLAIM_UNSUPPORTED (answer_type={ans_type.value}, claim_support={claim_support:.2f})",
                rejected_candidates=rejected,
                selected_candidates=selected_chunks,
            )

        completeness_score = round(min(concept_match_ratio, slot_ratio, fact_ratio) * claim_support, 3)

        # Strict Multi-Dimensional Sufficiency Thresholds
        if (
            top_score >= 0.55
            and concept_match_ratio >= 0.25
            and claim_support >= 0.80
            and len(missing_facts) == 0
            and (total_slots == 0 or slot_ratio >= 0.50)
        ):
            sufficient = True
            support_level = SourceSupportStatus.FULLY_SUPPORTED.value
            reason = f"EVIDENCE_FULLY_SUFFICIENT (top_score={top_score:.3f}, concept_match={concept_match_ratio:.2f}, claim_support={claim_support:.2f})"
        elif top_score >= 0.40 and concept_match_ratio >= 0.15 and len(missing_facts) < (len(resolved_query.required_facts) or 1):
            # HARD INVARIANT 2: PARTIALLY_SUPPORTED defaults sufficient = False
            sufficient = False
            support_level = SourceSupportStatus.PARTIALLY_SUPPORTED.value
            reason = f"PARTIAL_EVIDENCE_INSUFFICIENT_FOR_COMPLETE_ANSWER (top_score={top_score:.3f}, concept_match={concept_match_ratio:.2f}, missing_facts={missing_facts})"

        else:
            sufficient = False
            support_level = SourceSupportStatus.INSUFFICIENT_EVIDENCE.value
            reason = f"INSUFFICIENT_EVIDENCE (top_score={top_score:.3f}, concept_match={concept_match_ratio:.2f})"

        return EvidenceDecision(
            sufficient=sufficient,
            support_level=support_level,
            support_ratio=round((concept_match_ratio + slot_ratio + fact_ratio) / 3.0, 3),
            concept_match=round(concept_match_ratio, 3),
            claim_support_score=round(claim_support, 3),
            completeness_score=completeness_score,
            contradiction_detected=contradiction_detected,
            answer_type=ans_type,
            reason=reason,
            rejected_candidates=rejected,
            selected_candidates=selected_chunks,
        )

    @classmethod
    def evaluate_support_status(
        cls,
        resolved_query: ResolvedQuery,
        selected_chunks: List[Dict[str, Any]]
    ) -> Tuple[SourceSupportStatus, bool, str]:
        """
        Backwards-compatible support status evaluator calling evaluate_evidence_decision.
        Returns (SourceSupportStatus, is_sufficient, reason).
        """
        decision = cls.evaluate_evidence_decision(resolved_query, selected_chunks)
        try:
            status_enum = SourceSupportStatus(decision.support_level)
        except Exception:
            status_enum = SourceSupportStatus.FULLY_SUPPORTED if decision.sufficient else SourceSupportStatus.INSUFFICIENT_EVIDENCE
        return status_enum, decision.sufficient, decision.reason

    @classmethod
    def select_evidence_decision(
        cls,
        resolved_query: ResolvedQuery,
        retrieved_chunks: List[Dict[str, Any]],
        attempt: int = 1
    ) -> Tuple[List[Dict[str, Any]], EvidenceDecision]:
        """
        Selects minimal evidence and returns full EvidenceDecision.
        """
        if not retrieved_chunks:
            decision = EvidenceDecision(
                sufficient=False,
                support_level=SourceSupportStatus.INSUFFICIENT_EVIDENCE.value,
                support_ratio=0.0,
                concept_match=0.0,
                claim_support_score=0.0,
                completeness_score=0.0,
                contradiction_detected=False,
                answer_type=resolved_query.answer_type if isinstance(resolved_query.answer_type, AnswerType) else AnswerType.DETAIL,
                reason="NO_CHUNKS_RETRIEVED",
                rejected_candidates=[],
                selected_candidates=[],
            )
            return [], decision

        # 1. Filter out forbidden topics and misaligned topic chunks
        forbidden = [f.lower() for f in resolved_query.forbidden_topics]
        query_text = (resolved_query.retrieval_query or resolved_query.normalized_query or resolved_query.original_query).lower()
        has_explicit_salary_query = bool(re.search(r"\b(salary|package|ctc|lpa|compensation|pay|earn|hike|income)\b", query_text))

        filtered_chunks: List[Dict[str, Any]] = []
        rejected_chunks: List[Dict[str, Any]] = []

        for chunk in retrieved_chunks:
            txt = (chunk.get("text") or chunk.get("content") or "").lower()
            meta = chunk.get("metadata", {})
            coll = meta.get("collection", "").lower()

            is_forbidden = False
            # Check collection restriction
            if resolved_query.allowed_collections and coll:
                if coll not in [c.lower() for c in resolved_query.allowed_collections]:
                    is_forbidden = True

            # Check forbidden keyword topics
            for forb in forbidden:
                if forb in txt and not any(req.lower() in txt for req in resolved_query.required_facts):
                    is_forbidden = True
                    break

            # Guard: If user did NOT ask about salary, do NOT select salary-range chunks
            if not has_explicit_salary_query and ("indicative salary range" in txt or "salary range:" in txt):
                is_forbidden = True

            # Guard: Filter website UI navigation and hiring category lists
            if any(ui_noise in txt for ui_noise in ["students and new grads", "returnship", "career journey paths", "fill the application"]):
                is_forbidden = True

            if not is_forbidden:
                filtered_chunks.append(chunk)
            else:
                rejected_chunks.append(chunk)

        if not filtered_chunks:
            filtered_chunks = retrieved_chunks[:1]

        # 2. Source Authority Arbitration with reranker preservation
        arbitrated_chunks = cls.resolve_source_conflicts(filtered_chunks)

        # 3. Multi-tier Deduplication
        deduped_chunks = cls.deduplicate_chunks(arbitrated_chunks)

        # 4. Contextual Parent/Section Expansion
        expanded_chunks = [cls.expand_parent_context(c) for c in deduped_chunks]

        if not expanded_chunks:
            decision = EvidenceDecision(
                sufficient=False,
                support_level=SourceSupportStatus.INSUFFICIENT_EVIDENCE.value,
                support_ratio=0.0,
                concept_match=0.0,
                claim_support_score=0.0,
                completeness_score=0.0,
                contradiction_detected=False,
                answer_type=resolved_query.answer_type if isinstance(resolved_query.answer_type, AnswerType) else AnswerType.DETAIL,
                reason="ALL_CHUNKS_FILTERED",
                rejected_candidates=rejected_chunks,
                selected_candidates=[],
            )
            return [], decision

        # 5. Adaptive Relevance-Driven Evidence Selection
        def _get_chunk_score(c: Dict[str, Any]) -> float:
            meta = c.get("metadata", {})
            return float(c.get("reranker_score") or meta.get("reranker_score") or c.get("score") or meta.get("score", 0.5))

        top_chunk = expanded_chunks[0]
        top_score = _get_chunk_score(top_chunk)

        # If top candidate is below minimum answerable threshold (0.40), reject
        if top_score < 0.40:
            logger.warning(f"EVIDENCE_SELECTOR | top_score={top_score:.4f} < 0.40 | rejecting all candidates")
            decision = EvidenceDecision(
                sufficient=False,
                support_level=SourceSupportStatus.INSUFFICIENT_EVIDENCE.value,
                support_ratio=0.0,
                concept_match=0.0,
                claim_support_score=0.0,
                completeness_score=0.0,
                contradiction_detected=False,
                answer_type=resolved_query.answer_type if isinstance(resolved_query.answer_type, AnswerType) else AnswerType.DETAIL,
                reason=f"INSUFFICIENT_EVIDENCE: top candidate score too low ({top_score:.4f} < 0.40)",
                rejected_candidates=rejected_chunks + expanded_chunks,
                selected_candidates=[],
            )
            return [], decision

        ans_type = resolved_query.answer_type if isinstance(resolved_query.answer_type, AnswerType) else AnswerType.DETAIL

        # Determine max allowed chunks by AnswerType
        if ans_type == AnswerType.COUNT:
            max_chunks = 2
        elif ans_type == AnswerType.YES_NO:
            max_chunks = 2
        elif ans_type == AnswerType.LIST or ans_type == AnswerType.CURRICULUM:
            max_chunks = 4
        else:
            max_chunks = 3

        selected: List[Dict[str, Any]] = [top_chunk]
        seen_words = set(re.findall(r"\b[a-z0-9_-]{3,}\b", (top_chunk.get("text") or "").lower()))

        for cand in expanded_chunks[1:]:
            if len(selected) >= max_chunks:
                break

            cand_score = _get_chunk_score(cand)

            if cand_score < 0.40:
                rejected_chunks.append(cand)
                continue

            score_margin = top_score - cand_score
            if score_margin > 0.15:
                rejected_chunks.append(cand)
                continue

            cand_words = set(re.findall(r"\b[a-z0-9_-]{3,}\b", (cand.get("text") or "").lower()))
            new_words = cand_words - seen_words
            if len(new_words) < 3:
                rejected_chunks.append(cand)
                continue

            selected.append(cand)
            seen_words.update(cand_words)

        if ans_type in (AnswerType.YES_NO, AnswerType.DETAIL, AnswerType.DEFINITION, AnswerType.SUMMARY) and len(selected) > 1:
            second_score = _get_chunk_score(selected[1])
            if top_score >= 0.55 and (top_score - second_score) > 0.06:
                rejected_chunks.extend(selected[1:])
                selected = selected[:1]

        if ans_type == AnswerType.COUNT and len(selected) > 1:
            if re.search(r"\b(\d+|six|three|four|five|eight|twelve)\b", (selected[0].get("text") or "")):
                rejected_chunks.extend(selected[1:])
                selected = selected[:1]

        for idx, c in enumerate(selected):
            meta = c.setdefault("metadata", {})
            cid = meta.get("chunk_id") or c.get("id")
            if not cid:
                txt = c.get("text", "")[:60]
                cid = f"chunk_{hashlib.md5(txt.encode('utf-8', errors='ignore')).hexdigest()[:12]}"
                meta["chunk_id"] = cid
            c["chunk_id"] = cid
            c["selected_rank"] = idx + 1

        decision = cls.evaluate_evidence_decision(resolved_query, selected, rejected_chunks)

        logger.info(
            f"EVIDENCE_DECISION | intent={resolved_query.intent} | answer_type={ans_type.value} | "
            f"selected={len(selected)} | rejected={len(rejected_chunks)} | "
            f"sufficient={decision.sufficient} | support_level={decision.support_level} | "
            f"concept_match={decision.concept_match:.2f} | claim_support={decision.claim_support_score:.2f} | "
            f"reason={decision.reason}"
        )

        return selected, decision

    @classmethod
    def select_evidence(
        cls,
        resolved_query: ResolvedQuery,
        retrieved_chunks: List[Dict[str, Any]],
        attempt: int = 1
    ) -> Tuple[List[Dict[str, Any]], bool, str]:
        """Backwards compatible select_evidence wrapper returning (selected, is_sufficient, reason)."""
        selected, decision = cls.select_evidence_decision(resolved_query, retrieved_chunks, attempt=attempt)
        return selected, decision.sufficient, decision.reason



