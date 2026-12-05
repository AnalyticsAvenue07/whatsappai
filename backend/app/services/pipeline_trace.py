"""
pipeline_trace.py — Per-Request Pipeline Trace Accumulator (Admin-Only)

Stores step-by-step latencies and intermediate values for every request.
Accessible only in debug mode (PIPELINE_TRACE_ENABLED=true).

Never exposed as a public endpoint. Admin access only.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
import logging
import os

logger = logging.getLogger(__name__)

_TRACE_ENABLED = os.getenv("PIPELINE_TRACE_ENABLED", "false").lower() == "true"
_MAX_TRACES = 200  # LRU cap — keep last N traces in memory


@dataclass
class StepTrace:
    step: str
    started_at: float
    latency_ms: float = 0.0
    result: Optional[str] = None
    data: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PipelineTrace:
    request_id: str
    phone: str
    lead_id: int
    started_at: float = field(default_factory=time.time)
    steps: List[StepTrace] = field(default_factory=list)
    final_route: str = ""
    total_latency_ms: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def step(self, name: str) -> "_StepContext":
        """Context manager for timing a step."""
        return _StepContext(self, name)

    def add_step(
        self,
        name: str,
        latency_ms: float,
        result: Optional[str] = None,
        **data: Any,
    ) -> None:
        self.steps.append(StepTrace(
            step=name,
            started_at=time.time(),
            latency_ms=round(latency_ms, 2),
            result=result,
            data=data,
        ))

    def finalize(self, route: str, **meta: Any) -> None:
        self.final_route = route
        self.total_latency_ms = round((time.time() - self.started_at) * 1000, 2)
        self.metadata.update(meta)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "phone": self.phone[-4:] + "****" if len(self.phone) > 4 else "****",
            "lead_id": self.lead_id,
            "final_route": self.final_route,
            "total_latency_ms": self.total_latency_ms,
            "steps": [
                {
                    "step": s.step,
                    "latency_ms": s.latency_ms,
                    "result": s.result,
                    **s.data,
                }
                for s in self.steps
            ],
            "metadata": self.metadata,
        }


class _StepContext:
    """Context manager: `with trace.step("STEP_NAME") as s: s.result = "ok"`"""

    def __init__(self, trace: PipelineTrace, name: str) -> None:
        self._trace = trace
        self._name = name
        self._start = 0.0
        self._result: Optional[str] = None
        self._data: Dict[str, Any] = {}

    def __enter__(self) -> "_StepContext":
        self._start = time.time()
        return self

    def __exit__(self, *args: Any) -> None:
        latency = (time.time() - self._start) * 1000
        self._trace.add_step(self._name, latency, self._result, **self._data)

    @property
    def result(self) -> Optional[str]:
        return self._result

    @result.setter
    def result(self, v: str) -> None:
        self._result = v

    def set(self, **kwargs: Any) -> None:
        self._data.update(kwargs)


# ── In-memory trace store (LRU) ────────────────────────────────────────────────

class _TraceStore:
    def __init__(self, maxsize: int = _MAX_TRACES) -> None:
        self._store: OrderedDict[str, PipelineTrace] = OrderedDict()
        self._maxsize = maxsize

    def put(self, trace: PipelineTrace) -> None:
        if not _TRACE_ENABLED:
            return
        self._store[trace.request_id] = trace
        if len(self._store) > self._maxsize:
            self._store.popitem(last=False)  # evict oldest

    def get(self, request_id: str) -> Optional[PipelineTrace]:
        return self._store.get(request_id)

    def list_recent(self, n: int = 20) -> List[Dict[str, Any]]:
        items = list(self._store.values())[-n:]
        return [t.to_dict() for t in reversed(items)]

    def clear(self) -> None:
        self._store.clear()


_store = _TraceStore()


def get_trace_store() -> _TraceStore:
    return _store


def new_trace(request_id: str, phone: str, lead_id: int) -> PipelineTrace:
    """Create a new PipelineTrace (always safe to call even if tracing is disabled)."""
    t = PipelineTrace(request_id=request_id, phone=phone, lead_id=lead_id)
    return t


def mask_phone(phone: Optional[str]) -> str:
    """Masks phone number for safe logging: e.g. +91 9876543210 -> +91 98****3210."""
    if not phone:
        return "UNKNOWN_PHONE"
    digits = [c for c in phone if c.isdigit()]
    if len(digits) < 6:
        return "****"
    cleaned = "".join(digits)
    return f"+{cleaned[:4]}****{cleaned[-4:]}"


def mask_email(email: Optional[str]) -> str:
    """Masks email for safe logging: e.g. deepak@example.com -> d***@example.com."""
    if not email or "@" not in email:
        return "UNKNOWN_EMAIL"
    parts = email.split("@")
    user, domain = parts[0], parts[1]
    if len(user) <= 1:
        masked_user = "*"
    else:
        masked_user = f"{user[0]}***"
    return f"{masked_user}@{domain}"


def mask_secret(secret: Optional[str], keep_prefix: int = 4, keep_suffix: int = 2) -> str:
    """Masks secret tokens and keys: e.g. gsk_1234567890abcdef -> gsk_****ef."""
    if not secret:
        return "[NOT_SET]"
    if len(secret) <= (keep_prefix + keep_suffix):
        return "****"
    return f"{secret[:keep_prefix]}****{secret[-keep_suffix:]}"



@dataclass
class CanonicalTelemetryRecord:
    """
    Canonical per-request RAG telemetry record with complete versioning and audit traceability.
    """
    request_id: str
    inbound_wamid: Optional[str]
    correlation_id: str
    lead_id: Optional[int]
    query_type: str
    primary_intent: str
    secondary_intents: List[str] = field(default_factory=list)
    atomic_query_count: int = 1
    evidence_ids_cited: List[str] = field(default_factory=list)
    grounding_ratio: float = 1.0
    slot_coverage_score: float = 1.0
    provenance_passed: bool = True
    critical_facts_grounded: bool = True
    qa_decision: str = "PASS"
    total_latency_ms: float = 0.0
    
    # RAG Component Versions
    knowledge_version: str = "2026.1"
    embedding_version: str = "bge-m3-v1"
    reranker_version: str = "bge-reranker-base-v1"
    prompt_version: str = "production-prompt-v7"
    schema_version: str = "2026.1"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "inbound_wamid": self.inbound_wamid,
            "correlation_id": self.correlation_id,
            "lead_id": self.lead_id,
            "query_type": self.query_type,
            "primary_intent": self.primary_intent,
            "secondary_intents": self.secondary_intents,
            "atomic_query_count": self.atomic_query_count,
            "evidence_ids_cited": self.evidence_ids_cited,
            "grounding_ratio": self.grounding_ratio,
            "slot_coverage_score": self.slot_coverage_score,
            "provenance_passed": self.provenance_passed,
            "critical_facts_grounded": self.critical_facts_grounded,
            "qa_decision": self.qa_decision,
            "total_latency_ms": self.total_latency_ms,
            "versions": {
                "knowledge_version": self.knowledge_version,
                "embedding_version": self.embedding_version,
                "reranker_version": self.reranker_version,
                "prompt_version": self.prompt_version,
                "schema_version": self.schema_version,
            }
        }


def save_trace(trace: PipelineTrace) -> None:
    """Persist a completed trace to the in-memory store."""
    _store.put(trace)
