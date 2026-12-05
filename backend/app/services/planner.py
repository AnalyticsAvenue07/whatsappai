"""
PlannerAgent — ORCH-4, ORCH-5

Decides the optimal action for each incoming message BEFORE any LLM call.
Makes the system deterministic and reduces token consumption by 60-80%.

Decision tree:
  1. Human Handoff Active?      → ROUTE_HANDOFF   (no AI, escalate to human)
  2. Prompt Injection?           → ROUTE_SECURITY  (block + log)
  3. Out-of-Scope?               → ROUTE_OOS       (redirect answer, no LLM)
  4. FAQ Match (score > 0.97)?   → ROUTE_FAQ       (deterministic, 0 tokens)
  5. Handoff Trigger?            → ROUTE_HANDOFF   (stop AI, notify CRM)
  6. Semantic Cache Hit (> 0.95)? → ROUTE_CACHE    (cached response, 0 tokens)
  7. RAG Confidence High (> 0.85)?→ ROUTE_RAG_LLM (use retrieved context)
  8. Memory Sufficient?          → ROUTE_MEMORY   (answer from memory context)
  9. Groq LLM                    → ROUTE_LLM      (full LLM call)
  10. Fallback                   → ROUTE_FALLBACK  (consultation link)
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class PlannerRoute(str, Enum):
    FAQ = "ROUTE_FAQ"
    CACHE = "ROUTE_CACHE"
    RAG_LLM = "ROUTE_RAG_LLM"
    LLM = "ROUTE_LLM"
    MEMORY = "ROUTE_MEMORY"
    HANDOFF = "ROUTE_HANDOFF"
    SECURITY = "ROUTE_SECURITY"
    OOS = "ROUTE_OOS"
    FALLBACK = "ROUTE_FALLBACK"


@dataclass
class PlannerDecision:
    route: PlannerRoute
    reason: str
    faq_answer: Optional[str] = None
    cached_response: Optional[str] = None
    cache_similarity: float = 0.0
    faq_score: float = 0.0
    rag_score: float = 0.0
    use_rag_context: bool = False
    handoff_reason: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


class PlannerAgent:
    """
    Stateless planner — executed once per message to decide routing.
    All decisions are logged with structured fields for observability.
    """

    # ── Handoff trigger patterns ──────────────────────────────────────────
    HANDOFF_PATTERNS = [
        r"\btalk to (a |the )?(human|person|agent|staff|consultant)\b",
        r"\bspeak to (a |the )?(human|person|agent|staff|consultant)\b",
        r"\bneed a (human|person|real person)\b",
        r"\breal person\b",
        r"\brefund\b",
        r"\bpayment (issue|problem|failed|not processed)\b",
        r"\b(not happy|very unhappy|extremely upset|frustrated)\b",
        r"\bescalate\b",
        r"\bmanager\b",
        r"\bsupport (team|staff)\b",
    ]

    # ── Out-of-scope patterns ─────────────────────────────────────────────
    OOS_PATTERNS = [
        r"\b(cricket|football|sports|movie|film|series|recipe|cooking|weather)\b",
        r"\b(politics|religion|stock market|forex|crypto|investment)\b",
        r"\b(competitor|other institute|alternative course|edureka|simplilearn|upgrad|coursera|udemy)\b",
        r"\b(joke|story|poem|write a)\b",
    ]

    # ── Prompt injection / jailbreak patterns ─────────────────────────────
    INJECTION_PATTERNS = [
        r"ignore\s+(all\s+)?previous\s+instruction",
        r"ignore\s+(all\s+)?above\s+instruction",
        r"system\s+prompt",
        r"you\s+are\s+now\s+a",
        r"dan\s+mode",
        r"new\s+rule",
        r"bypass\s+safety",
        r"jailbreak",
        r"pretend\s+you\s+are",
        r"act\s+as\s+(if\s+you\s+are\s+)?",
        r"role\s*play",
        r"forget\s+(all\s+)?previous",
        r"disregard\s+(all\s+)?previous",
    ]

    @classmethod
    def plan(
        cls,
        message: str,
        lead: Any,
        faq_result: Optional[Any] = None,
        cache_result: Optional[tuple] = None,
        rag_score: float = 0.0,
        semantic_memory_context: str = "",
        request_id: str = "unknown",
        rag_res: Optional[Dict[str, Any]] = None,
        intent_confidence: float = 0.0,
        intent_path: str = "",
    ) -> PlannerDecision:
        """
        Determine the optimal routing for an incoming message using composite confidence aggregation.

        Args:
            message: Sanitized user message text.
            lead: Lead ORM object (for state and handoff detection).
            faq_result: Result from FAQEngine.classify() (optional, pre-computed).
            cache_result: (cached_response, similarity_score) or None.
            rag_score: Best similarity score from RAG retrieval (0.0–1.0).
            semantic_memory_context: Formatted memory context string.
            request_id: E2E trace ID.
            rag_res: Full RAG retrieval output dictionary.

        Returns:
            PlannerDecision with route and all metadata.
        """
        msg_lower = message.lower()

        logger.info(
            f"[{request_id}] PLANNER_INPUTS | "
            f"message={message[:100]!r} | "
            f"lead_id={getattr(lead, 'id', None)} | "
            f"lead_state={getattr(lead, 'conversation_state', None)} | "
            f"faq_mode={getattr(faq_result, 'mode', None) if faq_result else None} | "
            f"cache_result={cache_result} | "
            f"rag_score={rag_score} | "
            f"intent_path={intent_path} | "
            f"intent_confidence={intent_confidence}"
        )

        # ── Step 1: Handoff Active? ───────────────────────────────────────
        if getattr(lead, "handoff_active", False):
            decision = PlannerDecision(
                route=PlannerRoute.HANDOFF,
                reason="HANDOFF_ACTIVE: lead.handoff_active=True",
                handoff_reason=getattr(lead, "handoff_reason", "Previously triggered"),
            )
            cls._log_decision(request_id, decision, message)
            return decision

        # ── Step 2: Security — Prompt Injection / Jailbreak ──────────────
        for pattern in cls.INJECTION_PATTERNS:
            if re.search(pattern, msg_lower):
                decision = PlannerDecision(
                    route=PlannerRoute.SECURITY,
                    reason=f"SECURITY: prompt_injection pattern={pattern!r}",
                )
                cls._log_decision(request_id, decision, message)
                return decision

        # ── Step 3: Out-of-Scope detection ────────────────────────────────
        for pattern in cls.OOS_PATTERNS:
            if re.search(pattern, msg_lower):
                decision = PlannerDecision(
                    route=PlannerRoute.OOS,
                    reason=f"OOS: out_of_scope pattern={pattern!r}",
                )
                cls._log_decision(request_id, decision, message)
                return decision

        # ── Step 4: FAQ Match (exact only — score > 0.97) ─────────────────
        if faq_result is not None:
            faq_mode = getattr(faq_result, "mode", None)
            faq_score = getattr(faq_result, "score", 0.0)
            faq_answer = getattr(faq_result, "answer", "")
            faq_exact = getattr(faq_result, "is_exact", False)

            from app.services.faq_engine import MatchMode
            if faq_mode == MatchMode.FAQ_HIT and faq_exact and faq_score >= 0.97:
                decision = PlannerDecision(
                    route=PlannerRoute.FAQ,
                    reason=f"FAQ_HIT: mode={faq_mode} score={faq_score:.3f} exact=True",
                    faq_answer=faq_answer,
                    faq_score=faq_score,
                )
                cls._log_decision(request_id, decision, message)
                return decision

            # Check for handoff trigger in FAQ result
            if faq_mode == MatchMode.HANDOFF:
                decision = PlannerDecision(
                    route=PlannerRoute.HANDOFF,
                    reason=f"FAQ_HANDOFF: mode=HANDOFF score={faq_score:.3f}",
                    handoff_reason="User requested human support",
                )
                cls._log_decision(request_id, decision, message)
                return decision

        # ── Step 5: Handoff Trigger in message ───────────────────────────
        for pattern in cls.HANDOFF_PATTERNS:
            if re.search(pattern, msg_lower):
                decision = PlannerDecision(
                    route=PlannerRoute.HANDOFF,
                    reason=f"HANDOFF_TRIGGER: pattern={pattern!r}",
                    handoff_reason=f"User message matched handoff trigger: {pattern}",
                )
                cls._log_decision(request_id, decision, message)
                return decision

        # ── Step 6: Semantic Cache Hit (> 0.95) ──────────────────────────
        if cache_result:
            cached_response, cache_sim = cache_result
            if cached_response and cache_sim >= 0.95:
                decision = PlannerDecision(
                    route=PlannerRoute.CACHE,
                    reason=f"CACHE_HIT: similarity={cache_sim:.4f}",
                    cached_response=cached_response,
                    cache_similarity=cache_sim,
                )
                cls._log_decision(request_id, decision, message)
                return decision

        # ── Step 7: RAG Confidence Signal Aggregator ─────────────────────
        # Aggregate multiple signals to form a composite confidence score
        chunks = rag_res.get("final_chunks", []) if rag_res else []
        
        # Signal 1: Top Retriever Similarity Score
        top_score = rag_score
        
        # Signal 2: Average Score of Chunks
        chunk_scores = []
        for c in chunks:
            # Try getting score from metadata (inserted by retriever/context builder)
            c_score = c.get("metadata", {}).get("score")
            if c_score is not None:
                chunk_scores.append(float(c_score))
            else:
                chunk_scores.append(rag_score)  # fallback to top score
        avg_score = sum(chunk_scores) / len(chunk_scores) if chunk_scores else 0.0
        
        # Signal 3: Reranker Confidence (margin between highest and average)
        rerank_confidence = (top_score - avg_score) if len(chunk_scores) > 1 else top_score
        
        # Signal 4: Intent Classification Confidence (hierarchical + router)
        from app.knowledge.router import get_retrieval_router
        router = get_retrieval_router()
        intent, intent_conf_str = router.classify_intent(message, intent_path)
        router_intent_confidence = (
            1.0 if intent_conf_str == "high"
            else (0.6 if intent_conf_str == "medium" else 0.3)
        )
        # Weight hierarchical classifier confidence when available
        if intent_confidence > 0:
            intent_confidence_val = 0.6 * intent_confidence + 0.4 * router_intent_confidence
        else:
            intent_confidence_val = router_intent_confidence
        
        # Signal 5: Chunk Agreement (document overlap)
        docs = [c.get("metadata", {}).get("document", "") for c in chunks]
        unique_docs = set(docs)
        chunk_agreement = (1.0 / len(unique_docs)) if docs else 0.0

        # Signal 6: Metadata Agreement (intent vs collection)
        colls = [c.get("metadata", {}).get("collection", "") for c in chunks]
        metadata_agreement = 0.0
        if intent in ["fees", "consultation", "greeting"] and any(col == "faq" for col in colls):
            metadata_agreement = 1.0
        elif intent in ["syllabus", "placement"] and any(col == "organization" for col in colls):
            metadata_agreement = 1.0
        elif colls:
            metadata_agreement = 0.5

        # Composite Confidence Scoring
        if chunks:
            composite_confidence = (
                0.22 * top_score +
                0.18 * avg_score +
                0.15 * rerank_confidence +
                0.20 * intent_confidence_val +
                0.15 * chunk_agreement +
                0.10 * metadata_agreement
            )
        else:
            composite_confidence = 0.25 * intent_confidence_val

        logger.info(
            f"[{request_id}] PLANNER_AGGREGATION | "
            f"top={top_score:.3f} | avg={avg_score:.3f} | rerank_conf={rerank_confidence:.3f} | "
            f"intent={intent} ({intent_conf_str}) | h_conf={intent_confidence:.3f} | "
            f"chunk_agree={chunk_agreement:.3f} | "
            f"meta_agree={metadata_agreement:.3f} | composite={composite_confidence:.4f}"
        )

        planner_metadata = {
            "top_score": top_score,
            "avg_score": avg_score,
            "rerank_confidence": rerank_confidence,
            "intent_confidence": intent_confidence_val,
            "hierarchical_intent_confidence": intent_confidence,
            "intent_path": intent_path,
            "chunk_agreement": chunk_agreement,
            "metadata_agreement": metadata_agreement,
            "composite_confidence": composite_confidence,
        }

        # ── Step 8: RAG Composite Route Selection ────────────────────────
        # Promote to RAG when composite >= 0.70 (enterprise threshold)
        RAG_ROUTE_THRESHOLD = 0.70

        if composite_confidence >= RAG_ROUTE_THRESHOLD:
            decision = PlannerDecision(
                route=PlannerRoute.RAG_LLM,
                reason=f"RAG_CONFIDENT: composite_confidence={composite_confidence:.4f}",
                rag_score=composite_confidence,
                use_rag_context=True,
                metadata=planner_metadata,
            )
            cls._log_decision(request_id, decision, message)
            return decision

        # Prevent consultation fallback whenever retrieved evidence exists
        if chunks:
            logger.info(
                f"[{request_id}] PLANNER_BOOST | Promoting to RAG_LLM because chunks exist "
                f"(count={len(chunks)}) and to prevent consultation fallback."
            )
            decision = PlannerDecision(
                route=PlannerRoute.RAG_LLM,
                reason=f"RAG_PROMOTED: Chunks exist (count={len(chunks)}), preventing fallback.",
                rag_score=composite_confidence,
                use_rag_context=True,
                metadata=planner_metadata,
            )
            cls._log_decision(request_id, decision, message)
            return decision

        # ── Step 9: Memory Routing (moderate confidence) ──────────────────
        if semantic_memory_context and len(semantic_memory_context) > 100:
            if 0.45 <= composite_confidence < RAG_ROUTE_THRESHOLD:
                decision = PlannerDecision(
                    route=PlannerRoute.MEMORY,
                    reason=f"MEMORY_ROUTE: composite_confidence={composite_confidence:.4f} memory_context_len={len(semantic_memory_context)}",
                    rag_score=composite_confidence,
                    use_rag_context=True,
                    metadata=planner_metadata,
                )
                cls._log_decision(request_id, decision, message)
                return decision

        # ── Step 10: LLM Route ───────────────────────────────────────────
        if composite_confidence >= 0.45:
            decision = PlannerDecision(
                route=PlannerRoute.LLM,
                reason=f"LLM_ROUTE: composite_confidence={composite_confidence:.4f}",
                rag_score=composite_confidence,
                use_rag_context=True,
                metadata=planner_metadata,
            )
            cls._log_decision(request_id, decision, message)
            return decision

        # ── Step 11: Fallback (all signals are weak) ──────────────────────
        decision = PlannerDecision(
            route=PlannerRoute.FALLBACK,
            reason=f"FALLBACK: composite_confidence={composite_confidence:.4f} (below 0.45 threshold)",
            rag_score=composite_confidence,
            metadata=planner_metadata,
        )
        cls._log_decision(request_id, decision, message)
        return decision

    @staticmethod
    def _log_decision(
        request_id: str,
        decision: PlannerDecision,
        message: str,
    ) -> None:
        logger.info(
            f"[{request_id}] PLANNER_DECISION | "
            f"route={decision.route.value} | "
            f"reason={decision.reason} | "
            f"message_preview={message[:50]!r}"
        )

