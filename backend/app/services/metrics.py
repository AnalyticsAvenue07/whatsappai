"""
metrics.py — System Metrics Registry

Extended with all production observability fields.
All metrics are in-memory; the registry is a singleton.
"""

import time
from pydantic import BaseModel
from typing import Optional


class SystemMetrics(BaseModel):
    # ── Inbound / Outbound ─────────────────────────────────────────────────────
    inbound_whatsapp_count: int = 0
    outbound_whatsapp_count: int = 0

    # ── Deduplication ──────────────────────────────────────────────────────────
    duplicates_ignored_count: int = 0
    duplicates_emails_prevented: int = 0

    # ── Pipeline Routes ────────────────────────────────────────────────────────
    faq_hits_count: int = 0
    llm_hits_count: int = 0
    cache_hits_count: int = 0
    rag_llm_hits_count: int = 0
    direct_rag_hits_count: int = 0     # RAG score > 0.90, no LLM needed
    clarification_hits_count: int = 0  # RAG score < 0.75, asked for clarification
    handoff_triggered_count: int = 0

    # ── LLM ───────────────────────────────────────────────────────────────────
    llm_failures_count: int = 0
    llm_empty_completion_count: int = 0
    total_llm_response_time_ms: int = 0
    total_llm_tokens_used: int = 0
    llm_total_prompt_tokens: int = 0
    llm_total_completion_tokens: int = 0

    # ── Quality & Validation ──────────────────────────────────────────────────
    quality_score_failures: int = 0
    validation_failures: int = 0
    grounding_failures: int = 0

    # ── Safety ────────────────────────────────────────────────────────────────
    rate_limit_exceeded_count: int = 0
    prompt_injection_detected_count: int = 0
    low_confidence_suppression_count: int = 0

    # ── RAG ───────────────────────────────────────────────────────────────────
    total_rag_requests: int = 0
    total_rag_latency_ms: int = 0

    # ── Delivery ──────────────────────────────────────────────────────────────
    email_failures_count: int = 0
    whatsapp_failures_count: int = 0

    # ── Conversation Policy ───────────────────────────────────────────────────
    conversation_stage_discovery: int = 0
    conversation_stage_learning: int = 0
    conversation_stage_interest: int = 0
    conversation_stage_comparison: int = 0
    conversation_stage_decision: int = 0
    conversation_stage_consultation: int = 0
    conversation_stage_enrollment: int = 0

    # ── A/B Prompt Versioning & Quality Canary ───────────────────────────────
    ab_variant_a_count: int = 0
    ab_variant_b_count: int = 0
    ab_variant_c_count: int = 0
    placeholder_leak_detected_and_stripped: int = 0


class MetricsRegistry:
    def __init__(self):
        self.metrics = SystemMetrics()
        self._start_time = time.time()

    def increment(self, metric_name: str, count: int = 1):
        if hasattr(self.metrics, metric_name):
            val = getattr(self.metrics, metric_name)
            setattr(self.metrics, metric_name, val + count)

    def add_llm_time(self, ms: int):
        self.metrics.total_llm_response_time_ms += ms

    def add_rag_time(self, ms: int):
        self.metrics.total_rag_latency_ms += ms
        self.metrics.total_rag_requests += 1

    def get_metrics(self) -> SystemMetrics:
        return self.metrics

    def get_summary(self) -> dict:
        m = self.metrics
        uptime = int(time.time() - self._start_time)
        total_requests = (
            m.faq_hits_count + m.llm_hits_count + m.cache_hits_count +
            m.direct_rag_hits_count + m.clarification_hits_count +
            m.handoff_triggered_count
        )
        return {
            "uptime_seconds": uptime,
            "total_requests": total_requests,
            "faq_hits": m.faq_hits_count,
            "cache_hits": m.cache_hits_count,
            "llm_hits": m.llm_hits_count,
            "direct_rag_hits": m.direct_rag_hits_count,
            "handoffs": m.handoff_triggered_count,
            "quality_failures": m.quality_score_failures,
            "grounding_failures": m.grounding_failures,
            "injection_detected": m.prompt_injection_detected_count,
            "total_tokens": m.total_llm_tokens_used,
            "avg_rag_latency_ms": (
                round(m.total_rag_latency_ms / m.total_rag_requests, 1)
                if m.total_rag_requests > 0 else 0
            ),
            "avg_llm_latency_ms": (
                round(m.total_llm_response_time_ms / m.llm_hits_count, 1)
                if m.llm_hits_count > 0 else 0
            ),
        }


_registry = MetricsRegistry()
metrics = _registry


def get_metrics_registry() -> MetricsRegistry:
    return _registry
