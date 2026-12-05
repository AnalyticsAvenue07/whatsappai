"""
retrieval_metrics.py — Retrieval Quality & RAG Telemetry Engine

Production observability and telemetry for the RAG pipeline.

Metrics computed:
  - Recall@1, Recall@3, Recall@5, Recall@10
  - Precision@1, Precision@5
  - MRR (Mean Reciprocal Rank)
  - nDCG@5, nDCG@10
  - Context Precision & Context Recall
  - Claim-Level Faithfulness (claims_total, claims_supported, claims_unsupported)
  - Requirement-Level Completeness (requirements_total, requirements_fulfilled, requirements_missing)
  - Answer Relevance
  - Fallback Rate & False Fallback Rate
  - Hallucination Rate & Unsupported Claim Rate
  - Latency Percentiles (P50, P75, P90, P95, P99)
  - Token Efficiency & Cost (input_tokens, output_tokens, total_tokens, retry_tokens)
  - End-to-End RAG Success Rate
"""

from __future__ import annotations

import logging
import math
import numpy as np
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_HIGH_QUALITY_THRESHOLD = 0.75
_ACCEPTABLE_THRESHOLD = 0.50


@dataclass
class RetrievalSnapshot:
    """One end-to-end RAG event."""
    request_id: str
    query: str
    collection: str = "default"
    scores: List[float] = field(default_factory=list)          # scores for all returned chunks
    top_n: int = 5
    
    # Latencies
    latency_ms: float = 0.0
    embed_ms: float = 0.0
    faiss_ms: float = 0.0
    bm25_ms: float = 0.0
    rerank_ms: float = 0.0
    llm_latency_ms: float = 0.0
    total_latency_ms: float = 0.0
    
    cache_hit: bool = False
    grounding_ratio: float = 1.0
    hallucination_flagged: bool = False

    # Tokens
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    retry_tokens: int = 0
    prompt_tokens: int = 0
    generation_retried: bool = False

    # Retrieved & Context Chunk IDs
    candidate_chunk_ids: List[str] = field(default_factory=list)
    selected_chunk_ids: List[str] = field(default_factory=list)
    expected_chunk_ids: List[str] = field(default_factory=list)

    # Claim-Level Faithfulness
    claims_total: int = 0
    claims_supported: int = 0
    claims_unsupported: int = 0
    faithfulness: float = 1.0

    # Requirement-Level Completeness
    requirements_total: int = 0
    requirements_fulfilled: int = 0
    requirements_missing: int = 0
    answer_completeness: float = 1.0
    answer_relevance: float = 1.0

    # Fallback & Errors
    is_fallback: bool = False
    is_false_fallback: bool = False
    is_error: bool = False

    # Calculated metrics
    recall_at_1: float = 0.0
    recall_at_3: float = 0.0
    recall_at_5: float = 0.0
    recall_at_10: float = 0.0
    precision_at_1: float = 0.0
    precision_at_5: float = 0.0
    mrr: float = 0.0
    ndcg: float = 0.0
    ndcg_at_5: float = 0.0
    ndcg_at_10: float = 0.0
    context_precision: float = 1.0
    context_recall: float = 1.0
    rag_success: bool = True

    def __post_init__(self) -> None:
        if self.total_latency_ms == 0.0 and self.latency_ms > 0:
            self.total_latency_ms = self.latency_ms + self.llm_latency_ms

        if self.prompt_tokens > 0 and self.input_tokens == 0:
            self.input_tokens = self.prompt_tokens
        if self.total_tokens == 0:
            self.total_tokens = self.input_tokens + self.output_tokens

        # Check against expected chunk IDs if ground truth is available
        if self.expected_chunk_ids and self.candidate_chunk_ids:
            exp_set = set(self.expected_chunk_ids)
            cands = self.candidate_chunk_ids
            self.recall_at_1 = 1.0 if cands[:1] and cands[0] in exp_set else 0.0
            self.recall_at_3 = 1.0 if any(c in exp_set for c in cands[:3]) else 0.0
            self.recall_at_5 = 1.0 if any(c in exp_set for c in cands[:5]) else 0.0
            self.recall_at_10 = 1.0 if any(c in exp_set for c in cands[:10]) else 0.0
            self.precision_at_1 = self.recall_at_1
            self.precision_at_5 = sum(1 for c in cands[:5] if c in exp_set) / 5.0

            # MRR
            self.mrr = 0.0
            for rank, cid in enumerate(cands, start=1):
                if cid in exp_set:
                    self.mrr = 1.0 / rank
                    break

            # nDCG
            self.ndcg_at_5 = self._compute_ndcg(cands, exp_set, k=5)
            self.ndcg_at_10 = self._compute_ndcg(cands, exp_set, k=10)
            self.ndcg = self.ndcg_at_5

            # Context Precision & Recall
            if self.selected_chunk_ids:
                sc_set = set(self.selected_chunk_ids)
                rel_sc = sum(1 for s in self.selected_chunk_ids if s in exp_set)
                self.context_precision = rel_sc / len(self.selected_chunk_ids)
                self.context_recall = 1.0 if any(s in exp_set for s in sc_set) else 0.0
        else:
            # Fallback to threshold proxy if no ground-truth chunk IDs supplied
            top = self.scores[:self.top_n]
            self.recall_at_5 = self._recall_proxy(top)
            self.recall_at_1 = 1.0 if top and top[0] >= _HIGH_QUALITY_THRESHOLD else 0.0
            self.recall_at_3 = 1.0 if any(s >= _HIGH_QUALITY_THRESHOLD for s in top[:3]) else 0.0
            self.recall_at_10 = self._recall_proxy(self.scores[:10])
            self.precision_at_1 = self.recall_at_1
            self.precision_at_5 = self._precision_proxy(top)
            self.mrr = self._mrr_proxy(top)
            self.ndcg_at_5 = self._ndcg_proxy(top)
            self.ndcg = self.ndcg_at_5
            self.ndcg_at_10 = self._ndcg_proxy(self.scores[:10])

        # Calculate faithfulness
        if self.claims_total > 0:
            self.faithfulness = self.claims_supported / self.claims_total
        elif self.grounding_ratio > 0:
            self.faithfulness = min(1.0, self.grounding_ratio)

        # Calculate completeness
        if self.requirements_total > 0:
            self.answer_completeness = self.requirements_fulfilled / self.requirements_total

        # Composite RAG Success
        self.rag_success = (
            not self.is_fallback
            and not self.is_error
            and not self.hallucination_flagged
            and self.faithfulness >= 0.80
            and self.answer_completeness >= 0.70
            and (self.recall_at_5 >= 0.50 or self.mrr >= 0.20 or self.grounding_ratio >= 0.70)
        )

    def _compute_ndcg(self, candidates: List[str], expected: Set[str], k: int) -> float:
        dcg = sum((1.0 / math.log2(rank + 1)) for rank, cid in enumerate(candidates[:k], start=1) if cid in expected)
        idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, min(len(expected), k) + 1))
        return (dcg / idcg) if idcg > 0 else 0.0

    def _recall_proxy(self, scores: List[float]) -> float:
        if not scores:
            return 0.0
        return sum(1 for s in scores if s >= _HIGH_QUALITY_THRESHOLD) / len(scores)

    def _precision_proxy(self, scores: List[float]) -> float:
        if not scores:
            return 0.0
        return sum(1 for s in scores if s >= _ACCEPTABLE_THRESHOLD) / len(scores)

    def _mrr_proxy(self, scores: List[float]) -> float:
        for rank, s in enumerate(scores, start=1):
            if s >= _HIGH_QUALITY_THRESHOLD:
                return 1.0 / rank
        return 0.0

    def _ndcg_proxy(self, scores: List[float]) -> float:
        if not scores:
            return 0.0
        dcg = sum((1 if s >= _HIGH_QUALITY_THRESHOLD else 0) / math.log2(rank + 1) for rank, s in enumerate(scores, start=1))
        n_rel = sum(1 for s in scores if s >= _HIGH_QUALITY_THRESHOLD)
        idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, n_rel + 1))
        return dcg / idcg if idcg > 0 else 0.0


class RetrievalMetricsRegistry:
    """
    Accumulates retrieval quality and end-to-end RAG metrics across all requests.
    Thread-safe. Exposed via get_retrieval_metrics().
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._snapshots: List[RetrievalSnapshot] = []
        self._max_snapshots = 1000

    def record(self, snapshot: RetrievalSnapshot) -> None:
        """Record a retrieval event."""
        with self._lock:
            self._snapshots.append(snapshot)
            if len(self._snapshots) > self._max_snapshots:
                self._snapshots.pop(0)

    def _compute_percentiles(self, values: List[float]) -> Dict[str, float]:
        if not values:
            return {"P50": 0.0, "P75": 0.0, "P90": 0.0, "P95": 0.0, "P99": 0.0}
        arr = np.array(values, dtype=float)
        return {
            "P50": round(float(np.percentile(arr, 50)), 2),
            "P75": round(float(np.percentile(arr, 75)), 2),
            "P90": round(float(np.percentile(arr, 90)), 2),
            "P95": round(float(np.percentile(arr, 95)), 2),
            "P99": round(float(np.percentile(arr, 99)), 2),
        }

    def get_summary(self) -> Dict[str, Any]:
        """Return aggregate retrieval quality metrics across all recorded requests."""
        return self.get_rolling_summary(n=len(self._snapshots))

    def get_rolling_summary(self, n: int = 100) -> Dict[str, Any]:
        """Return aggregate metrics for the last N retrievals."""
        with self._lock:
            recent = list(reversed(self._snapshots))[:n]
            count = len(recent)
            if count == 0:
                return {"message": "No retrieval events recorded yet.", "window": n}

            def _avg(attr: str) -> float:
                return round(sum(getattr(s, attr) for s in recent) / count, 4)

            retrieval_latencies = [s.latency_ms for s in recent if s.latency_ms > 0]
            gen_latencies = [s.llm_latency_ms for s in recent if s.llm_latency_ms > 0]
            total_latencies = [s.total_latency_ms for s in recent if s.total_latency_ms > 0]

            ret_p = self._compute_percentiles(retrieval_latencies)
            gen_p = self._compute_percentiles(gen_latencies)
            tot_p = self._compute_percentiles(total_latencies)

            cache_hits = sum(1 for s in recent if s.cache_hit)
            hallucinations = sum(1 for s in recent if s.hallucination_flagged or s.claims_unsupported > 0)
            fallbacks = sum(1 for s in recent if s.is_fallback)
            false_fallbacks = sum(1 for s in recent if s.is_false_fallback)
            retries = sum(1 for s in recent if s.generation_retried)
            rag_successes = sum(1 for s in recent if s.rag_success)

            total_claims = sum(s.claims_total for s in recent)
            unsupported_claims = sum(s.claims_unsupported for s in recent)

            return {
                "window_size": n,
                "actual_count": count,
                
                # Primary KPIs
                "rag_end_to_end_success_rate": round(rag_successes / count, 4),

                # 1. Retrieval
                "recall_at_1": _avg("recall_at_1"),
                "recall_at_3": _avg("recall_at_3"),
                "recall_at_5": _avg("recall_at_5"),
                "recall_at_10": _avg("recall_at_10"),
                "precision_at_1": _avg("precision_at_1"),
                "precision_at_5": _avg("precision_at_5"),
                "mrr": _avg("mrr"),
                "ndcg_at_5": _avg("ndcg_at_5"),
                "ndcg_at_10": _avg("ndcg_at_10"),
                "context_precision": _avg("context_precision"),
                "context_recall": _avg("context_recall"),
                "cache_hit_rate": round(cache_hits / count, 4),

                # 2. Answer
                "faithfulness": _avg("faithfulness"),
                "answer_completeness": _avg("answer_completeness"),
                "answer_relevance": _avg("answer_relevance"),
                "hallucination_rate": round(hallucinations / count, 4),
                "unsupported_claim_rate": round(unsupported_claims / total_claims, 4) if total_claims > 0 else 0.0,
                "avg_grounding_ratio": _avg("grounding_ratio"),

                # 3. Reliability
                "fallback_rate": round(fallbacks / count, 4),
                "false_fallback_rate": round(false_fallbacks / fallbacks, 4) if fallbacks > 0 else 0.0,
                "generation_retry_rate": round(retries / count, 4),

                # 4. Latency Percentiles
                "retrieval_latency_p50": ret_p["P50"],
                "retrieval_latency_p95": ret_p["P95"],
                "retrieval_latency_p99": ret_p["P99"],
                "generation_latency_p50": gen_p["P50"],
                "generation_latency_p95": gen_p["P95"],
                "generation_latency_p99": gen_p["P99"],
                "total_latency_p50": tot_p["P50"],
                "total_latency_p95": tot_p["P95"],
                "total_latency_p99": tot_p["P99"],

                # 5. Token Efficiency
                "avg_input_tokens": round(_avg("input_tokens"), 1),
                "avg_output_tokens": round(_avg("output_tokens"), 1),
                "avg_total_tokens": round(_avg("total_tokens"), 1),
                "avg_retry_tokens": round(_avg("retry_tokens"), 1),
            }

    def get_recent(self, n: int = 20) -> List[Dict[str, Any]]:
        """Return the N most recent retrieval snapshots."""
        with self._lock:
            return [
                {
                    "request_id": s.request_id,
                    "query": s.query,
                    "collection": s.collection,
                    "recall_at_5": s.recall_at_5,
                    "precision_at_5": s.precision_at_5,
                    "mrr": s.mrr,
                    "ndcg": s.ndcg,
                    "faithfulness": s.faithfulness,
                    "answer_completeness": s.answer_completeness,
                    "answer_relevance": s.answer_relevance,
                    "latency_ms": s.latency_ms,
                    "llm_latency_ms": s.llm_latency_ms,
                    "total_latency_ms": s.total_latency_ms,
                    "cache_hit": s.cache_hit,
                    "is_fallback": s.is_fallback,
                    "rag_success": s.rag_success,
                }
                for s in list(reversed(self._snapshots))[:n]
            ]


_metrics_registry = RetrievalMetricsRegistry()


def get_retrieval_metrics() -> RetrievalMetricsRegistry:
    return _metrics_registry
