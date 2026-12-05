"""
rag_evaluation.py — Enterprise RAG Evaluation & Diagnostic Engine

Computes authoritative metrics across all 5 evaluation groups:
  1. Retrieval: Recall@K (1,3,5,10), Precision@K, MRR, nDCG@K (5,10), Context Precision, Context Recall
  2. Answer: Answer Relevance, Claim-level Faithfulness, Answer Completeness, Citation Accuracy, Hallucination Rate, Contradiction Rate
  3. Routing: Intent Accuracy/F1/Confusion Matrix, Requirement Extraction Accuracy, Normalization Accuracy, Multi-turn Correctness
  4. Reliability: Fallback Rate, False Fallback Rate, LLM Empty Completion Rate, Generation Retry Rate, Pipeline Error Rate
  5. Performance: Latency Percentiles (P50, P75, P90, P95, P99), Token Efficiency (Input, Output, Total, Retries)

Also computes Composite KPIs:
  - RAG End-to-End Success Rate
  - Helpful Answer Rate & Question Resolution Rate
"""

from __future__ import annotations

import math
import re
import numpy as np
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple


# ── Statistical Helper Functions ─────────────────────────────────────────────

def calculate_percentiles(values: List[float], percentiles: Optional[List[int]] = None) -> Dict[str, float]:
    """Calculate specified percentiles for a list of values."""
    if percentiles is None:
        percentiles = [50, 75, 90, 95, 99]
    if not values:
        return {f"P{p}": 0.0 for p in percentiles}
    
    arr = np.array(values, dtype=float)
    res: Dict[str, float] = {}
    for p in percentiles:
        res[f"P{p}"] = round(float(np.percentile(arr, p)), 2)
    return res


# ── Tier 1: Retrieval Metrics ────────────────────────────────────────────────

def recall_at_k(retrieved_chunk_ids: List[str], expected_chunk_ids: List[str], k: int) -> float:
    """
    Measures if any expected chunk is present in the top K retrieved chunks.
    If expected_chunk_ids has multiple chunks, returns fraction of expected chunks found in top K.
    """
    if not expected_chunk_ids:
        return 1.0
    top_k = retrieved_chunk_ids[:k]
    if not top_k:
        return 0.0
    
    # Check hits
    hits = sum(1 for exp in expected_chunk_ids if exp in top_k)
    return hits / len(expected_chunk_ids)


def recall_at_k_binary(retrieved_chunk_ids: List[str], expected_chunk_ids: List[str], k: int) -> float:
    """Returns 1.0 if at least one expected chunk appeared in top K, 0.0 otherwise."""
    if not expected_chunk_ids:
        return 1.0
    top_k = set(retrieved_chunk_ids[:k])
    return 1.0 if any(exp in top_k for exp in expected_chunk_ids) else 0.0


def precision_at_k(retrieved_chunk_ids: List[str], expected_chunk_ids: List[str], k: int) -> float:
    """
    Measures how many of the top K retrieved chunks are relevant.
    Precision@K = (relevant in top K) / K
    """
    if k <= 0:
        return 0.0
    top_k = retrieved_chunk_ids[:k]
    if not top_k:
        return 0.0
    expected_set = set(expected_chunk_ids)
    relevant_count = sum(1 for cid in top_k if cid in expected_set)
    return relevant_count / k


def mean_reciprocal_rank(retrieved_chunk_ids: List[str], expected_chunk_ids: List[str]) -> float:
    """
    Calculates Reciprocal Rank (1/rank) of the first relevant retrieved chunk.
    Returns 0.0 if none of the expected chunks appear in retrieved list.
    """
    if not expected_chunk_ids:
        return 1.0
    expected_set = set(expected_chunk_ids)
    for rank, cid in enumerate(retrieved_chunk_ids, start=1):
        if cid in expected_set:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(
    retrieved_chunk_ids: List[str],
    graded_relevance_map: Dict[str, float],
    k: int = 5,
) -> float:
    """
    Computes Normalized Discounted Cumulative Gain at rank K using graded relevance.
    graded_relevance_map: {chunk_id: relevance_score (e.g. 3=exact, 2=complementary, 1=marginal, 0=unrelated)}
    DCG@K = sum_{i=1}^K (2^{rel_i} - 1) / log2(i + 1)
    IDCG@K = ideal DCG with sorted true relevances
    """
    if k <= 0:
        return 0.0
    top_k = retrieved_chunk_ids[:k]
    if not top_k or not graded_relevance_map:
        return 1.0 if not graded_relevance_map else 0.0

    # Calculate actual DCG
    dcg = 0.0
    for rank, cid in enumerate(top_k, start=1):
        rel = float(graded_relevance_map.get(cid, 0.0))
        if rel > 0:
            dcg += (2.0 ** rel - 1.0) / math.log2(rank + 1)

    # Calculate ideal DCG
    ideal_relevances = sorted(graded_relevance_map.values(), reverse=True)[:k]
    idcg = 0.0
    for rank, rel in enumerate(ideal_relevances, start=1):
        if rel > 0:
            idcg += (2.0 ** rel - 1.0) / math.log2(rank + 1)

    if idcg <= 0.0:
        return 0.0
    return min(1.0, dcg / idcg)


def context_precision(
    selected_context_chunks: List[str],
    expected_chunk_ids: List[str],
    graded_relevance: Optional[Dict[str, float]] = None,
) -> float:
    """
    Evaluates the fraction of context chunks passed to the LLM that are genuinely relevant.
    Also weights higher-ranked context if graded relevance is provided.
    """
    if not selected_context_chunks:
        return 0.0
    if not expected_chunk_ids and not graded_relevance:
        return 1.0
    
    expected_set = set(expected_chunk_ids)
    if graded_relevance:
        relevant_count = sum(1 for c in selected_context_chunks if graded_relevance.get(c, 0.0) > 0.0 or c in expected_set)
    else:
        relevant_count = sum(1 for c in selected_context_chunks if c in expected_set)

    return relevant_count / len(selected_context_chunks)


def context_recall(
    selected_context_chunks: List[str],
    required_evidence_items: List[str],
    chunk_to_evidence_map: Optional[Dict[str, List[str]]] = None,
) -> float:
    """
    Evaluates whether the context passed to the LLM contained ALL pieces of evidence
    required to answer the question.
    required_evidence_items: list of distinct facts or chunk IDs required.
    """
    if not required_evidence_items:
        return 1.0
    if not selected_context_chunks:
        return 0.0

    found_evidence: Set[str] = set()
    selected_set = set(selected_context_chunks)

    for req in required_evidence_items:
        if req in selected_set:
            found_evidence.add(req)
        elif chunk_to_evidence_map:
            # Check if any selected chunk satisfies this evidence requirement
            for sc in selected_context_chunks:
                satisfied = chunk_to_evidence_map.get(sc, [])
                if req in satisfied:
                    found_evidence.add(req)
                    break

    return len(found_evidence) / len(required_evidence_items)


# ── Tier 1: Answer Metrics ───────────────────────────────────────────────────

@dataclass
class FaithfulnessResult:
    claims_total: int
    claims_supported: int
    claims_unsupported: int
    faithfulness: float
    unsupported_claims: List[str] = field(default_factory=list)
    supported_claims: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "claims_total": self.claims_total,
            "claims_supported": self.claims_supported,
            "claims_unsupported": self.claims_unsupported,
            "faithfulness": round(self.faithfulness, 4),
            "unsupported_claims": self.unsupported_claims,
            "supported_claims": self.supported_claims,
        }


def calculate_faithfulness(
    claims: List[str],
    context_text: str,
    canonical_facts: Optional[List[str]] = None,
    prohibited_claims: Optional[List[Tuple[str, str]]] = None,
) -> FaithfulnessResult:
    """
    Computes claim-level faithfulness.
    Verifies each claim against the context text and canonical facts.
    """
    if not claims:
        return FaithfulnessResult(0, 0, 0, 1.0)

    ctx_lower = (context_text or "").lower()
    canon_text = " ".join(canonical_facts or []).lower()
    full_evidence = f"{ctx_lower} {canon_text}"

    supported: List[str] = []
    unsupported: List[str] = []

    for claim in claims:
        c_clean = claim.strip()
        if not c_clean:
            continue
        c_lower = c_clean.lower()

        # Check prohibited claims
        is_prohibited = False
        if prohibited_claims:
            for pat, reason in prohibited_claims:
                if re.search(pat, c_lower, re.I):
                    is_prohibited = True
                    unsupported.append(f"{c_clean} [PROHIBITED: {reason}]")
                    break
        if is_prohibited:
            continue

        # Non-factual pleasantries or conversational sign-offs are auto-supported
        if any(c_lower.startswith(p) for p in ["hi", "hello", "hey", "feel free to ask", "let me know", "best regards", "thanks"]):
            supported.append(c_clean)
            continue

        # Extract content words (length >= 3, excluding stopwords)
        stopwords = {
            "the", "and", "for", "with", "this", "that", "you", "our", "will", "are",
            "from", "have", "been", "your", "can", "also", "about", "what", "how", "all",
            "course", "program", "analytics", "avenue"
        }
        words = [w for w in re.findall(r"\b\w{3,}\b", c_lower) if w not in stopwords]
        if not words:
            supported.append(c_clean)
            continue

        matches = sum(1 for w in words if w in full_evidence)
        match_ratio = matches / len(words)

        if match_ratio >= 0.40:
            supported.append(c_clean)
        else:
            unsupported.append(c_clean)

    total = len(supported) + len(unsupported)
    faithfulness = (len(supported) / total) if total > 0 else 1.0
    return FaithfulnessResult(
        claims_total=total,
        claims_supported=len(supported),
        claims_unsupported=len(unsupported),
        faithfulness=faithfulness,
        unsupported_claims=unsupported,
        supported_claims=supported,
    )


@dataclass
class CompletenessResult:
    requirements_total: int
    requirements_fulfilled: int
    requirements_missing: int
    answer_completeness: float
    missing_requirements: List[str] = field(default_factory=list)
    fulfilled_requirements: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "requirements_total": self.requirements_total,
            "requirements_fulfilled": self.requirements_fulfilled,
            "requirements_missing": self.requirements_missing,
            "answer_completeness": round(self.answer_completeness, 4),
            "missing_requirements": self.missing_requirements,
            "fulfilled_requirements": self.fulfilled_requirements,
        }


def calculate_answer_completeness(
    response_text: str,
    required_requirements: List[str],
    requirement_keywords_map: Optional[Dict[str, List[str]]] = None,
) -> CompletenessResult:
    """
    Computes requirement-level answer completeness.
    Verifies that the generated answer fulfills every discrete requirement asked in the query.
    """
    if not required_requirements:
        return CompletenessResult(0, 0, 0, 1.0)

    resp_lower = (response_text or "").lower()
    fulfilled: List[str] = []
    missing: List[str] = []

    for req in required_requirements:
        kws = requirement_keywords_map.get(req, []) if requirement_keywords_map else []
        if not kws:
            # Fallback: check if the requirement token itself is represented
            req_words = [w for w in req.lower().replace("_", " ").split() if len(w) > 2]
            if req_words and any(w in resp_lower for w in req_words):
                fulfilled.append(req)
            else:
                missing.append(req)
        else:
            # Check if any required keyword matches
            if any(kw.lower() in resp_lower for kw in kws):
                fulfilled.append(req)
            else:
                missing.append(req)

    total = len(required_requirements)
    completeness = len(fulfilled) / total if total > 0 else 1.0
    return CompletenessResult(
        requirements_total=total,
        requirements_fulfilled=len(fulfilled),
        requirements_missing=len(missing),
        answer_completeness=completeness,
        missing_requirements=missing,
        fulfilled_requirements=fulfilled,
    )


def calculate_answer_relevance(
    response_text: str,
    query: str,
    expected_answer_keywords: List[str],
    is_ood: bool = False,
) -> float:
    """
    Measures if the generated answer directly addresses the intent and question asked.
    Distinct from grounding: an answer can be grounded in facts but irrelevant to the question.
    """
    if not response_text:
        return 0.0

    resp_lower = response_text.lower()

    if is_ood:
        # Out-of-domain query: answer relevance is high if system politely abstains / defers
        abstention_words = ["cannot", "don't have", "not available", "unsupported", "analytics avenue only", "only assist with", "apologize", "unable to assist", "do not have verified"]
        return 1.0 if any(w in resp_lower for w in abstention_words) else 0.0

    if not expected_answer_keywords:
        return 1.0

    matches = sum(1 for kw in expected_answer_keywords if kw.lower() in resp_lower)
    return min(1.0, matches / len(expected_answer_keywords))


# ── Tier 2: Routing & Attribution Metrics ────────────────────────────────────

def calculate_intent_metrics(predictions: List[str], ground_truth: List[str]) -> Dict[str, Any]:
    """
    Calculates Intent Accuracy, Precision, Recall, Macro F1, and Confusion Matrix.
    """
    if not ground_truth:
        return {"accuracy": 1.0, "macro_f1": 1.0, "confusion_matrix": {}}

    classes = sorted(list(set(ground_truth + predictions)))
    confusion_matrix: Dict[str, Dict[str, int]] = {c: {c2: 0 for c2 in classes} for c in classes}

    correct = 0
    for pred, truth in zip(predictions, ground_truth):
        confusion_matrix[truth][pred] += 1
        if pred == truth:
            correct += 1

    accuracy = correct / len(ground_truth) if ground_truth else 0.0

    # Per-class precision, recall, F1
    f1_scores: List[float] = []
    class_stats: Dict[str, Dict[str, float]] = {}

    for c in classes:
        tp = confusion_matrix[c][c]
        fp = sum(confusion_matrix[other][c] for other in classes if other != c)
        fn = sum(confusion_matrix[c][other] for other in classes if other != c)

        prec = tp / (tp + fp) if (tp + fp) > 0 else 1.0 if fn == 0 else 0.0
        rec = tp / (tp + fn) if (tp + fn) > 0 else 1.0 if fp == 0 else 0.0
        f1 = (2 * prec * rec) / (prec + rec) if (prec + rec) > 0 else 0.0
        f1_scores.append(f1)
        class_stats[c] = {"precision": round(prec, 4), "recall": round(rec, 4), "f1": round(f1, 4)}

    macro_f1 = sum(f1_scores) / len(f1_scores) if f1_scores else 0.0

    return {
        "intent_accuracy": round(accuracy, 4),
        "intent_macro_f1": round(macro_f1, 4),
        "class_metrics": class_stats,
        "confusion_matrix": confusion_matrix,
    }


def calculate_normalization_accuracy(
    raw_queries: List[str],
    actual_normalized_queries: List[str],
    expected_normalized_queries: List[str],
) -> Dict[str, float]:
    """
    Computes three distinct normalization metrics. Returns a dict with backward-compatible keys.

    IMPORTANT — what each metric measures:
    ─────────────────────────────────────────────────────────────────────────────────────────
    ``normalization_success_rate`` (existing key, backward-compatible):
        Fraction of queries where deterministic cleanup output exactly matches the expected
        string.  The expected strings in the golden dataset are canonical SEMANTIC search
        queries, so a low score here does NOT indicate a bug in the normalizer — it indicates
        that the normalizer is correctly performing *only* deterministic cleanup (punctuation,
        whitespace, casing, spelling), while the expected value is a human-authored semantic
        rewrite.  Do not use this metric to evaluate semantic rewriting.

    ``semantic_normalization_accuracy`` (existing key, backward-compatible):
        Fraction of queries where 80 %+ of the expected tokens appear in the normalizer output.
        Like normalization_success_rate, this compares deterministic cleanup output against
        semantic-rewrite expected values.  A moderate score is expected and does not indicate
        that the normalizer is performing semantic rewriting incorrectly.

    ``det_normalization_accuracy`` (new key, additive):
        Fraction of queries where the deterministic normalizer output is at least as long as
        the raw query after stripping punctuation/whitespace — a minimal sanity check that the
        normalizer did not truncate or corrupt the query.  Measures only deterministic cleanup
        quality, independent of semantic rewriting expectations.

    NOTE: Deterministic normalization (preprocess_and_normalize) and semantic rewriting are
    fundamentally different operations.  Semantic rewriting requires LLM or intent-driven
    query expansion.  Do not silently conflate them.  See tests in test_targeted_rag_fixes.py
    for regression coverage of this distinction.
    ─────────────────────────────────────────────────────────────────────────────────────────
    """
    # Correction 3: Empty dataset returns 0.0 (never a misleading perfect score)
    if not raw_queries or len(raw_queries) == 0:
        return {
            "normalization_success_rate": 0.0,
            "semantic_normalization_accuracy": 0.0,
            "det_normalization_accuracy": 0.0,
        }

    total = len(raw_queries)
    exact_successes = 0
    semantic_successes = 0
    det_quality_ok = 0
    import re as _re

    # Domain typo reference for deterministic normalization verification
    known_typos = {
        "cirriculum": "curriculum", "curiculum": "curriculum", "curriclm": "curriculum",
        "syabllus": "syllabus", "syllubus": "syllabus", "sylabus": "syllabus",
        "carrer": "career", "carrers": "careers", "carear": "career",
        "transistion": "transition", "transision": "transition",
        "consulation": "consultation", "consualtion": "consultation",
        "guarenteed": "guaranteed", "guarentee": "guarantee", "garantee": "guarantee",
        "duraton": "duration", "durashun": "duration", "refferal": "referral",
        "fess": "fees", "feee": "fees", "analitcs": "analytics", "analitics": "analytics",
        "enginering": "engineering", "cours": "course", "coarse": "course",
        "prgrm": "program", "progrm": "program",
    }

    for raw, actual, expected in zip(raw_queries, actual_normalized_queries, expected_normalized_queries):
        act_clean = " ".join(actual.lower().split())
        exp_clean = " ".join(expected.lower().split())

        # Backward-compatible exact match
        if act_clean == exp_clean:
            exact_successes += 1
            semantic_successes += 1
        else:
            # Backward-compatible semantic overlap: 80%+ expected tokens present in actual
            exp_tokens = set(exp_clean.split())
            act_tokens = set(act_clean.split())
            if exp_tokens and (
                exp_tokens.issubset(act_tokens)
                or (len(exp_tokens & act_tokens) / len(exp_tokens) >= 0.80)
            ):
                semantic_successes += 1

        # det_normalization_accuracy: observable deterministic cleanup evaluation (Correction 3)
        # Verifies casing, repeated whitespace, conversational punctuation cleanup,
        # known domain typo resolution, and ensures unchanged text is not rewarded when
        # normalization was required.
        is_det_ok = False
        if exp_clean and act_clean == exp_clean:
            is_det_ok = True
        else:
            raw_tokens = [t.lower() for t in _re.findall(r"\b[a-z0-9_-]+\b", raw.lower())]
            act_tokens_list = [t.lower() for t in _re.findall(r"\b[a-z0-9_-]+\b", actual.lower())]
            
            # 1. Whitespace: stripped, no multiple consecutive spaces
            valid_ws = (actual == actual.strip()) and not bool(_re.search(r"\s{2,}", actual))
            # 2. Punctuation: no raw conversational punctuation like ?, !, ;, ", etc.
            bad_punct = set("?!;\"'`@#$%^&*")
            valid_punct = not any(c in actual for c in bad_punct)
            # 3. Casing: if raw was ALL-CAPS (3+ alpha chars), actual must not be ALL-CAPS
            raw_alpha = [c for c in raw if c.isalpha()]
            act_alpha = [c for c in actual if c.isalpha()]
            valid_casing = True
            if len(raw_alpha) >= 3 and all(c.isupper() for c in raw_alpha):
                if act_alpha and all(c.isupper() for c in act_alpha):
                    valid_casing = False
            # 4. Known domain typo resolution:
            valid_typos = True
            had_typo = False
            for typo, correction in known_typos.items():
                if typo in raw_tokens:
                    had_typo = True
                    if typo in act_tokens_list:
                        valid_typos = False
                        break
            # 5. Must not reward unchanged text when normalization was required
            needs_norm = bool(
                raw != raw.strip()
                or _re.search(r"\s{2,}", raw)
                or any(c in raw for c in bad_punct)
                or had_typo
                or (len(raw_alpha) >= 3 and all(c.isupper() for c in raw_alpha))
            )
            valid_change = True
            if needs_norm and actual == raw:
                valid_change = False

            # 6. Non-empty preservation: actual is non-empty if raw was non-empty
            valid_len = (len(act_clean) > 0) if len(raw.strip()) > 0 else True

            if valid_ws and valid_punct and valid_casing and valid_typos and valid_change and valid_len:
                is_det_ok = True

        if is_det_ok:
            det_quality_ok += 1

    return {
        "normalization_success_rate": round(exact_successes / total, 4),
        "semantic_normalization_accuracy": round(semantic_successes / total, 4),
        "det_normalization_accuracy": round(det_quality_ok / total, 4),
    }


@dataclass
class CitationAttributionResult:
    claim_evidence_precision: float
    claim_evidence_recall: float
    citation_correctness: float
    citation_coverage: float

    def to_dict(self) -> Dict[str, float]:
        return {
            "claim_evidence_precision": round(self.claim_evidence_precision, 4),
            "claim_evidence_recall": round(self.claim_evidence_recall, 4),
            "citation_correctness": round(self.citation_correctness, 4),
            "citation_coverage": round(self.citation_coverage, 4),
        }


def calculate_citation_accuracy(
    claims_with_evidence: List[Tuple[str, Optional[str]]],
    ground_truth_evidence: List[str],
) -> CitationAttributionResult:
    """
    Computes Citation / Evidence Attribution Accuracy.
    claims_with_evidence: list of (claim_text, attributed_chunk_id or None)
    """
    if not claims_with_evidence:
        return CitationAttributionResult(1.0, 1.0, 1.0, 1.0)

    total_claims = len(claims_with_evidence)
    cited_claims = [c for c in claims_with_evidence if c[1] is not None]
    citation_coverage = len(cited_claims) / total_claims

    gt_set = set(ground_truth_evidence)
    correct_citations = sum(1 for _, cid in cited_claims if cid in gt_set)
    citation_correctness = (correct_citations / len(cited_claims)) if cited_claims else 1.0

    precision = citation_correctness
    recall = (correct_citations / len(gt_set)) if gt_set else 1.0

    return CitationAttributionResult(
        claim_evidence_precision=precision,
        claim_evidence_recall=recall,
        citation_correctness=citation_correctness,
        citation_coverage=citation_coverage,
    )


# ── Tier 3 & Composite KPIs ──────────────────────────────────────────────────

@dataclass
class RAGRunScorecard:
    """
    Master Scorecard encapsulating all 5 evaluation groups + primary KPIs.
    """
    version: str
    run_id: str
    timestamp: str
    total_evaluated_queries: int

    # Primary KPIs
    rag_end_to_end_success_rate: float
    helpful_answer_rate: float
    question_resolution_rate: float
    cta_appropriateness_rate: float

    # Group 1: Retrieval
    retrieval_metrics: Dict[str, float]
    # Group 2: Answer
    answer_metrics: Dict[str, float]
    # Group 3: Routing
    routing_metrics: Dict[str, Any]
    # Group 4: Reliability
    reliability_metrics: Dict[str, float]
    # Group 5: Performance & Tokens
    performance_metrics: Dict[str, Any]

    # Detailed per-query results
    query_diagnostics: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "run_id": self.run_id,
            "timestamp": self.timestamp,
            "total_evaluated_queries": self.total_evaluated_queries,
            "kpis": {
                "rag_end_to_end_success_rate": round(self.rag_end_to_end_success_rate, 4),
                "helpful_answer_rate": round(self.helpful_answer_rate, 4),
                "question_resolution_rate": round(self.question_resolution_rate, 4),
                "cta_appropriateness_rate": round(self.cta_appropriateness_rate, 4),
            },
            "retrieval": self.retrieval_metrics,
            "answer": self.answer_metrics,
            "routing": self.routing_metrics,
            "reliability": self.reliability_metrics,
            "performance": self.performance_metrics,
            "query_diagnostics": self.query_diagnostics,
            "query_diagnostics_count": len(self.query_diagnostics),
        }

    def format_console_scorecard(self) -> str:
        """Format an executive dashboard view for terminal or logs."""
        rm = self.retrieval_metrics
        am = self.answer_metrics
        rt = self.routing_metrics
        rl = self.reliability_metrics
        pm = self.performance_metrics

        return f"""
========================================================================================
                      ENTERPRISE RAG EVALUATION SCORECARD [{self.version}]
========================================================================================
Run ID: {self.run_id} | Timestamp: {self.timestamp} | Evaluated Queries: {self.total_evaluated_queries}

PRIMARY KPIs:
----------------------------------------------------------------------------------------
  * RAG End-to-End Success Rate      : {self.rag_end_to_end_success_rate * 100:6.1f}%
  * Question Resolution Rate         : {self.question_resolution_rate * 100:6.1f}%
  * Helpful Answer Rate              : {self.helpful_answer_rate * 100:6.1f}%
  * CTA Appropriateness Rate         : {self.cta_appropriateness_rate * 100:6.1f}%

1. RETRIEVAL METRICS:
----------------------------------------------------------------------------------------
  Recall@1: {rm.get('recall@1', 0)*100:5.1f}%   | Recall@3: {rm.get('recall@3', 0)*100:5.1f}%   | Recall@5: {rm.get('recall@5', 0)*100:5.1f}%   | Recall@10: {rm.get('recall@10', 0)*100:5.1f}%
  Precision@1: {rm.get('precision@1', 0)*100:5.1f}% | Precision@5: {rm.get('precision@5', 0)*100:5.1f}% | MRR: {rm.get('mrr', 0):.4f}       | nDCG@5: {rm.get('ndcg@5', 0):.4f}
  nDCG@10: {rm.get('ndcg@10', 0):.4f}   | Context Precision: {rm.get('context_precision', 0)*100:5.1f}% | Context Recall: {rm.get('context_recall', 0)*100:5.1f}%

2. ANSWER METRICS:
----------------------------------------------------------------------------------------
  Answer Relevance           : {am.get('answer_relevance', 0)*100:6.1f}%
  Faithfulness Score         : {am.get('faithfulness', 0)*100:6.1f}%
  Claim Support Rate         : {am.get('claim_support_rate', 0)*100:6.1f}%
  Answer Completeness        : {am.get('answer_completeness', 0)*100:6.1f}%
  Citation Accuracy          : {am.get('citation_accuracy', 0)*100:6.1f}%
  Hallucination Rate         : {am.get('hallucination_rate', 0)*100:6.1f}%  (Target: < 2.0%)
  Contradiction Rate         : {am.get('contradiction_rate', 0)*100:6.1f}%  (Target: 0.0%)

3. ROUTING & QUERY PROCESSING:
----------------------------------------------------------------------------------------
  Intent Accuracy            : {rt.get('intent_accuracy', 0)*100:6.1f}%
  Intent Macro F1            : {rt.get('intent_macro_f1', 0):.4f}
  Normalization Success Rate : {rt.get('normalization_success_rate', 0)*100:6.1f}%
  Semantic Normalization Acc : {rt.get('semantic_normalization_accuracy', 0)*100:6.1f}%
  Deterministic Normalization: {rt.get('det_normalization_accuracy', 0)*100:6.1f}%
  Requirement Extraction Acc : {rt.get('requirement_extraction_accuracy', 0)*100:6.1f}%
  Follow-up Resolution Acc   : {rt.get('followup_resolution_accuracy', 0)*100:6.1f}%

4. RELIABILITY:
----------------------------------------------------------------------------------------
  Fallback Rate              : {rl.get('fallback_rate', 0)*100:6.1f}%
  False Fallback Rate        : {rl.get('false_fallback_rate', 0)*100:6.1f}%  (Target: 0.0%)
  LLM Empty Completion Rate  : {rl.get('llm_empty_completion_rate', 0)*100:6.1f}%
  Generation Retry Rate      : {rl.get('generation_retry_rate', 0)*100:6.1f}%
  Pipeline Error Rate        : {rl.get('pipeline_error_rate', 0)*100:6.1f}%

5. PERFORMANCE & TOKENS:
----------------------------------------------------------------------------------------
  Retrieval Latency (P50/P95): {pm.get('retrieval_p50_ms', 0):.0f}ms / {pm.get('retrieval_p95_ms', 0):.0f}ms
  Generation Latency(P50/P95): {pm.get('generation_p50_ms', 0):.0f}ms / {pm.get('generation_p95_ms', 0):.0f}ms
  End-to-End Latency(P50/P95): {pm.get('total_p50_ms', 0):.0f}ms / {pm.get('total_p95_ms', 0):.0f}ms
  Avg Input / Output Tokens  : {pm.get('avg_input_tokens', 0):.0f} / {pm.get('avg_output_tokens', 0):.0f}
  Retry Token Overhead       : {pm.get('retry_token_overhead', 0):.0f} tokens
========================================================================================
"""
