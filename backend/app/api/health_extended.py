"""
health_extended.py — Extended Health & Diagnostics API

Endpoints:
  GET /health/extended     — Full system health (circuit breakers, cache, RAG, queue)
  GET /knowledge/diagnostics — RAG knowledge base diagnostics
  GET /admin/trace/{request_id} — Pipeline trace (PIPELINE_TRACE_ENABLED only)
  GET /admin/ab/summary    — A/B prompt variant summary
  GET /admin/retrieval-metrics — Retrieval quality metrics (Recall@5, MRR, etc.)
"""

from __future__ import annotations

import os
import time
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Header
from fastapi.responses import JSONResponse

from app.config import settings
from app.services.circuit_breaker import get_circuit_breakers
from app.services.metrics import get_metrics_registry
from app.services.pipeline_trace import get_trace_store
from app.services.ab_prompt import get_ab_tracker
from app.knowledge.retrieval_metrics import get_retrieval_metrics

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health", "diagnostics"])

# Admin secret (set in .env)
_ADMIN_SECRET = os.getenv("ADMIN_SECRET", "change-me-admin-secret")


def _require_admin(x_admin_secret: Optional[str] = Header(None, alias="X-Admin-Secret")) -> None:
    if x_admin_secret != _ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Admin access required.")


# ── Extended Health ──────────────────────────────────────────────────────────────

@router.get("/health/extended")
async def health_extended() -> JSONResponse:
    """
    Extended health check endpoint.
    Returns circuit breaker states, cache metrics, RAG status, queue depth.
    """
    try:
        breakers = get_circuit_breakers()
        metrics = get_metrics_registry()
        m = metrics.get_summary()

        # Circuit breaker states
        cb_status = breakers.get_all_status()

        # Knowledge service availability
        kms_available = False
        kms_collection_count = 0
        try:
            from app.services.knowledge_base import get_knowledge_provider
            kp = get_knowledge_provider()
            if hasattr(kp, "kms") and kp.kms is not None:
                kms_available = True
                if hasattr(kp.kms, "retrievers"):
                    kms_collection_count = len(kp.kms.retrievers)
        except Exception:
            pass

        # Semantic cache stats
        cache_entries = 0
        try:
            from app.services.semantic_cache import get_semantic_cache
            sc = get_semantic_cache()
            cache_entries = len(sc._entries)
        except Exception:
            pass

        # Outbound queue depth
        queue_depth = 0
        try:
            from app.services.outbound_queue import get_outbound_queue
            oq = get_outbound_queue()
            queue_depth = len(oq._priority_queue) if hasattr(oq, "_priority_queue") else 0
        except Exception:
            pass

        # Memory usage
        rss_mb = 0
        try:
            import psutil
            import os as _os
            proc = psutil.Process(_os.getpid())
            rss_mb = round(proc.memory_info().rss / 1024 / 1024, 1)
        except Exception:
            pass

        # Bridge readiness check
        bridge_ready = False
        bridge_status = {}
        try:
            from app.services.bridge_readiness import get_bridge_readiness_watcher
            watcher = get_bridge_readiness_watcher()
            bridge_ready = watcher.is_ready()
            bridge_status = watcher.get_status()
        except Exception:
            pass

        return JSONResponse({
            "status": "ok",
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "whatsapp_bridge": {
                "ready": bridge_ready,
                "status": bridge_status,
            },
            "circuit_breakers": cb_status,
            "knowledge_service": {
                "available": kms_available,
                "collection_count": kms_collection_count,
            },
            "semantic_cache": {
                "entries": cache_entries,
            },
            "outbound_queue": {
                "depth": queue_depth,
            },
            "metrics": m,
            "system": {
                "memory_mb": rss_mb,
            },
        })
    except Exception as e:
        logger.error(f"HEALTH_EXTENDED_ERROR | error={e}")
        return JSONResponse({"status": "error", "detail": str(e)}, status_code=500)


# ── Knowledge Diagnostics ────────────────────────────────────────────────────────

@router.get("/knowledge/diagnostics")
async def knowledge_diagnostics() -> JSONResponse:
    """
    RAG knowledge base diagnostics.
    Shows loaded collections, chunk counts, FAISS status, embedding model, etc.
    """
    try:
        from app.services.knowledge_base import get_knowledge_provider
        kp = get_knowledge_provider()

        collections = []
        if hasattr(kp, "kms") and kp.kms is not None:
            kms = kp.kms
            if hasattr(kms, "vector_stores"):
                for name, vs in kms.vector_stores.items():
                    chunk_count = vs.get_document_count() if hasattr(vs, "get_document_count") else 0
                    collections.append({
                        "name": name,
                        "chunk_count": chunk_count,
                        "faiss_loaded": chunk_count > 0,
                    })
            elif hasattr(kms, "retrievers"):
                for name, retriever in kms.retrievers.items():
                    chunk_count = 0
                    if hasattr(retriever, "vector_store"):
                        chunk_count = retriever.vector_store.get_document_count()
                    collections.append({
                        "name": name,
                        "chunk_count": chunk_count,
                        "faiss_loaded": chunk_count > 0,
                    })

        # Embedding model info
        embedding_model = "BAAI/bge-m3"
        try:
            if hasattr(kp, "embed_service"):
                embedding_model = getattr(kp.embed_service, "model_name", embedding_model)
        except Exception:
            pass

        # Retrieval quality metrics
        rm = get_retrieval_metrics()
        rm_summary = rm.get_summary()

        # Semantic cache
        cache_info = {}
        try:
            from app.services.semantic_cache import get_semantic_cache
            sc = get_semantic_cache()
            cache_info = {
                "entries": len(sc._entries),
                "threshold": getattr(sc, "threshold", 0.95),
            }
        except Exception:
            pass

        return JSONResponse({
            "status": "ok",
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "knowledge_version": settings.KNOWLEDGE_VERSION,
            "embedding_model": embedding_model,
            "collections": collections,
            "total_chunks": sum(c["chunk_count"] for c in collections),
            "retrieval_metrics": rm_summary,
            "semantic_cache": cache_info,
        })
    except Exception as e:
        logger.error(f"KNOWLEDGE_DIAGNOSTICS_ERROR | error={e}")
        return JSONResponse({"status": "error", "detail": str(e)}, status_code=500)


# ── Admin: Pipeline Trace ────────────────────────────────────────────────────────

@router.get("/admin/trace/{request_id}")
async def get_pipeline_trace(
    request_id: str,
    _admin: None = Depends(_require_admin),
) -> JSONResponse:
    """
    Retrieve the pipeline trace for a specific request (admin only).
    Only works when PIPELINE_TRACE_ENABLED=true.
    """
    if not settings.PIPELINE_TRACE_ENABLED:
        raise HTTPException(
            status_code=404,
            detail="Pipeline tracing is disabled. Set PIPELINE_TRACE_ENABLED=true."
        )

    store = get_trace_store()
    trace = store.get(request_id)
    if trace is None:
        raise HTTPException(status_code=404, detail=f"No trace found for request_id={request_id!r}")

    return JSONResponse(trace.to_dict())


@router.get("/admin/trace")
async def list_pipeline_traces(
    n: int = 20,
    _admin: None = Depends(_require_admin),
) -> JSONResponse:
    """List the N most recent pipeline traces (admin only)."""
    if not settings.PIPELINE_TRACE_ENABLED:
        raise HTTPException(
            status_code=404,
            detail="Pipeline tracing is disabled."
        )
    store = get_trace_store()
    return JSONResponse({"traces": store.list_recent(n)})


# ── Admin: A/B Prompt Summary ────────────────────────────────────────────────────

@router.get("/admin/ab/summary")
async def ab_prompt_summary(
    _admin: None = Depends(_require_admin),
) -> JSONResponse:
    """A/B prompt variant experiment summary (admin only)."""
    tracker = get_ab_tracker()
    return JSONResponse({
        "ab_enabled": settings.AB_PROMPT_ENABLED,
        "distribution": settings.AB_PROMPT_DISTRIBUTION,
        "summary": tracker.get_summary(),
    })


@router.get("/admin/ab/recent")
async def ab_prompt_recent(
    n: int = 50,
    _admin: None = Depends(_require_admin),
) -> JSONResponse:
    """Recent A/B prompt experiment records (admin only)."""
    tracker = get_ab_tracker()
    return JSONResponse({"records": tracker.get_recent(n)})


# ── Admin: Retrieval Metrics ──────────────────────────────────────────────────────

@router.get("/admin/retrieval-metrics")
async def retrieval_quality_metrics(
    _admin: None = Depends(_require_admin),
) -> JSONResponse:
    """Retrieval quality metrics: Recall@5, MRR, NDCG, latencies (admin only)."""
    rm = get_retrieval_metrics()
    return JSONResponse({
        "summary": rm.get_summary(),
        "recent": rm.get_recent(20),
    })
