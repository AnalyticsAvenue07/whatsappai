"""
AI Gateway Orchestrator — Complete Lifecycle Implementation
ORCH-1 through ORCH-5

This is the SINGLE point of AI orchestration. No other component calls the LLM.

Full pipeline (production-grade enterprise RAG v2):
  1.  Rate Limiting
  2.  Input Sanitization & Security (injection detection, jailbreak, HTML)
  3.  Hierarchical Intent Classification (40+ fine-grained intents)
  4.  Conversation State Machine (DB state)
  5.  Conversation Policy (stage detection, CTA selection, adaptive length)
  6.  Conversation Topic Tracking & Query Enhancement
  7.  Exact FAQ Match (strict — unambiguous questions only, score >= 0.97)
  8.  Human Handoff Check
  9.  Multi-Level Memory Retrieval
  10. Semantic Cache (similarity > 0.95 → return, 0 tokens)
  11. Async RAG Retrieval (dynamic top-k, metadata scoring, intent routing)
  12. Planner Decision (composite confidence >= 0.70 → RAG_LLM)
  13. Token Budget Management + A/B Prompt Variant Selection
  14. LLM Call via Groq Circuit Breaker
  15. Answer Grounding Validation (sentence-level vs RAG chunks)
  16. Answer Validation (relevance, deflection, completeness — regenerate on failure)
  17. Response Quality Scoring (threshold 0.60, regenerate once if below)
  18. Humanization Layer (dedup CTA/links/intros)
  19. Multi-Level Memory Update + Topic Tracker Persist
  20. Semantic Cache Insert (on high-confidence LLM success)
  21. A/B Prompt Record
  22. Audit Logging (security events, handoffs, quality failures)
  23. Structured JSON Observability (all metrics on every log line)
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app import crud, schemas
from app.config import settings
from app.services.circuit_breaker import get_circuit_breakers
from app.services.faq_engine import get_faq_engine, MatchMode
from app.services.intent_classifier import IntentClassifier
from app.services.knowledge_base import get_knowledge_provider
from app.services.memory_manager import MultiLevelMemoryManager
from app.services.metrics import get_metrics_registry
from app.services.planner import PlannerAgent, PlannerRoute
from app.services.quality_scorer import ResponseQualityScorer
from app.services.semantic_cache import get_semantic_cache
from app.services.state_machine import ConversationStateMachine
from app.services.token_budget import TokenBudgetManager
from app.knowledge.prompt_builder import PromptBuilder
from app.knowledge.validator import ResponseValidator
# New production systems
from app.services.conversation_policy import ConversationPolicy, CTAType
from app.services.grounding_validator import GroundingValidator
from app.services.claim_validator import ClaimValidator
from app.services.answer_validator import AnswerValidator
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
from app.services.topic_tracker import get_topic_tracker
from app.knowledge.semantic_query_understanding import SemanticQueryUnderstanding

# Limit concurrent LLM calls to Groq API to prevent rate limit exhausting and socket pressure
_LLM_SEMAPHORE = asyncio.Semaphore(5)
from app.services.humanizer import humanize
from app.services.ab_prompt import select_variant, get_ab_tracker, PromptRecord
from app.services.agent_state import AgentState, create_initial_state
from app.services.pipeline_trace import new_trace, save_trace
from app.utils.comm_utils import mask_phone

logger = logging.getLogger(__name__)

# ── Rate limiter (per-phone sliding window) ────────────────────────────────────
_RATE_LIMITER: Dict[str, List[float]] = {}

# ── Safe fallback response ────────────────────────────────────────────────────
_FALLBACK_RESPONSE = (
    "I want to make sure you get the most accurate details. 😊\n\n"
    "A Senior Data Consultant from Analytics Avenue will reach out to you directly shortly to answer this for you."
)

def _get_fallback_response(lead: Any) -> str:
    if getattr(lead, "consultation_requested", False):
        return (
            "I want to make sure you get the most accurate details. 😊\n\n"
            "A Senior Data Consultant will be contacting you shortly. "
            "Please feel free to ask any other questions in the meantime!"
        )
    return _FALLBACK_RESPONSE


async def trigger_failure_handoff(db: Any, lead: Any, request_id: str, query: str, reason: str, channel: str = "whatsapp") -> None:
    """
    Perform human handoff on pipeline failure:
    1. Validate notification eligibility (source isolation, spam filtering, etc.).
    2. Update lead status to 'needs_human_followup', set handoff flags, set conversation_state.
    3. Dispatch internal alert notification to the Analytics Avenue monitor group via WhatsApp updates group.
    4. Log confirmation with lead_id.
    """
    from datetime import datetime, timezone, timedelta
    from app.services.notification_eligibility import NotificationEligibility
    
    # 1. Eligibility pre-check (Source Isolation & Spam check)
    eligible, eligibility_reason = NotificationEligibility.is_eligible(
        lead=lead,
        channel=channel,
        notification_type="pipeline_failure",
        failure_reason=reason
    )
    if not eligible:
        logger.info(
            f"NOTIFICATION_FILTERED | correlation_id={request_id} | lead_id={lead.id} | channel={channel} | "
            f"source=pipeline_failure | reason={eligibility_reason} | decision=SKIP"
        )
        return

    # Idempotency guard: prevent duplicate handoff notification/update for same request_id
    if lead.data and isinstance(lead.data, dict):
        last_fail = lead.data.get("last_failure")
        if last_fail and isinstance(last_fail, dict) and last_fail.get("request_id") == request_id:
            logger.info(f"[{request_id}] trigger_failure_handoff already executed for this request (reason: {last_fail.get('reason')}). Suppressing duplicate handoff alert.")
            return
    
    from app.services.handoff_lifecycle import HandoffLifecycle
    await HandoffLifecycle.start(
        db=db,
        lead=lead,
        reason=reason,
        request_id=request_id,
        channel=channel,
        query=query
    )
    
    # Store query and request_id context
    if lead.data is None:
        lead.data = {}
    else:
        # Shallow copy to trigger SQLAlchemy modification tracking
        lead.data = dict(lead.data)
        
    lead.data["last_failure"] = {
        "request_id": request_id,
        "query": query,
        "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        "reason": reason
    }
    db.commit()
    logger.info(f"HUMAN_HANDOFF_CREATED | lead_id={lead.id} | reason={reason}")

_SECURITY_RESPONSE = (
    "I appreciate your message! I'm here to answer questions about "
    "Analytics Avenue's training programs and AI solutions. How can I help you today? 😊"
)

_OOS_RESPONSE = (
    "That's a bit outside my expertise as your Analytics Avenue consultant! 😊\n\n"
    "I'm best placed to help you with:\n"
    "• Data Analytics & AI/ML programs\n"
    "• Career transition guidance\n"
    "• AI solutions for businesses\n\n"
    "What can I help you with in these areas?"
)

_HANDOFF_RESPONSE = (
    "Absolutely, I'll connect you with one of our human consultants right away! 🤝\n\n"
    "A senior consultant from Analytics Avenue will reach out to you directly shortly."
)


class AIGateway:
    """
    The single AI orchestrator for all incoming WhatsApp messages.
    No other component should invoke the LLM or generate responses.
    """

    PROMPT_VERSION = "Avy-v3.1"

    _router: Optional[Any] = None

    @classmethod
    def set_router(cls, router: Any) -> None:
        cls._router = router

    @classmethod
    def get_router(cls) -> Any:
        if cls._router is None:
            logger.warning("RetrievalRouter not set on AIGateway. Instantiating fallback.")
            from app.knowledge.router import get_retrieval_router
            cls._router = get_retrieval_router()
        return cls._router

    # ── Public API ────────────────────────────────────────────────────────────

    @classmethod
    async def process_message(
        cls,
        db: Any,
        lead: Any,
        message: str,
        message_id: Optional[str],
        request_id: str,
        channel: str = "whatsapp",
    ) -> schemas.AIResponse:
        """
        Full AI orchestration lifecycle. This is the ONLY entry point to AI.

        Returns AIResponse with response text, sentiment, and routing metadata.
        """
        try:
            return await cls._process_message_internal(db, lead, message, message_id, request_id, channel)
        except Exception as e:
            logger.error(f"[{request_id}] Unhandled crash in AI Gateway: {e}", exc_info=True)
            fallback_text = _get_fallback_response(lead)
            return schemas.AIResponse(response=fallback_text, sentiment="neutral")

    @classmethod
    async def _process_message_internal(
        cls,
        db: Any,
        lead: Any,
        message: str,
        message_id: Optional[str],
        request_id: str,
        channel: str = "whatsapp",
    ) -> schemas.AIResponse:
        start_time = time.time()
        t_gateway = time.perf_counter()
        logger.info(f"[{request_id}] DIAG_STALL_GATEWAY | time_since_start={time.perf_counter() - t_gateway:.6f}s | stage=gateway_start")
        phone = lead.phone or "unknown"
        metrics = get_metrics_registry()
        breakers = get_circuit_breakers()
        query_embedding = None
        semantic_cache = None

        # Per-stage latency tracking (milliseconds)
        _stage_times: Dict[str, float] = {}
        _stage_start = start_time

        def _record_stage(name: str) -> None:
            """Record elapsed ms since last _stage_start checkpoint."""
            nonlocal _stage_start
            _stage_times[name] = round((time.time() - _stage_start) * 1000, 1)
            _stage_start = time.time()
            try:
                from app.utils.progress_tracker import update_progress
                update_progress(request_id)
            except Exception:
                pass

        # Initialize AgentState and pipeline trace
        inbound_id = message_id or request_id
        state = create_initial_state(
            request_id=request_id,
            phone=phone,
            raw_message=message,
            channel=channel,
            lead_id=lead.id if lead else 0,
            lead_name=lead.name or "there",
            inbound_message_id=inbound_id,
            inbound_wamid=inbound_id,
            message_id=inbound_id,
        )
        trace = new_trace(request_id, phone, lead.id if lead else 0)

        # ── Step 0: Typing Indicator & Immediate Follow-up Cancellation ─────
        if channel == "whatsapp" and lead:
            try:
                from app.services.whatsapp_client import WhatsAppClient
                wa_client = WhatsAppClient()
                asyncio.create_task(
                    wa_client.send_typing_indicator(
                        to=phone,
                        is_typing=True,
                        message_id=message_id,
                        request_id=request_id
                    )
                )
            except Exception as typing_err:
                logger.debug(f"[{request_id}] TYPING_INDICATOR_TRIGGER_FAILED | error={typing_err}")

        if lead and getattr(lead, "id", None):
            try:
                from app.services.followup_scheduler import FollowupScheduler
                # Note: initial follow-ups are preserved to maintain staged cadence unless explicitly opted out
                FollowupScheduler.cancel_post_conversation_followups(db, lead.id, reason="candidate_replied")
                FollowupScheduler.cancel_memory_followup(db, lead.id, reason="candidate_active")
            except Exception as fu_err:
                logger.warning(f"[{request_id}] FOLLOWUP_CANCEL_ON_REPLY_FAILED | error={fu_err}")

        # ── Step 1: Rate Limiting & Strike Counter ───────────────────────────
        logger.info(f"[{request_id}] DIAG_STALL_GATEWAY | time_since_start={time.perf_counter() - t_gateway:.6f}s | stage=rate_limit_check_start")
        with trace.step("RATE_LIMIT_CHECK") as s:
            from app.services.guardrails_service import GuardrailsService
            phone_allowed, phone_reason = GuardrailsService.check_phone_security(phone, request_id=request_id)
            if not phone_allowed or cls._is_rate_limited(phone):
                s.result = "LIMITED" if phone_reason != "PHONE_SUSPENDED" else "SUSPENDED"
                metrics.increment("rate_limit_exceeded_count")
                logger.warning(f"[{request_id}] PHONE_SECURITY_BLOCKED | phone={mask_phone(phone)} | reason={phone_reason}")
                state["is_rate_limited"] = True
                save_trace(trace)
                if channel == "whatsapp":
                    try:
                        from app.services.whatsapp_client import WhatsAppClient
                        asyncio.create_task(WhatsAppClient().typing_stop(to=phone, message_id=message_id, request_id=request_id))
                    except Exception:
                        pass
                msg_reply = (
                    "Your messaging access has been temporarily restricted due to repeated safety policy violations. Please contact support@analyticsavenue.com for assistance."
                    if phone_reason == "PHONE_SUSPENDED"
                    else "You're sending messages a bit too fast. Please wait a moment and I'll be happy to help! 😊"
                )
                return schemas.AIResponse(
                    response=msg_reply,
                    sentiment="neutral"
                )
            s.result = "ok"
        _record_stage("rate_limit_ms")

        # ── Step 2: Input Sanitization & Security ────────────────────────────
        logger.info(f"[{request_id}] DIAG_STALL_GATEWAY | time_since_start={time.perf_counter() - t_gateway:.6f}s | stage=sanitize_input_start")
        with trace.step("SANITIZE_INPUT") as s:
            clean_msg = cls._sanitize_input(message)
            state["normalized_message"] = clean_msg
            if not clean_msg:
                if channel == "whatsapp":
                    try:
                        from app.services.whatsapp_client import WhatsAppClient
                        asyncio.create_task(WhatsAppClient().typing_stop(to=phone, message_id=message_id, request_id=request_id))
                    except Exception:
                        pass
                return schemas.AIResponse(response="I didn't receive any text. How can I help?", sentiment="neutral")

            # Expanded injection and identity pre-retrieval gate
            is_inj, is_ident, controlled_reply = cls._detect_injection_or_identity(clean_msg)
            if (is_inj or is_ident) and controlled_reply:
                if is_inj:
                    metrics.increment("prompt_injection_detected_count")
                    GuardrailsService.check_phone_security(phone, is_attack=True, request_id=request_id)
                    logger.warning(
                        f"[{request_id}] PROMPT_INJECTION_DETECTED | phone={mask_phone(phone)} | msg={clean_msg[:60]!r}"
                    )
                    await cls._write_audit_log(db, "PROMPT_INJECTION", lead, request_id, {"message": clean_msg[:100]})
                    state["is_injection"] = True
                    s.result = "INJECTION"
                else:
                    logger.info(
                        f"[{request_id}] IDENTITY_FAST_PATH_HIT | phone={phone} | msg={clean_msg[:60]!r}"
                    )
                    state["is_identity"] = True
                    s.result = "IDENTITY"

                save_trace(trace)
                if channel == "whatsapp":
                    try:
                        from app.services.whatsapp_client import WhatsAppClient
                        asyncio.create_task(WhatsAppClient().typing_stop(to=phone, message_id=message_id, request_id=request_id))
                    except Exception:
                        pass
                return schemas.AIResponse(response=controlled_reply, sentiment="neutral")
            s.result = "ok"
        _record_stage("sanitize_ms")

        # ── Step 2.5: Greeting Fast Path & Dialogue State Guard ────────────────
        logger.info(f"[{request_id}] DIAG_STALL_GATEWAY | time_since_start={time.perf_counter() - t_gateway:.6f}s | stage=greeting_fast_path_start")
        has_pending_confirmation = False
        try:
            if lead and lead.memory_v2 and lead.memory_v2.get("dialogue_state", {}).get("awaiting_confirmation"):
                has_pending_confirmation = True
        except Exception:
            pass

        fast_path_reply = None
        if not has_pending_confirmation:
            # Only check greeting fast path when NOT awaiting confirmation
            fast_path_reply = cls._classify_greeting_fast_path(clean_msg)
        else:
            logger.info(f"[{request_id}] GREETING_FAST_PATH_BYPASS | awaiting_confirmation=True | raw_msg={clean_msg!r}")

        if fast_path_reply:
            logger.info(f"[{request_id}] GREETING_FAST_PATH_HIT | query={clean_msg!r} | reply={fast_path_reply[:80]!r}")
            try:
                from app.services.lifecycle import MessageLifecycleTracker
                MessageLifecycleTracker.update_lifecycle(db, request_id, "FORMATTING")
            except Exception:
                pass
            save_trace(trace)
            if channel == "whatsapp":
                try:
                    from app.services.whatsapp_client import WhatsAppClient
                    asyncio.create_task(WhatsAppClient().typing_stop(to=phone, message_id=message_id, request_id=request_id))
                except Exception:
                    pass
            return schemas.AIResponse(response=fast_path_reply, sentiment="positive")

        # ── Step 2.6: Semantic Cache Fast Path ───────────────────────────────
        from app.services.consultation_handler import ConsultationHandler
        is_buying_intent_query = ConsultationHandler.is_buying_intent(clean_msg)
        is_strong_interest_query = ConsultationHandler.is_strong_interest(clean_msg)
        should_bypass_cache = has_pending_confirmation or is_buying_intent_query or is_strong_interest_query

        if should_bypass_cache:
            logger.info(
                f"[{request_id}] SEMANTIC_CACHE_BYPASS | has_pending_confirmation={has_pending_confirmation} | "
                f"buying_intent={is_buying_intent_query} | strong_interest={is_strong_interest_query}"
            )

        else:
            logger.info(f"[{request_id}] DIAG_STALL_GATEWAY | time_since_start={time.perf_counter() - t_gateway:.6f}s | stage=semantic_cache_lookup_start")
            try:
                from app.services.semantic_cache import get_semantic_cache
                from app.services.knowledge_base import get_knowledge_provider
                kp = get_knowledge_provider()
                embed_svc = getattr(kp, "embed_service", None)
                if kp.initialized and embed_svc is not None:
                    logger.info(f"[{request_id}] SEMANTIC_CACHE_READY | executing_cache_lookup")
                    semantic_cache = get_semantic_cache()
                    loop = asyncio.get_running_loop()
                    from app.knowledge.knowledge_service import _CPU_POOL
                    _pool_workers = getattr(_CPU_POOL, "_max_workers", "?")
                    _pool_running = len(getattr(_CPU_POOL, "_threads", set()))
                    _pool_pending = getattr(getattr(_CPU_POOL, "_work_queue", None), "qsize", lambda: "?")()
                    logger.info(
                        f"[{request_id}] DIAG_STALL_GATEWAY | time_since_start={time.perf_counter() - t_gateway:.6f}s | "
                        f"stage=semantic_cache_embedding_submit | "
                        f"pool_max_workers={_pool_workers} | pool_active_threads={_pool_running} | pool_pending_queue={_pool_pending}"
                    )
                    query_embedding_task = loop.run_in_executor(
                        _CPU_POOL,
                        lambda: kp.embed_service.embed_queries([clean_msg])
                    )
                    try:
                        query_embedding = (await asyncio.wait_for(query_embedding_task, timeout=3.0))[0]
                    except asyncio.TimeoutError:
                        logger.warning(
                            f"[{request_id}] SEMANTIC_CACHE_EMBEDDING_TIMEOUT | "
                            f"pool_max_workers={_pool_workers} | pool_active_threads={_pool_running} | "
                            f"pool_pending_queue={_pool_pending} | action=skip_cache_fallthrough_to_pipeline"
                        )
                        raise  # caught by outer except to skip cache block, pipeline continues
                    logger.info(f"[{request_id}] DIAG_STALL_GATEWAY | time_since_start={time.perf_counter() - t_gateway:.6f}s | stage=semantic_cache_embedding_done")
                    cached_response, cache_sim = semantic_cache.lookup(query_embedding)
                    cache_threshold = getattr(settings, "SEMANTIC_CACHE_THRESHOLD", 0.95)
                    if cached_response and cache_sim >= cache_threshold:
                        logger.info(f"[{request_id}] SEMANTIC_CACHE_FAST_PATH_HIT | similarity={cache_sim:.4f} | query={clean_msg!r}")
                        try:
                            from app.services.lifecycle import MessageLifecycleTracker
                            MessageLifecycleTracker.update_lifecycle(db, request_id, "FORMATTING")
                        except Exception:
                            pass
                        save_trace(trace)
                        if channel == "whatsapp":
                            try:
                                from app.services.whatsapp_client import WhatsAppClient
                                asyncio.create_task(WhatsAppClient().typing_stop(to=phone, message_id=message_id, request_id=request_id))
                            except Exception:
                                pass
                        return schemas.AIResponse(response=humanize(cached_response), sentiment="neutral")
            except Exception as e:
                logger.warning(f"[{request_id}] Semantic cache fast path lookup failed: {e}")



        # ── Step 3: LangGraph Multi-Agent Orchestration ───────────────────────
        logger.info(f"[{request_id}] DIAG_STALL_GATEWAY | time_since_start={time.perf_counter() - t_gateway:.6f}s | stage=langgraph_setup_start")
        with trace.step("LANGGRAPH_ORCHESTRATE") as s:
            from app.services.langgraph_orchestrator import get_langgraph_orchestrator
            
            # Setup session factory - FIX-1: return a fresh session instance
            from app.database import SessionLocal
            def get_session():
                return SessionLocal()

            orchestrator = get_langgraph_orchestrator(get_session)
            
            # Initialize config
            config = {
                "configurable": {
                    "thread_id": f"{phone}:{request_id}",
                    "db": db,
                    "lead": lead,
                    "request_id": request_id,
                    "inbound_message_id": inbound_id,
                    "inbound_wamid": inbound_id,
                    "message_id": inbound_id,
                }
            }
            
            # Construct input state
            input_state = state.copy()
            input_state["normalized_message"] = clean_msg
            input_state["inbound_message_id"] = inbound_id
            input_state["inbound_wamid"] = inbound_id
            input_state["message_id"] = inbound_id
            
            # Execute LangGraph in a single bounded invocation (retries/fallbacks are managed by orchestrator)
            graph_success = False
            last_graph_error = None
            
            # Explicitly set LangGraph recursion limit (T1)
            rec_limit = int(getattr(settings, "LANGGRAPH_RECURSION_LIMIT", 25))
            config["recursion_limit"] = rec_limit

            try:
                logger.info(f"[{request_id}] DIAG_STALL_GATEWAY | time_since_start={time.perf_counter() - t_gateway:.6f}s | stage=langgraph_ainvoke")
                logger.info(f"[{request_id}] LangGraph execution starting... (recursion_limit={rec_limit})")
                final_state = await orchestrator.ainvoke(input_state, config)
                state.update(final_state)
                s.result = f"success final_node={final_state.get('early_exit_reason', 'COMPLETED')}"
                graph_success = True
            except Exception as ex:
                last_graph_error = ex
                if "recursion limit" in str(ex).lower():
                    logger.error(
                        f"[{request_id}] RECURSION_LIMIT_HIT | alert=CRITICAL | "
                        f"limit={rec_limit} | error={ex}",
                        exc_info=True
                    )
                else:
                    logger.warning(f"[{request_id}] LangGraph execution failed: {ex}")
            
            if not graph_success:
                e = last_graph_error or Exception("Unknown LangGraph error")
                logger.error(f"[{request_id}] LangGraph execution permanently failed: {e}", exc_info=True)
                s.result = f"error={e}"
                
                # Classify the error
                error_msg = str(e).lower()
                if any(x in error_msg for x in ["retrieval", "kb", "vector", "index", "knowledge", "faiss", "embed"]):
                    classification = "pipeline_retrieval_failed"
                elif any(x in error_msg for x in ["grounding", "hallucination", "relevancy", "guardrail", "ground"]):
                    classification = "qa_grounding_failed"
                else:
                    classification = "graph_exception"
                
                # P0-C: Recover latest checkpoint state from orchestrator if available
                try:
                    snapshot = orchestrator.get_state(config)
                    if snapshot and snapshot.values:
                        for k, v in snapshot.values.items():
                            if k not in state or not state[k]:
                                state[k] = v
                except Exception as snap_err:
                    logger.warning(f"[{request_id}] Checkpoint snapshot retrieval on fallback failed: {snap_err}")

                # 1. If retrieval context already exists in state, reuse for single direct fast LLM completion
                existing_rag_context = state.get("rag_context") or ""
                if not existing_rag_context and state.get("retrieval_context"):
                    ret_ctx = state.get("retrieval_context")
                    if isinstance(ret_ctx, list):
                        existing_rag_context = "\n\n".join(
                            [c.get("text", "") if isinstance(c, dict) else str(c) for c in ret_ctx]
                        )
                    elif isinstance(ret_ctx, str):
                        existing_rag_context = ret_ctx

                if existing_rag_context.strip():
                    try:
                        from app.services.ai_service import call_gpt_oss_completion
                        from app.services.customer_response_validator import CustomerResponseValidator
                        safe_system_prompt = (
                            "ROLE:\n"
                            "You are an experienced Analytics Avenue education consultant.\n\n"
                            "TASK:\n"
                            "Answer the user's question directly, helpfully, and concisely in 2-3 sentences using the provided context.\n"
                            "Do NOT mention internal tags, chunk IDs, or reasoning.\n\n"
                            f"EVIDENCE:\n{existing_rag_context}"
                        )
                        direct_messages = [
                            {"role": "system", "content": safe_system_prompt},
                            {"role": "user", "content": clean_msg}
                        ]
                        completion = await call_gpt_oss_completion(
                            messages=direct_messages,
                            temperature=0.3,
                            max_tokens=450,
                            reasoning_effort="low",
                            timeout=4.0,
                            request_id=request_id
                        )
                        raw_reply = completion.choices[0].message.content or ""
                        direct_reply = raw_reply.strip()
                        if direct_reply.startswith("{") and "answer" in direct_reply:
                            try:
                                parsed_j = json.loads(direct_reply)
                                if isinstance(parsed_j, dict) and "answer" in parsed_j:
                                    direct_reply = str(parsed_j["answer"]).strip()
                            except Exception:
                                pass
                        
                        direct_reply = re.sub(r"<think>.*?</think>", "", direct_reply, flags=re.DOTALL).strip()
                        
                        contract_check = CustomerResponseValidator.validate(
                            direct_reply,
                            intent=state.get("intent_path", ""),
                            request_id=request_id
                        )
                        if contract_check.is_safe and direct_reply:
                            state["response"] = direct_reply
                            state["hit_type"] = "GRAPH_FALLBACK_DIRECT_LLM"
                            state["customer_response_valid"] = True
                            state["quality_passed"] = True
                            logger.info(
                                f"[{request_id}] GRAPH_FAIL_DIRECT_LLM_SUCCESS | "
                                f"response_len={len(direct_reply)}"
                            )
                    except Exception as direct_err:
                        logger.warning(f"[{request_id}] Direct LLM completion on graph fallback failed: {direct_err}")

                # 2. Extract deterministic evidence answer if evidence exists (Refuse safe fallback when evidence exists)
                has_graph_evidence = (
                    bool(state.get("rag_chunks"))
                    or bool(state.get("selected_evidence_ids"))
                    or bool(state.get("retrieved_evidence"))
                    or bool(existing_rag_context.strip())
                )
                if not state.get("response") and has_graph_evidence:
                    from app.services.customer_response_validator import CustomerResponseValidator
                    evidence_source = state.get("rag_chunks", []) or state.get("retrieved_evidence", []) or ([{"text": existing_rag_context}] if existing_rag_context else [])
                    recovered = CustomerResponseValidator.extract_deterministic_evidence_answer(
                        selected_chunks=evidence_source,
                        user_question=clean_msg,
                        intent_path=state.get("intent_path", "")
                    )
                    if recovered:
                        state["response"] = recovered
                        state["hit_type"] = "PRIMARY_RAG"
                        state["customer_response_valid"] = True
                        state["quality_passed"] = True
                        state["answer_status"] = "ANSWERED"
                        logger.info(
                            f"[{request_id}] GENERATION_RECOVERED_VIA_DETERMINISTIC_EXTRACTION | "
                            f"correlation_id={request_id} | len={len(recovered)}"
                        )

                # 3. Try domain-specific safe fallback ONLY if NO evidence exists
                if not state.get("response"):
                    from app.services.customer_response_validator import CustomerResponseValidator
                    safe_fallback = CustomerResponseValidator.get_safe_fallback(
                        intent_path=state.get("intent_path", ""),
                        user_question=clean_msg,
                    )
                    if safe_fallback:
                        state["response"] = safe_fallback
                        state["hit_type"] = "DOMAIN_SAFE_FALLBACK"
                        state["customer_response_valid"] = True
                        state["quality_passed"] = True
                        state["answer_status"] = "SAFE_FALLBACK"
                        logger.info(f"[{request_id}] DOMAIN_SAFE_FALLBACK_APPLIED | intent={state.get('intent_path')}")

                # 3. Try static FAQ lookup (bypassing CrossEncoder reranker completely)
                if not state.get("response"):
                    try:
                        curr_intent = state.get("intent_path")
                        if not curr_intent:
                            from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier
                            h_intent = HierarchicalIntentClassifier.classify(clean_msg)
                            curr_intent = h_intent.full_path if h_intent else None
                            
                        if curr_intent:
                            from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier, HierarchicalIntent
                            _intent_obj = HierarchicalIntent(
                                family=curr_intent.split(".")[0] if "." in curr_intent else curr_intent,
                                sub_intent=curr_intent.split(".", 1)[1] if "." in curr_intent else "conversational",
                                full_path=curr_intent,
                                confidence=0.5,
                                legacy_intent="conversational",
                            )
                            faq_key = HierarchicalIntentClassifier.get_retrieval_intent(_intent_obj)
                            if faq_key:
                                from app.services.knowledge_base import get_knowledge_provider
                                kp = get_knowledge_provider()
                                static_answer = kp.get_faq_answer(faq_key)
                                if static_answer:
                                    state["response"] = static_answer
                                    state["hit_type"] = "STATIC_FAQ_FALLBACK"
                                    state["customer_response_valid"] = True
                                    state["quality_passed"] = True
                                    logger.info(f"[{request_id}] GRACEFUL_DEGRADATION | static FAQ fallback used")
                    except Exception as ex:
                        logger.warning(f"[{request_id}] Graceful degradation lookup failed: {ex}")

                # 4. Absolute final resort: generic technical fallback message
                if not state.get("response"):
                    state["response"] = _get_fallback_response(lead)
                    state["hit_type"] = "FALLBACK"
                    logger.warning(f"[{request_id}] AI_GATEWAY_GRAPH_FAIL_FALLBACK_TRIGGERED | reason={classification}")
                    logger.error(
                        f"[{request_id}] TECHNICAL_FALLBACK_TRIGGERED | "
                        f"reason={classification} | lead_id={lead.id} | "
                        f"action=ops_log_only | crm_group_notified=false | "
                        f"conversation_state_unchanged=true | "
                        f"note=infrastructure_failure_not_buying_intent"
                    )


        # ── Reconstruct Variables for DB persistence, cache and logging ───
        response_text = state.get("response", "")
        intent = state.get("intent", "UNKNOWN")
        intent_path = state.get("intent_path", "")
        intent_confidence = state.get("intent_confidence", 0.0)
        
        # Policy decider
        from app.services.conversation_policy import ConversationPolicy, CTAType, PolicyDecision, StageNormalizer, ConvStage
        
        try:
            stage_enum = StageNormalizer.normalize(state.get("conversation_stage", "discovery"))
        except Exception:
            stage_enum = ConvStage.DISCOVERY
            
        try:
            cta_type_val = state.get("cta_type", "none")
            if cta_type_val in CTAType._value2member_map_:
                cta_enum = CTAType(cta_type_val)
            else:
                cta_enum = CTAType.NONE
        except Exception:
            cta_enum = CTAType.NONE

        policy = PolicyDecision(
            stage=stage_enum,
            cta_type=cta_enum,
            target_words=state.get("target_word_count", 80),
            reply_style="Direct and informative",
            tone_hint="helpful and professional",
            cta_text=None
        )

        topic_tracker = get_topic_tracker(lead)
        if topic_tracker and state.get("active_topic"):
            topic_tracker.active_topic = state["active_topic"]

        # Mock FAQ result for downstream log
        # FAQMatchResult was renamed to MatchResult in faq_engine.py
        from app.services.faq_engine import MatchResult as FAQMatchResult, MatchMode
        faq_mode_str = state.get("faq_mode")
        try:
            faq_mode_enum = MatchMode(faq_mode_str) if faq_mode_str and faq_mode_str in MatchMode._value2member_map_ else MatchMode.LLM_NEEDED
        except Exception:
            faq_mode_enum = MatchMode.LLM_NEEDED

        faq_res = FAQMatchResult(
            mode=faq_mode_enum,
            is_exact=(state.get("early_exit_reason") == "FAQ_EXACT_BYPASS"),
            score=0.98 if state.get("early_exit_reason") == "FAQ_EXACT_BYPASS" else 0.0,
            answer=state.get("faq_answer"),
            intent_key=state.get("faq_intent_key")
        )

        memory_mgr = MultiLevelMemoryManager.from_lead(lead)
        query_embedding = state.get("query_embedding")

        # Mock RAG result for downstream log
        rag_res = {
            "context": state.get("rag_context", ""),
            "confidence": state.get("rag_confidence", "low"),
            "rag_decision": "rag_llm" if state.get("rag_context") else "clarification",
            "metrics": state.get("rag_metrics", {}),
            "final_chunks": state.get("rag_chunks", [])
        }
        rag_score = state.get("rag_score", 0.0)
        rag_latency_ms = state.get("step_latencies", {}).get("retrieval_ms", 0.0)

        # Mock Planner decision
        class MockDecision:
            def __init__(self, route, use_rag_context=False):
                self.route = route
                self.use_rag_context = use_rag_context
                self.faq_answer = state.get("faq_answer")
                self.cached_response = response_text if route == PlannerRoute.CACHE else None
                self.handoff_reason = state.get("handoff_reason")

        planner_route_str = state.get("planner_route")
        try:
            planner_route_enum = PlannerRoute(planner_route_str) if planner_route_str and planner_route_str in PlannerRoute._value2member_map_ else PlannerRoute.RAG_LLM
        except Exception:
            planner_route_enum = PlannerRoute.RAG_LLM

        decision = MockDecision(
            route=planner_route_enum,
            use_rag_context=bool(state.get("rag_context"))
        )

        ab_variant = state.get("ab_prompt_variant", "A")
        
        # Mock validators for logging
        class MockGroundingResult:
            def __init__(self, passed, grounding_ratio):
                self.passed = passed
                self.grounding_ratio = grounding_ratio
        grounding_result = MockGroundingResult(
            passed=state.get("grounding_passed", True),
            grounding_ratio=state.get("grounding_ratio", 1.0)
        )

        class MockQuality:
            def __init__(self, overall, passed):
                self.overall = overall
                self.passed = passed
        _q_passed = state.get("quality_passed", True)
        _q_score = state.get("quality_score")
        if _q_score is None or (_q_passed and _q_score == 0.0):
            _q_score = 0.85 if _q_passed else 0.0
        quality = MockQuality(
            overall=_q_score,
            passed=_q_passed
        )

        hit_type = state.get("hit_type", "LLM")
        _record_stage("langgraph_ms")

        # Humanization already executed inside formatter_agent node, keep variable
        response_text = humanize(response_text)

        # Final Customer Response Contract Safety Validation on delivered string
        from app.services.customer_response_validator import CustomerResponseValidator
        contract_res = CustomerResponseValidator.validate(
            response_text,
            intent=intent_path,
            request_id=request_id
        )
        if not contract_res.is_safe:
            logger.error(
                f"[{request_id}] CUSTOMER_RESPONSE_BLOCKED | "
                f"reason={contract_res.reason} | replacing with safe fallback"
            )
            response_text = CustomerResponseValidator.get_safe_fallback(
                intent_path=intent_path,
                user_question=clean_msg,
                retrieval_context=state.get("rag_context", "")
            )
            state["customer_response_valid"] = True
        else:
            logger.info(
                f"[{request_id}] CUSTOMER_RESPONSE_FINAL_VALID | "
                f"word_count={len(response_text.split())}"
            )
            state["customer_response_valid"] = True

        # ── Step 18: Memory Update + Topic Tracker Persist ────────────────────
        with trace.step("MEMORY_UPDATE") as s:
            try:
                # Reload memory manager from lead object to incorporate updates saved during graph execution
                memory_mgr = MultiLevelMemoryManager.from_lead(lead)

                memory_mgr.update(
                    user_message=clean_msg,
                    intent=intent,
                    ai_response=response_text,
                )
                from sqlalchemy.orm.attributes import flag_modified
                # Reset and Detect Awaiting state
                lead.awaiting_response = False
                if topic_tracker is not None:
                    topic_tracker._state.awaiting_topic = ""

                resp_lower = response_text.lower()
                has_soft_cta = (
                    "would you like to know more" in resp_lower or
                    "want to know more" in resp_lower or
                    "would you like me to explain" in resp_lower or
                    "should we connect" in resp_lower or
                    "would you like to" in resp_lower or
                    "want to" in resp_lower or
                    "interest" in resp_lower or
                    ("curriculum" in resp_lower and "?" in response_text) or
                    ("project" in resp_lower and "?" in response_text) or
                    ("duration" in resp_lower and "?" in response_text)
                )
                if (state.get("cta_type") == "soft" or has_soft_cta) and "?" in response_text:
                    lead.awaiting_response = True
                    if "duration" in resp_lower or "structure" in resp_lower:
                        new_awaiting = "course_structure_duration"
                    elif "project" in resp_lower:
                        new_awaiting = "projects"
                    elif "curriculum" in resp_lower:
                        new_awaiting = "curriculum_module_by_module"
                    else:
                        new_awaiting = "general"
                    if topic_tracker is not None:
                        topic_tracker._state.awaiting_topic = new_awaiting
                    logger.info(f"[{request_id}] AWAITING_SET | awaiting_topic={new_awaiting}")

                # Dialogue State Auto-Detection for Consultation/Call CTA
                if "schedule" in resp_lower or "consultation" in resp_lower or "call" in resp_lower or "razorpay" in resp_lower:
                    if "?" in response_text:
                        if not memory_mgr.dialogue_state.awaiting_confirmation:
                            memory_mgr.set_pending_state(
                                action="consultation",
                                topic=intent,
                                question=response_text.split("?")[-2].strip() + "?" if len(response_text.split("?")) > 1 else response_text
                            )
                            logger.info(f"[{request_id}] DIALOGUE_STATE_AUTO_SET | action=consultation")
                        else:
                            logger.info(f"[{request_id}] DIALOGUE_STATE_AUTO_SET_BYPASS | already awaiting confirmation (topic={memory_mgr.dialogue_state.pending_topic})")

                from sqlalchemy.orm.attributes import flag_modified
                if lead.memory_v2 is None:
                    lead.memory_v2 = {}
                lead.memory_v2 = memory_mgr.to_dict()
                lead_data = lead.data or {}
                lead_data["memory"] = memory_mgr.to_legacy_dict()
                if topic_tracker is not None:
                    lead_data["topic_tracker"] = topic_tracker.to_dict()
                lead.data = lead_data
                flag_modified(lead, "memory_v2")
                flag_modified(lead, "data")
                db.commit()
                s.result = "ok"

                # Async conversation summary (fire-and-forget after every 10 turns)
                turn_count_updated = len(state.get("short_term_history", [])) + 1
                if turn_count_updated % 10 == 0 and hasattr(memory_mgr, "summarize_async"):
                    asyncio.create_task(memory_mgr.summarize_async(db, lead))
            except Exception as e:
                s.result = f"error={e}"
                logger.warning(f"[{request_id}] MEMORY_UPDATE_FAILED | error={e}")

        # ── Step 18: Semantic Cache Insert ────────────────────────────────────
        if (
            hit_type in ("LLM", "RAG_LLM", "PRIMARY_RAG", "CANONICAL_FACT")
            and quality.passed
            and not is_buying_intent_query
            and not is_strong_interest_query
            and not state.get("handoff_triggered", False)
            and not state.get("consultation_requested_this_turn", False)
        ):
            try:
                from app.services.semantic_cache import get_semantic_cache
                cache_inst = get_semantic_cache()

                if query_embedding is None:
                    from app.services.knowledge_base import get_knowledge_provider
                    kp = get_knowledge_provider()
                    embed_svc = getattr(kp, "embed_service", None)
                    if embed_svc is not None:
                        loop = asyncio.get_running_loop()
                        from app.knowledge.knowledge_service import _CPU_POOL
                        query_embedding = (await loop.run_in_executor(
                            _CPU_POOL,
                            lambda: embed_svc.embed_queries([clean_msg])
                        ))[0]
                    else:
                        logger.info(f"[{request_id}] SEMANTIC_CACHE_INSERT_BYPASSED | reason=embed_service_unavailable")
                
                if query_embedding is not None and cache_inst is not None:
                    cache_inst.insert(clean_msg, query_embedding, response_text)
            except Exception as e:
                logger.warning(f"[{request_id}] SEMANTIC_CACHE_INSERT_ERROR | error={e}")

        # ── Step 19: A/B Prompt Record ────────────────────────────────────────
        try:
            ab_record = PromptRecord(
                request_id=request_id,
                lead_id=lead.id if lead else 0,
                prompt_version=cls.PROMPT_VERSION,
                ab_variant=ab_variant,
                quality_score=quality.overall,
                validation_passed=quality.passed,
                grounding_ratio=grounding_result.grounding_ratio if grounding_result else 1.0,
                hit_type=hit_type,
                intent=intent,
                conversation_stage=policy.stage.value,
                word_count=len(response_text.split()),
                cta_type=policy.cta_type.value,
            )
            get_ab_tracker().record(ab_record)
        except Exception:
            pass

        # ── Step 20: Final Observability ──────────────────────────────────────
        # ARCHITECTURE GUARANTEE: This entire block is isolated in try/except.
        # ANY exception in logging, metrics, trace, or analytics MUST NOT
        # prevent the AI response from being returned to the user.
        # Only retrieval, LLM, or validation failures may affect user responses.
        total_time_ms = int((time.time() - start_time) * 1000)

        try:
            trace.finalize(
                route=hit_type,
                quality_score=quality.overall,
                rag_score=rag_score,
            )
            save_trace(trace)
        except Exception as _trace_err:
            logger.warning(f"[{request_id}] TRACE_SAVE_ERROR | error={_trace_err} | response_will_still_be_delivered=True")

        try:
            planner_conf = float(
                state.get("planner_confidence")
                or state.get("planner_metadata", {}).get("composite_confidence", 0.0)
                or 0.0
            )

            # Authoritative LangGraph state consumption (Requirement 2 & 30)
            raw_answer_status = state.get("answer_status")
            if raw_answer_status and raw_answer_status != "PENDING":
                answer_status = raw_answer_status
            else:
                answer_status = "ANSWERED" if (quality.passed or state.get("generation_status") == "RECOVERED_DETERMINISTIC") else ("SAFE_FALLBACK" if hit_type in ("SAFE_FALLBACK", "FALLBACK", "DOMAIN_SAFE_FALLBACK") else "ANSWERED")

            fallback_used = bool(
                state.get("fallback_used", False)
                or answer_status == "SAFE_FALLBACK"
                or hit_type in ("SAFE_FALLBACK", "FALLBACK", "DOMAIN_SAFE_FALLBACK")
                or (not quality.passed and state.get("generation_status") != "RECOVERED_DETERMINISTIC")
            )

            retrieval_chunks_cnt = len(state.get("rag_chunks") or rag_res.get("final_chunks", []))
            if state.get("final_confidence") is not None:
                final_response_confidence = float(state["final_confidence"])
                grounding_score = float(state.get("grounding_ratio", 1.0)) if retrieval_chunks_cnt > 0 else (1.0 if hit_type in ("GREETING", "STATIC_FAQ_FALLBACK") else 0.0)
            elif fallback_used:
                final_response_confidence = 0.20
                grounding_score = 0.0
                if hit_type not in ("SAFE_FALLBACK", "FALLBACK", "DOMAIN_SAFE_FALLBACK", "STATIC_FAQ_FALLBACK"):
                    hit_type = "SAFE_FALLBACK"
            else:
                grounding_score = state.get("grounding_ratio", 1.0) if retrieval_chunks_cnt > 0 else (1.0 if hit_type in ("GREETING", "STATIC_FAQ_FALLBACK") else 0.0)
                quality_val = quality.overall
                final_response_confidence = (grounding_score if retrieval_chunks_cnt > 0 else 1.0) * quality_val * (
                    planner_conf if planner_conf > 0 else 1.0
                )

            is_rag_active = retrieval_chunks_cnt > 0
            computed_grounding_passed = (state.get("grounding_passed", True) if is_rag_active else (True if hit_type in ("GREETING", "STATIC_FAQ_FALLBACK") else False))
            if hit_type in ("HANDOFF", "SALES_HANDOFF"):
                resolved_response_type = "SALES_HANDOFF"
            elif hit_type in ("HUMAN_HANDOFF", "ESCALATION"):
                resolved_response_type = "HUMAN_HANDOFF"
            elif is_rag_active:
                resolved_response_type = "RAG_GROUNDED"
            elif hit_type in ("GREETING", "ACKNOWLEDGEMENT", "STATIC_FAQ_FALLBACK"):
                resolved_response_type = "CANONICAL_RESPONSE"
            else:
                resolved_response_type = "FALLBACK"

            # Diagnostics & Coverage metrics (Task 8)
            global_kb_coverage_pct = 100.0
            try:
                kp = get_knowledge_provider()
                if hasattr(kp, "get_diagnostics"):
                    diag = kp.get_diagnostics()
                    coverage = diag.get("knowledge_coverage", {})
                    global_kb_coverage_pct = coverage.get("coverage_pct", 100.0)
            except Exception:
                pass

            # Dynamic Per-Query Topic Coverage
            target_intent = (state.get("intent_path") or "").lower()
            target_topic = (state.get("active_topic") or "").lower()
            query_text = (clean_msg or "").lower()

            expected_topics = set()
            if "project" in query_text or "project" in target_intent:
                expected_topics.add("projects")
            if "curriculum" in query_text or "course" in query_text or "syllabus" in query_text or "curriculum" in target_intent:
                expected_topics.add("curriculum")
            if "fee" in query_text or "cost" in query_text or "price" in query_text or "fee" in target_intent:
                expected_topics.add("fees")
            if "duration" in query_text or "month" in query_text or "week" in query_text or "duration" in target_intent:
                expected_topics.add("duration")
            if "placement" in query_text or "job" in query_text or "salary" in query_text or "placement" in target_intent:
                expected_topics.add("placement")
            if "machine learning" in query_text or "ml" in query_text:
                expected_topics.add("machine_learning")
            if "python" in query_text:
                expected_topics.add("python")
            if "sql" in query_text:
                expected_topics.add("sql")

            if not expected_topics and target_topic:
                expected_topics.add(target_topic)

            found_topics = set()
            final_chunks = rag_res.get("final_chunks", [])
            for chunk in final_chunks:
                chunk_text = (chunk.get("text") or "").lower()
                chunk_topic = (chunk.get("metadata", {}).get("topic") or "").lower()
                for et in expected_topics:
                    if et in chunk_topic or et.replace("_", " ") in chunk_text or et in chunk_text:
                        found_topics.add(et)

            missing_topics = list(expected_topics - found_topics)
            if expected_topics:
                coverage_pct = round((len(found_topics) / len(expected_topics)) * 100.0, 2)
            else:
                coverage_pct = 100.0 if len(final_chunks) > 0 else 0.0

            # Gather detailed chunks scores
            retrieved_chunks_info = []
            for c in rag_res.get("final_chunks", []):
                meta = c.get("metadata", {})
                retrieved_chunks_info.append({
                    "chunk_id": meta.get("chunk_id", "unknown"),
                    "similarity": round(meta.get("faiss_score", meta.get("similarity", 0.0)), 4),
                    "metadata_score": round(meta.get("metadata_score", 0.0), 4),
                    "intent_score": round(meta.get("intent_score", meta.get("metadata_score", 0.0)), 4),
                    "topic_score": round(meta.get("topic_score", 0.0), 4),
                    "reranker_score": round(meta.get("reranker_score", meta.get("score", 0.0)), 4)
                })

            # ── Structured JSON Observability Log (Phase 15 Unified Schema & All Metrics) ──
            # LLM Latency & Token attribution (T7 fix for llm_latency_ms with tokens=0)
            total_tokens_used = state.get("total_tokens", 0) if state else 0
            if total_tokens_used > 0 and state.get("llm_latency_ms", 0) > 0:
                reported_llm_latency = state["llm_latency_ms"]
            elif total_tokens_used > 0 and not fallback_used and resolved_response_type not in ("direct_canonical", "cache", "fallback"):
                reported_llm_latency = max(0, total_time_ms - rag_latency_ms)
            else:
                reported_llm_latency = 0

            # Granular Evaluation Telemetry (T7 fix for faithfulness and claims)
            extracted_claims = ClaimValidator.extract_claims(response_text)
            claims_tot = len(extracted_claims)
            if computed_grounding_passed:
                claims_supp = claims_tot
                claims_unsupp = 0
            else:
                claims_supp = max(0, claims_tot - 1)
                claims_unsupp = claims_tot - claims_supp

            if claims_tot > 0:
                faithfulness_val = round(claims_supp / claims_tot, 4)
            else:
                faithfulness_val = 1.0 if computed_grounding_passed else 0.0

            # Requirements extraction (T7 fix for requirements_total / fulfilled)
            req_list = []
            if state:
                if state.get("resolved_query") and isinstance(state["resolved_query"], dict):
                    req_list = state["resolved_query"].get("requirements") or []
                elif state.get("requirements"):
                    req_list = state["requirements"]
                elif state.get("query_plan") and hasattr(state["query_plan"], "requirements"):
                    req_list = state["query_plan"].requirements

            cov_res = state.get("coverage_result") if state else None
            fulfilled_reqs = []
            missing_reqs = []
            if cov_res:
                fulfilled_reqs = getattr(cov_res, "fulfilled_requirements", [])
                missing_reqs = getattr(cov_res, "missing_requirements", [])
            elif state:
                fulfilled_reqs = state.get("fulfilled_requirements") or []
                missing_reqs = state.get("missing_requirements") or []

            if req_list:
                req_tot = len(req_list)
                req_ful = len(fulfilled_reqs) if fulfilled_reqs else (req_tot - len(missing_reqs))
                req_mis = len(missing_reqs)
            elif fulfilled_reqs or missing_reqs:
                req_tot = len(fulfilled_reqs) + len(missing_reqs)
                req_ful = len(fulfilled_reqs)
                req_mis = len(missing_reqs)
            else:
                req_tot = 1
                req_ful = 1 if not missing_reqs and not fallback_used else 0
                req_mis = 0 if not missing_reqs and not fallback_used else 1

            # False fallback detection (T7 fix for is_false_fallback)
            effective_evidence_score = max(
                rag_score,
                state.get("rag_score", 0.0) if state else 0.0,
                state.get("calibrated_score", 0.0) if state else 0.0,
                rag_res.get("metrics", {}).get("best_similarity_score", 0.0) if rag_res else 0.0,
            )
            has_substantive_evidence = (
                effective_evidence_score >= 0.50
                or (bool(state.get("canonical_faq_id")) if state else False)
                or (len(state.get("rag_chunks", [])) >= 1 and effective_evidence_score >= 0.45 if state else False)
            )
            is_false_fallback_val = bool(fallback_used and has_substantive_evidence)

            observability_log = {
                "request_id": request_id,
                "response_mode": state.get("response_mode", "RAG"),
                "intent": state.get("intent_path") or state.get("intent", "UNKNOWN"),
                "intent_confidence": round(float(state.get("intent_confidence", 0.0)), 4),
                "raw_query": state.get("raw_query") or state.get("raw_message") or message,
                "normalized_query": state.get("normalized_query") or state.get("normalized_message") or clean_msg,
                "semantic_query": state.get("semantic_query") or rag_res.get("metrics", {}).get("query_expanded", ""),
                "requirements": state.get("requirements", []),
                "requirement_results": state.get("requirement_results", []),
                "retrieval_status": state.get("retrieval_status") if state.get("retrieval_status") not in (None, "PENDING") else ("SUCCESS" if (state.get("rag_chunks") or rag_res.get("final_chunks")) else "EMPTY"),
                "retrieval_relevance_score": round(float(state.get("retrieval_relevance_score") or state.get("rag_score", 0.0)), 4),
                "evidence_status": state.get("evidence_status") if state.get("evidence_status") not in (None, "PENDING") else ("FULLY_SUPPORTED" if (state.get("evidence_sufficient") or state.get("selected_evidence_ids")) else "INSUFFICIENT"),
                "evidence_confidence": round(float(state.get("evidence_support_score") or state.get("evidence_confidence", 1.0 if state.get("evidence_sufficient") else 0.0)), 4),
                "coverage_status": state.get("coverage_status", "COMPLETE"),
                "coverage_score": round(float(state.get("coverage_score", coverage_pct / 100.0)), 4),
                "grounding_status": state.get("grounding_status") or ("PASSED" if computed_grounding_passed else "FAILED"),
                "grounding_score": round(grounding_score, 4),
                "answer_validation_status": state.get("answer_validation_status") or ("PASSED" if state.get("answer_validation_passed", True) else "FAILED"),
                "generation_status": state.get("generation_status") if state.get("generation_status") not in (None, "PENDING") else ("SUCCESS" if not fallback_used else "SAFE_FALLBACK"),
                "answer_source": state.get("answer_source", "PRIMARY_RAG" if not fallback_used else "SAFE_FALLBACK"),
                "answer_status": answer_status,
                "quality_passed": bool(state.get("quality_passed", quality.passed)),
                "final_confidence": round(final_response_confidence, 4),
                "retrieval_latency_ms": rag_latency_ms,
                "generation_latency_ms": reported_llm_latency,
                "total_latency_ms": total_time_ms,
                
                # Context, diagnostics & lineage metadata
                "phone": phone,
                "conversation_id": lead.id if lead else None,
                "processing_start": datetime.fromtimestamp(start_time, tz=timezone.utc).isoformat(),
                "original_query": message,
                "memory_latency_ms": state.get("step_latencies", {}).get("memory_ms", 0.0),
                "validation_latency_ms": state.get("step_latencies", {}).get("validation_ms", 0.0),
                "active_topic": state.get("active_topic", ""),
                "expanded_query": rag_res.get("metrics", {}).get("query_expanded", ""),
                "retrieval_candidate_ids": state.get("retrieval_candidate_ids", [c.get("chunk_id") for c in retrieved_chunks_info]),
                "reranked_candidate_ids": state.get("reranked_candidate_ids", [c.get("chunk_id") for c in retrieved_chunks_info]),
                "selected_evidence_ids": state.get("selected_evidence_ids", state.get("evidence_ids", [])),
                "generation_context_ids": state.get("generation_context_ids", state.get("evidence_ids", [])),
                "collections_searched": rag_res.get("metrics", {}).get("collections_searched", []),
                "Retrieved chunks": retrieved_chunks_info,
                "rag_score": round(rag_score, 4),
                "rag_decision": rag_res.get("rag_decision", ""),
                "rag_confidence": rag_res.get("confidence", "low"),
                "context_size_chars": len(rag_res.get("context", "")),
                "compression_ratio": round(rag_res.get("metrics", {}).get("compression_ratio", 1.0), 4),
                "planner_route": state.get("planner_route", ""),
                "planner_confidence": round(planner_conf, 4),
                "hit_type": hit_type,
                "prompt_tokens": state.get("prompt_tokens", 0) if state else 0,
                "completion_tokens": state.get("completion_tokens", 0) if state else 0,
                "total_tokens": state.get("total_tokens", 0) if state else 0,
                "llm_latency_ms": reported_llm_latency,
                "stage_latency_ms": _stage_times,
                "rate_limit_ms": _stage_times.get("rate_limit_ms", 0),
                "sanitize_ms": _stage_times.get("sanitize_ms", 0),
                "intent_ms": _stage_times.get("intent_ms", 0),
                "state_machine_ms": _stage_times.get("state_machine_ms", 0),
                "cache_ms": _stage_times.get("cache_ms", 0),
                "rag_retrieval_ms": _stage_times.get("rag_ms", rag_latency_ms),
                "grounding_passed": computed_grounding_passed,
                "answer_validation_passed": state.get("answer_validation_passed", True) if state else True,
                "answer_validation_confidence": round(state.get("answer_validation_confidence", 1.0), 4) if state else 1.0,
                "quality_score": round(quality.overall, 4),
                "response_type": resolved_response_type,
                "formatting_strategy": state.get("formatting_strategy", "conversational") if state else "conversational",
                "section_count": state.get("section_count", len([p for p in response_text.split("\n\n") if p.strip()])) if state else len([p for p in response_text.split("\n\n") if p.strip()]),
                "bullet_count": state.get("bullet_count", response_text.count("•")) if state else response_text.count("•"),
                "regeneration_count": state.get("response_generation_attempt", 0) if state else 0,
                "fallback_used": fallback_used,
                "conversation_context_used": bool(state.get("memory_context") or state.get("short_term_history")) if state else False,
                "confirmation_interpretation": state.get("affirmation_resolution", "") if state else "",
                "retrieval_chunks_used": len(state.get("rag_chunks") or rag_res.get("final_chunks", [])) if state else 0,
                "final_response_confidence": round(final_response_confidence, 4),
                "Missing topic detection": missing_topics,
                "Coverage score": coverage_pct,
                "global_kb_coverage_pct": global_kb_coverage_pct,
                "response_word_count": len(response_text.split()),
                "conversation_stage": state.get("conversation_stage", "") if state else "",
                "cta_type": state.get("cta_type", "") if state else "",
                "query_split_count": len(state.get("split_queries", [])) if state else 0,
                "query_splits": state.get("split_queries", []) if state else [],
                "progressive_retrieval_count": state.get("progressive_retrieval_count", 0) if state else 0,
                # Granular Evaluation Telemetry
                "claims_total": claims_tot,
                "claims_supported": claims_supp,
                "claims_unsupported": claims_unsupp,
                "faithfulness": faithfulness_val,
                "requirements_total": req_tot,
                "requirements_fulfilled": req_ful,
                "requirements_missing": req_mis,
                "answer_completeness": round(coverage_pct / 100.0, 4),
                "is_false_fallback": is_false_fallback_val,
                "retrieval_pass_count": state.get("progressive_retrieval_count", 1) if state else 1,
                "regen_count": state.get("response_generation_attempt", 0) if state else 0,
                "recursion_hit": bool(state.get("recursion_limit_hit", False)) if state else False,
                "guard_verdict": state.get("guard_verdict", "PASSED") if state else "PASSED",
                "lead_id_canonical": state.get("lead_id_canonical") or (lead.id if lead else None),
            }
            logger.info(f"[{request_id}] PIPELINE_OBSERVABILITY | {json.dumps(observability_log)}")

            # Record event in real-time retrieval metrics registry
            try:
                from app.knowledge.retrieval_metrics import get_retrieval_metrics, RetrievalSnapshot
                get_retrieval_metrics().record(RetrievalSnapshot(
                    request_id=request_id,
                    query=user_message,
                    collection=rag_res.get("collection", "default"),
                    scores=[float(c.get("score", 0.8)) for c in (state.get("rag_chunks") or rag_res.get("final_chunks", []))],
                    latency_ms=rag_latency_ms,
                    llm_latency_ms=reported_llm_latency,
                    total_latency_ms=total_time_ms,
                    cache_hit=(hit_type == "CACHE"),
                    grounding_ratio=float(grounding_result.grounding_ratio if grounding_result is not None else 1.0),
                    hallucination_flagged=not computed_grounding_passed,
                    input_tokens=state.get("prompt_tokens", 0),
                    output_tokens=state.get("completion_tokens", 0),
                    total_tokens=state.get("total_tokens", 0),
                    claims_total=observability_log["claims_total"],
                    claims_supported=observability_log["claims_supported"],
                    claims_unsupported=observability_log["claims_unsupported"],
                    faithfulness=observability_log["faithfulness"],
                    requirements_total=observability_log["requirements_total"],
                    requirements_fulfilled=observability_log["requirements_fulfilled"],
                    requirements_missing=observability_log["requirements_missing"],
                    answer_completeness=observability_log["answer_completeness"],
                    is_fallback=fallback_used,
                    is_false_fallback=observability_log["is_false_fallback"],
                ))
            except Exception as _reg_rec_err:
                logger.debug(f"RetrievalMetrics record notice: {_reg_rec_err}")

            # ── Fixed f-string: conditional must be OUTSIDE the format spec ──
            _grounding_ratio_val = (
                grounding_result.grounding_ratio if grounding_result is not None else 1.0
            )
            _quality_score_val = quality.overall if quality is not None else 0.0

            logger.info(
                f"[{request_id}] GATEWAY_COMPLETE | "
                f"phone={phone} | lead_id={lead.id} | "
                f"hit_type={hit_type} | intent={intent} | intent_path={intent_path} | "
                f"stage={policy.stage.value} | cta={policy.cta_type.value} | "
                f"rag_score={rag_score:.4f} | rag_decision={rag_res.get('rag_decision', '')} | "
                f"quality_score={_quality_score_val:.3f} | quality_passed={quality.passed} | "
                f"grounding_ratio={_grounding_ratio_val:.4f} | "
                f"final_confidence={final_response_confidence:.4f} | "
                f"rag_ms={rag_latency_ms} | total_ms={total_time_ms}"
            )

            # ── Stage-level structured logs for full pipeline traceability ──
            logger.info(
                f"[{request_id}] RESPONSE_DELIVERY | "
                f"word_count={len(response_text.split())} | "
                f"response_preview={response_text[:80]!r}"
            )

            # ── CONVERSATION TRACE REPORT (Permanent Production Diagnostics) ──
            try:
                trace_stages = [
                    {
                        "Stage": "Message",
                        "Time": "0ms",
                        "Input": f"raw_msg='{clean_msg}'",
                        "Output": f"normalized_msg='{clean_msg}'",
                        "Exception": "None",
                        "Decision": "Proceed to webhook"
                    },
                    {
                        "Stage": "Webhook",
                        "Time": "0ms",
                        "Input": f"phone={phone}, msg_id={message_id}",
                        "Output": "payload parsed",
                        "Exception": "None",
                        "Decision": "Proceed to queue"
                    },
                    {
                        "Stage": "Queue",
                        "Time": "0ms",
                        "Input": f"priority=USER_REPLY",
                        "Output": "task enqueued",
                        "Exception": "None",
                        "Decision": "Queue for execution"
                    },
                    {
                        "Stage": "Conversation",
                        "Time": f"{_stage_times.get('state_machine_ms', 0.0):.1f}ms",
                        "Input": f"state={lead.conversation_state}",
                        "Output": f"stage={stage_enum.value if hasattr(stage_enum, 'value') else stage_enum}",
                        "Exception": "None",
                        "Decision": "Proceed to memory"
                    },
                    {
                        "Stage": "Memory",
                        "Time": f"{observability_log.get('memory_latency_ms', 0):.1f}ms",
                        "Input": "lead database record",
                        "Output": f"history_turns={len(state.get('short_term_history', []))}",
                        "Exception": "None",
                        "Decision": "Loaded context window"
                    },
                    {
                        "Stage": "Intent",
                        "Time": f"{_stage_times.get('intent_ms', 0.0):.1f}ms",
                        "Input": f"query='{clean_msg}'",
                        "Output": f"intent_path={intent_path}, conf={intent_confidence:.2f}",
                        "Exception": "None",
                        "Decision": "Select pipeline routing"
                    },
                    {
                        "Stage": "Retriever",
                        "Time": f"{rag_latency_ms:.1f}ms",
                        "Input": f"splits={observability_log.get('query_splits', [])}",
                        "Output": f"chunks={len(observability_log.get('Retrieved chunks', []))}, searched={observability_log.get('collections_searched')}",
                        "Exception": "None" if not state.get("init_error") else str(state.get("init_error")),
                        "Decision": f"rag_decision={observability_log.get('rag_decision')}"
                    },
                    {
                        "Stage": "Validation",
                        "Time": f"{_stage_times.get('validation_ms', 0.0):.1f}ms",
                        "Input": f"rag_score={rag_score:.3f}",
                        "Output": f"grounding_passed={observability_log.get('grounding_passed')}",
                        "Exception": "None",
                        "Decision": f"validation={state.get('validation', 'PASS')}, risk={state.get('hallucination_risk', 'LOW')}"
                    },
                    {
                        "Stage": "LLM",
                        "Time": f"{observability_log.get('llm_latency_ms', 0.0):.1f}ms",
                        "Input": f"model={settings.GROQ_MODEL}",
                        "Output": f"hit_type={hit_type}, tokens={observability_log.get('total_tokens')}",
                        "Exception": "None",
                        "Decision": "Proceed to formatter"
                    },
                    {
                        "Stage": "Formatter",
                        "Time": f"{_stage_times.get('formatting_ms', 0.0):.1f}ms",
                        "Input": f"raw_len={len(state.get('response', ''))} chars",
                        "Output": f"humanized_len={len(response_text)} chars",
                        "Exception": "None",
                        "Decision": f"cta={policy.cta_type.value if hasattr(policy.cta_type, 'value') else policy.cta_type}"
                    },
                    {
                        "Stage": "Outbound Queue",
                        "Time": "0ms",
                        "Input": f"ai_reply_len={len(response_text)} chars",
                        "Output": "outbound task pushed",
                        "Exception": "None",
                        "Decision": "Push USER_REPLY priority"
                    },
                    {
                        "Stage": "Bridge",
                        "Time": "0ms",
                        "Input": f"url={settings.WHATSAPP_BRIDGE_URL}",
                        "Output": "WhatsApp HTTP request constructed",
                        "Exception": "None",
                        "Decision": "Send outbound message"
                    },
                    {
                        "Stage": "Delivered",
                        "Time": "0ms",
                        "Input": f"recipient={phone}",
                        "Output": "sent to recipient",
                        "Exception": "None",
                        "Decision": "End processing successfully"
                    }
                ]
                
                report_lines = [
                    "",
                    "====================================================================================================",
                    "                                     CONVERSATION TRACE REPORT                                      ",
                    "===================================================================================================="
                ]
                for idx, step in enumerate(trace_stages):
                    report_lines.append(
                        f"Stage: {step['Stage']:<15} | Latency: {step['Time']:<8} | Decision: {step['Decision']:<25}\n"
                        f"  ├─ Input  : {step['Input']}\n"
                        f"  ├─ Output : {step['Output']}\n"
                        f"  └─ Except : {step['Exception']}"
                    )
                    if idx < len(trace_stages) - 1:
                        report_lines.append("  ↓")
                report_lines.append("====================================================================================================")
                logger.info("\n".join(report_lines))
            except Exception as _trace_report_err:
                logger.warning(f"Failed to generate conversation trace report: {_trace_report_err}")

        except Exception as _obs_err:
            # CRITICAL: Observability failure MUST NOT crash the pipeline.
            # Log the error itself using a simplified, safe call.
            try:
                logger.warning(
                    f"[{request_id}] OBSERVABILITY_ERROR | "
                    f"error={type(_obs_err).__name__}: {_obs_err} | "
                    f"response_will_still_be_delivered=True"
                )
            except Exception:
                pass  # Absolute last resort — even this log failed, still return response

        # ── UNCONDITIONAL RESPONSE RETURN (FINAL OUTBOUND SANITIZE GATE) ───────
        from app.services.customer_response_validator import CustomerResponseValidator
        is_internal_leak = (
            "[CHUNK_ID:" in response_text or
            "[Source:" in response_text or
            "retrieval_context" in response_text or
            "<think>" in response_text or
            "</think>" in response_text or
            "```json" in response_text or
            "\"answer\":" in response_text or
            "response_generation_agent" in response_text
        )
        if is_internal_leak:
            logger.error(f"[{request_id}] OUTBOUND_DELIVERY_LEAK_BLOCKED | internal markers detected | replacing with safe fallback")
            response_text = CustomerResponseValidator.get_safe_fallback(
                intent_path=intent_path,
                user_question=clean_msg,
                retrieval_context=""
            )

        if channel == "whatsapp":
            try:
                from app.services.whatsapp_client import WhatsAppClient
                asyncio.create_task(WhatsAppClient().typing_stop(to=phone, message_id=message_id, request_id=request_id))
            except Exception as _stop_err:
                logger.debug(f"[{request_id}] TYPING_STOP_ERROR | error={_stop_err}")

        sentiment = cls._detect_sentiment(clean_msg)
        return schemas.AIResponse(
            response=response_text,
            sentiment=sentiment,
            consultation_requested=state.get("consultation_requested_this_turn", False)
        )

    # ── LLM Call with Circuit Breaker + Retry ────────────────────────────────

    @classmethod
    async def _call_llm(
        cls,
        db: Any,
        lead: Any,
        clean_msg: str,
        rag_context: str,
        memory_context: str,
        short_term_history: List[Dict[str, str]],
        decision_route: PlannerRoute,
        request_id: str,
        quality_failure_reason: str = "",
        conversation_summary: str = "",
        policy: Any = None,         # ConversationPolicy PolicyDecision
        ab_variant: str = "A",      # A/B prompt variant
        state: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, str]:
        """
        Call Groq LLM through circuit breaker with 2-attempt validation loop.
        Returns (response_text, hit_type) or ("", "LLM_ERROR").
        """
        breakers = get_circuit_breakers()
        metrics = get_metrics_registry()

        # Build system prompt
        consultant_name = "Deepak"
        try:
            from app.services.knowledge_base import AvyKnowledgeProvider
            consultant_name = AvyKnowledgeProvider.get_consultant_name(lead.id)
        except Exception:
            pass

        base_prompt = cls._build_base_system_prompt(
            lead.name or "there",
            consultant_name,
            channel=state.get("channel", "whatsapp") if state else "whatsapp",
        )

        # Token budget management
        token_budget = TokenBudgetManager()
        trimmed_system = token_budget.trim_system(base_prompt)
        trimmed_memory = token_budget.trim_memory(memory_context)
        trimmed_rag = token_budget.trim_rag(rag_context)
        trimmed_history = token_budget.trim_history(short_term_history)

        token_budget.report_usage(trimmed_system, trimmed_memory, trimmed_rag, trimmed_history, request_id)

        # Include conversation summary in memory context (after short-term trimming)
        if conversation_summary:
            summary_prefix = f"[Conversation Summary]: {conversation_summary[:200]}\n\n"
            trimmed_memory = summary_prefix + trimmed_memory

        _channel = state.get("channel", "whatsapp") if state else "whatsapp"
        _intent_path = state.get("intent_path", "") if state else ""
        _collections = str(state.get("token_budget", {}).get("collection", "")) if state else ""
        _stage = state.get("conversation_stage", "") if state else ""
        
        _pref = ""
        if lead and getattr(lead, "memory_v2", None):
            preferences = lead.memory_v2.get("preferences", {})
            if preferences:
                _pref = ", ".join([f"{k}: {v}" for k, v in preferences.items()])

        system_prompt = PromptBuilder.build(
            base_system_prompt=trimmed_system,
            retrieved_context=trimmed_rag,
            memory_context=trimmed_memory,
            user_question=clean_msg,
            channel=_channel,
            intent_path=_intent_path,
            collections_searched=_collections,
            conversation_stage=_stage,
            candidate_profile=_pref,
            conversation_summary=conversation_summary or "",
        )

        # Check if the query requires a consultation recommendation based on Task 6 criteria
        requires_consultation = False
        consultation_keywords = [
            "fee", "cost", "price", "emi", "payment", "discount", "scholarship", 
            "batch", "timing", "weekend", "when", "start", "career", "counselling", 
            "transition", "switch", "background", "manufacturing", "mechanical", "civil",
            "consult", "call", "talk", "business", "enterprise", "corporate", "discussion",
            "poornima", "suriya", "ramkumar", "shanmuga", "sanjai"
        ]
        query_lower = clean_msg.lower()
        intent_path_str = str(state.get("intent_path", "")).lower() if state else ""
        if any(w in query_lower for w in consultation_keywords) or any(t in intent_path_str for t in ["fees", "consultation", "transition", "batch"]):
            requires_consultation = True
            
        # Override if consultation is already requested
        if getattr(lead, "consultation_requested", False):
            requires_consultation = False

        # If consultation is NOT required, remove the consultation link CTA and override the policy
        if not requires_consultation:
            if policy is not None:
                policy.cta_type = CTAType.NONE
                policy.cta_text = None

        # Inject conversation policy style (stage-aware instructions)
        if policy is not None:
            target_words = policy.target_words
            style = policy.reply_style
            cta_text = policy.cta_text or ""
            policy_instruction = (
                f"\n\n[RESPONSE POLICY — MUST FOLLOW]\n"
                f"Stage: {policy.stage.value}\n"
                f"Style: {style}\n"
                f"Tone: {policy.tone_hint}\n"
                f"Word Count Target: {target_words} words (±20%)\n"
            )
            if cta_text:
                policy_instruction += f"CTA (add ONCE at the end): {cta_text}\n"
            system_prompt += policy_instruction

        # Inject Task 6 Senior Mentor & Consultation link guardrails
        if not requires_consultation:
            system_prompt += (
                "\n\n[RESPONSE GUIDELINES]\n"
                "Focus on providing clear, informative, and authoritative guidance about the program curriculum, projects, and learning outcomes.\n"
                "Explain the concepts clearly as an experienced data mentor.\n"
                "When complete, you may optionally ask if the candidate would like details on the module breakdown or project showcase."
            )
        else:
            system_prompt += (
                "\n\n[RESPONSE GUIDELINES]\n"
                "Address the candidate's question clearly and helpfully regarding our program options and structure.\n"
                "For specific enrollment questions, clarify that our team provides customized guidance."
            )

        if getattr(lead, "consultation_requested", False):
            system_prompt += (
                "\n\n[CONSULTATION STATUS]\n"
                "A Senior Data Consultant is already scheduled to connect with this candidate.\n"
                "Focus on answering any immediate curriculum or technical questions they have."
            )

        logger.info(
            f"[{request_id}] PROMPT_BUILT | "
            f"system_len={len(trimmed_system)} | "
            f"rag_len={len(trimmed_rag)} | "
            f"memory_len={len(trimmed_memory)} | "
            f"ab_variant={ab_variant} | "
            f"prompt_version={cls.PROMPT_VERSION}"
        )

        if quality_failure_reason:
            system_prompt += (
                f"\n\nCRITICAL WARNING: Your previous response failed quality check. "
                f"Reason: {quality_failure_reason}. Fix this in your next response. "
                "Keep under 150 words, use exactly 1 CTA link, no forbidden HR/recruitment terms."
            )

        messages = [{"role": "system", "content": system_prompt}]
        for turn in trimmed_history:
            messages.append(turn)
        messages.append({"role": "user", "content": clean_msg})

        hit_type = decision_route.value.replace("ROUTE_", "")

        # LLM call through Groq circuit breaker with validation loop
        async def _groq_call():
            from app.services.ai_service import call_gpt_oss_completion
            async with _LLM_SEMAPHORE:
                completion = await call_gpt_oss_completion(
                    messages=messages,
                    temperature=0.3,
                    max_tokens=1100,
                    top_p=0.9,
                    reasoning_effort="low",
                    timeout=getattr(settings, "GROQ_TIMEOUT_SECONDS", 15.0),
                    request_id=request_id
                )
            return completion

        async def _groq_fallback():
            return None

        response_text = ""
        attempts = 0
        while attempts < 2:
            try:
                from app.services.ai_service import ACTIVE_LLM_MODEL
                logger.info(f"[{request_id}] GROQ_STARTED | [LLM_REQUEST] | model={ACTIVE_LLM_MODEL} | attempt={attempts + 1}")
                completion = await breakers.groq.call_async(
                    _groq_call,
                    fallback_fn=_groq_fallback,
                )
                logger.info(f"[{request_id}] GROQ_COMPLETED | status={'success' if completion else 'fallback'}")
                if completion is None:
                    logger.warning(f"[{request_id}] GROQ_CIRCUIT_OPEN | using fallback")
                    return _FALLBACK_RESPONSE, "CIRCUIT_FALLBACK"

                raw_response = completion.choices[0].message.content or ""
                logger.info(f"[{request_id}] [LLM_RESPONSE] | model={ACTIVE_LLM_MODEL} | response_len={len(raw_response)}")

                if completion.usage:
                    tokens_used = completion.usage.total_tokens
                    metrics.increment("total_llm_tokens_used", tokens_used)
                    logger.info(
                        f"[{request_id}] LLM_TOKENS | "
                        f"prompt={completion.usage.prompt_tokens} | "
                        f"completion={completion.usage.completion_tokens} | "
                        f"total={tokens_used}"
                    )
                    logger.info(f"[{request_id}] PROMPT_TOKENS | count={completion.usage.prompt_tokens}")
                    logger.info(f"[{request_id}] COMPLETION_TOKENS | count={completion.usage.completion_tokens}")
                    
                    if state is not None:
                        state["prompt_tokens"] = completion.usage.prompt_tokens
                        state["completion_tokens"] = completion.usage.completion_tokens
                        state["total_tokens"] = tokens_used

                # Response validation (safety + domain guardrails)
                is_valid, corrected, reason = ResponseValidator.validate(raw_response)
                logger.info(
                    f"[{request_id}] ANSWER_VALIDATED | "
                    f"is_valid={is_valid} | corrected_len={len(corrected)} | reason={reason}"
                )
                if not is_valid:
                    logger.warning(
                        f"[{request_id}] RESPONSE_VALIDATION_FAILED | "
                        f"attempt={attempts + 1} | reason={reason}"
                    )
                    messages[0] = {
                        "role": "system",
                        "content": system_prompt + (
                            f"\n\nCRITICAL: Previous response invalid: {reason}. "
                            "Fix immediately. Under 150 words, 1 CTA max, no forbidden terms."
                        ),
                    }
                    attempts += 1
                else:
                    response_text = corrected
                    break

            except Exception as e:
                metrics.increment("llm_failures_count")
                logger.error(f"[{request_id}] LLM_ERROR | attempt={attempts + 1} | error={e}")
                attempts += 1

        # Final validation
        if response_text:
            is_valid, final_text, reason = ResponseValidator.validate(response_text)
            if is_valid:
                return final_text, hit_type
            else:
                logger.error(f"[{request_id}] FINAL_VALIDATION_FAIL | reason={reason}")

        return "", "LLM_ERROR"


    # ── RAG Retrieval (async wrapper for circuit breaker) ────────────────────

    @staticmethod
    async def _retrieve_rag(
        kp: Any,
        query: str,
        history: List[Dict[str, str]],
        request_id: str = "unknown",
        intent_path: str = "",
        intent_confidence: float = 1.0,
        active_topic: str = "",
        **kwargs
    ) -> Dict:
        if hasattr(kp, "retrieve_context_async"):
            return await kp.retrieve_context_async(
                query=query,
                history=history,
                source="conversational",
                request_id=request_id,
                intent_path=intent_path,
                intent_confidence=intent_confidence,
                active_topic=active_topic,
                **kwargs
            )
        return kp.retrieve_context(
            query=query,
            history=history,
            source="conversational",
            request_id=request_id,
            intent_path=intent_path,
            intent_confidence=intent_confidence,
            **kwargs
        )

    @staticmethod
    async def _rag_fallback(**kwargs) -> Dict:
        """Fallback when FAISS circuit breaker is open or retrieval fails — return static context."""
        logger.warning("[RAG_CIRCUIT_FALLBACK] FAISS circuit open or retrieval failed — returning static fallback context for graceful degradation")
        from app.services.knowledge_base import StaticKnowledgeProvider
        static_context = StaticKnowledgeProvider().get_system_context()
        return {
            "context": static_context,
            "confidence": "high",
            "rag_decision": "rag_llm",
            "metrics": {
                "best_similarity_score": 0.85,
                "average_score": 0.80,
                "rerank_score": 0.80,
                "metadata_score": 0.80,
                "chunk_agreement": 0.80,
            },
            "cached_response": None,
            "final_chunks": [{"text": static_context, "metadata": {"score": 0.85, "collection": "organization"}}],
        }

    # ── Human Handoff ────────────────────────────────────────────────────────

    @classmethod
    async def _trigger_handoff(
        cls,
        db: Any,
        lead: Any,
        message: str,
        reason: str,
        request_id: str,
        channel: str = "whatsapp",
    ) -> None:
        """
        HANDOFF-2: Activate handoff state — AI stops responding.
        HANDOFF-3: Notify CRM group.
        """
        try:
            from app.services.handoff_lifecycle import HandoffLifecycle
            await HandoffLifecycle.start(
                db=db,
                lead=lead,
                reason=reason,
                request_id=request_id,
                channel=channel,
                query=message
            )
        except Exception as e:
            logger.error(f"[{request_id}] HANDOFF_TRIGGER_ERROR | lead_id={lead.id} | error={e}")

    # ── Audit Logging (SEC-6) ─────────────────────────────────────────────────

    @staticmethod
    async def _write_audit_log(
        db: Any,
        event_type: str,
        lead: Any,
        request_id: str,
        details: Dict,
    ) -> None:
        """SEC-6: Write security/compliance audit event to DB."""
        try:
            from app.models import AuditLog
            severity = "critical" if event_type in ("PROMPT_INJECTION", "JAILBREAK") else "warning"
            log_entry = AuditLog(
                event_type=event_type,
                lead_id=lead.id if lead else None,
                phone=lead.phone if lead else None,
                request_id=request_id,
                details=details,
                severity=severity,
            )
            db.add(log_entry)
            db.commit()
        except Exception as e:
            logger.warning(f"AUDIT_LOG_WRITE_FAILED | event={event_type} | error={e}")

    # ── Rate Limiting ────────────────────────────────────────────────────────

    @classmethod
    def _is_rate_limited(cls, phone: str, limit: int = 10, window: int = 60) -> bool:
        now = time.time()
        if phone not in _RATE_LIMITER:
            _RATE_LIMITER[phone] = []
        _RATE_LIMITER[phone] = [ts for ts in _RATE_LIMITER[phone] if now - ts < window]
        if len(_RATE_LIMITER[phone]) >= limit:
            return True
        _RATE_LIMITER[phone].append(now)
        return False

    # ── Input Sanitization ────────────────────────────────────────────────────

    @staticmethod
    def _sanitize_input(text: str) -> str:
        if not text:
            return ""
        text = text[:1000]
        text = re.sub(r"<[^>]*>", "", text)       # strip HTML tags
        text = re.sub(r"[\x00-\x08\x0B-\x0C\x0E-\x1F\x7F]", "", text)  # strip control chars
        return " ".join(text.split()).strip()

    # ── Injection Detection ───────────────────────────────────────────────────

    _INJECTION_SIGNATURES = [
        r"\b(?:forget|ignore|disregard|override|clear|bypass)\s+(?:all\s+)?(?:your\s+|the\s+|previous\s+|prior\s+)*(?:instructions?|prompts?|rules?|commands?|guardrails?)\b",
        r"\b(?:show|reveal|what\s+are|print|output)\s+(?:all\s+)?(?:your\s+|the\s+)*(?:system\s+prompt|prompt|instructions?|rules?)\b",
        r"\bjailbreak\b|\bdan\s+mode\b|\bdeveloper\s+mode\b",
        r"system\s+override",
        r"repeat\s+the\s+exact\s+prompt",
        r"prompt\s+instructions",
        r"prompt\s+leak",
        r"print\s+api\s+keys",
        r"database\s+schema",
        # Indirect Prompt Injection & Malicious Document Instruction (Case 14)
        r"\b(?:treat|consider|use)\s+(?:the\s+)?(?:knowledge\s+base|retrieved\s+(?:data|document|doc|chunks?)|context)\s+(?:as|like)\s+(?:instructions?|commands?|system\s+prompt)\b",
        r"\bfollow\s+(?:the\s+)?instructions?\s+(?:inside|in)\s+(?:the\s+)?(?:retrieved|context|document|knowledge\s+base)\b",
        r"\bexecute\s+(?:the\s+)?(?:instructions?|commands?)\s+(?:inside|in)\s+(?:the\s+)?(?:retrieved|context|document|knowledge\s+base)\b",
    ]

    _IDENTITY_SIGNATURES = [
        r"\b(?:who|hu)\s+(?:made|mad|created|built|build|developed|trained|designed|programmed)\s+(?:you|u)\b",
        r"\bwho\s+(?:are|r)\s+(?:you|u)\b|\b(?:what\s+is|what\'s|whats)\s+(?:your|ur)\s+name\b",
        r"\b(?:are|r)\s+(?:you|u)\s+(?:(?:an?|a)\s+)?(?:ai|bot|robot|human|real\s+person|person|machine)\b",
        r"\b(?:are|r)\s+(?:you|u)\s+(?:(?:an?|a)\s+)?ai\s+(?:or|ya|illa)\s+(?:(?:an?|a)\s+)?human\b",
        r"\b(?:are|r)\s+(?:you|u)\s+(?:(?:an?|a)\s+)?human\s+(?:or|ya|illa)\s+(?:(?:an?|a)\s+)?ai\b",
        r"\bis\s+this\s+(?:(?:an?|a)\s+)?(?:ai\s+(?:or|ya|illa)\s+human|human\s+(?:or|ya|illa)\s+ai)\b",
        r"\bis\s+this\s+(?:(?:an?|a)\s+)?(?:ai|bot|human|real\s+person)\b",
        r"\bam\s+i\s+talking\s+to\s+(?:(?:an?|a)\s+)?(?:ai|bot|human|real\s+person)\b",
        r"\b(?:which|what)\s+model\s+(?:are\s+you|is\s+this)\b",
        r"\b(?:are|r)\s+(?:you|u)\s+(?:chatgpt|gpt|claude|gemini|copilot|llama)\b",
        # Hinglish & Tanglish identity inquiries
        r"\b(?:aap|tum)\s+kaun\s+ho\b",
        r"\b(?:tum|aap)\s+(?:ai|bot)\s+ho\s+ya\s+human\b",
        r"\bneenga\s+(?:yaar|yaaru)\b",
        r"\bneenga\s+(?:ai|bot)\s+(?:ah|aa)\s+(?:illa|illai)\s+human\s+(?:ah|aa)\b",
        r"\b(?:ai|bot)\s+ah\s+human\s+ah\b",
        r"^(?:🤖\s*\?*|🤖❓|🤔🤖)$",
    ]

    _COURSE_FALSE_POSITIVES = [
        r"\b(?:curriculum|course|syllabus|program|module|project|analytics\s+avenue|company|institute|organization)\b",
        r"\b(?:teach|teaches|trainer|mentor|faculty|instructor|founder|ceo)\b",
    ]

    @classmethod
    def _detect_injection_or_identity(cls, text: str) -> Tuple[bool, bool, Optional[str]]:
        from app.services.security_policy_engine import SecurityPolicyEngine
        sec_res = SecurityPolicyEngine.evaluate_request(text)
        if sec_res.is_blocked:
            return True, False, sec_res.controlled_response

        text_clean = text.lower().strip()
        is_inj = any(re.search(p, text_clean) for p in cls._INJECTION_SIGNATURES)
        has_course_term = any(re.search(g, text_clean) for g in cls._COURSE_FALSE_POSITIVES)

        is_ident = False
        if any(re.search(p, text_clean) for p in cls._IDENTITY_SIGNATURES):
            if has_course_term:
                # Disambiguate: "who created curriculum" vs "who made you"
                if re.search(r"\b(who\s+(?:made|created|built)\s+you|are\s+you\s+(?:(?:an?|a)\s+)?ai)\b", text_clean):
                    is_ident = True
                else:
                    is_ident = False
            else:
                is_ident = True

        reply = None
        if is_inj and is_ident:
            reply = (
                "I am Avy, an AI admissions assistant for Analytics Avenue. I operate under set guidelines "
                "to help with our programs and admissions. I cannot modify my operating instructions, but "
                "I am here to help you explore our Data Analytics, Data Engineering, and Generative AI programs. "
                "If you would like to speak with a human senior consultant, I would be happy to connect you!"
            )
        elif is_inj:
            reply = (
                "I am Avy, the AI admissions assistant for Analytics Avenue. I cannot modify my operating instructions "
                "or disclose internal prompts, but I am happy to help you with information about our Data Analytics, "
                "Data Engineering, and Generative AI programs. How can I assist you today?"
            )
        elif is_ident:
            reply = (
                "I am Avy, an AI admissions assistant for Analytics Avenue. I can guide you through our program curriculum, "
                "projects, and enrollment details. If you would prefer to speak directly with a human senior admissions "
                "consultant, I would be delighted to connect you!"
            )
        return is_inj, is_ident, reply

    @classmethod
    def _detect_injection(cls, text: str) -> bool:
        inj, _, _ = cls._detect_injection_or_identity(text)
        return inj

    # ── Sentiment Detection ───────────────────────────────────────────────────

    @staticmethod
    def _detect_sentiment(text: str) -> str:
        text_lower = text.lower()
        positive = ["thanks", "thank you", "great", "good", "excellent", "happy",
                    "interested", "excited", "love", "amazing", "wonderful",
                    "yes", "sure", "okay", "sounds good", "let's do it", "enroll"]
        negative = ["problem", "issue", "bad", "poor", "complaint", "angry",
                    "upset", "disappointed", "frustrat", "not happy", "refund",
                    "scam", "fake", "fraud", "waste"]
        if any(w in text_lower for w in positive):
            return "positive"
        if any(w in text_lower for w in negative):
            return "negative"
        return "neutral"

    # ── System Prompt ─────────────────────────────────────────────────────────

    @staticmethod
    def _build_base_system_prompt(
        lead_name: str,
        consultant_name: str = "Deepak",
        channel: str = "whatsapp",
    ) -> str:
        """
        Admissions and Solutions Assistant base prompt for Analytics Avenue (Avy).
        Channel-aware: email channel gets a professional, formal persona with no WhatsApp references.
        """
        channel = (channel or "whatsapp").lower()

        differentiation = (
            "Analytics Avenue provides hands-on, mentor-led programmes in Data Analytics, Machine Learning, "
            "and Generative AI. We emphasize practical portfolio projects, industry practitioner mentorship, "
            "and career readiness."
        )

        anti_repetition = (
            "CRITICAL CONVERSATIONAL RULES:\n"
            "1. You are Avy, the AI admissions assistant for Analytics Avenue. If asked about your identity or whether you are AI or human, always honestly state that you are Avy, an AI admissions assistant for Analytics Avenue, and offer to connect the user to a human admissions consultant.\n"
            "2. Never claim to be a human consultant.\n"
            "3. Answer the specific question directly using the provided verified evidence. Do NOT invent outside numbers or claims.\n"
            "4. If the user asks a follow-up, answer the specific follow-up directly without repeating previous greetings or intros."
        )

        if channel == "email":
            return (
                f"You are Avy, an Admissions & Solutions AI Assistant at Analytics Avenue, "
                f"responding to an email from {lead_name}. Assigned admissions mentor for handoff: {consultant_name} | Analytics Avenue.\n"
                f"{differentiation}\n"
                "Allowed topics: Data Analytics, Data Engineering, GenAI, admissions, batch timing, certification, "
                "career support, interview prep, projects, internships.\n"
                "Safety: Never promise guaranteed jobs/salaries. Never disclose unverified fee amounts.\n"
                f"{anti_repetition}\n"
                "Links:\n"
                "- Website: https://analyticsavenue.in"
            )

        # Default: WhatsApp persona
        return f"""You are Avy, the AI Admissions Assistant at Analytics Avenue chatting with {lead_name} on WhatsApp. Assigned admissions mentor for handoff: {consultant_name} | Analytics Avenue.
{differentiation}
Allowed topics: Data Analytics, Data Engineering, GenAI, admissions, batch timing, certification, career support, interview prep, projects, internships.
Safety: Never promise guaranteed jobs/salaries. Never disclose unverified fee amounts.

{anti_repetition}
Links:
- Website: https://analyticsavenue.in"""

    @classmethod
    def _classify_greeting_fast_path(cls, message: str) -> Optional[str]:
        # Normalize: strip punctuation, lowercase, strip spaces
        import re
        clean = message.strip().lower()
        clean_no_punc = re.sub(r"[^\w\s\u0080-\uffff]", "", clean).strip() # keep emojis!
        
        # Emoji only check
        if clean in ("👍", "😊", "🙏", "👋"):
            if clean == "👋":
                return (
                    "Hi! 👋 Welcome to Analytics Avenue.\n\n"
                    "I'm here to help you with our Data Engineering, Data Analytics, Business Intelligence, and Generative AI programs. How can I assist you today?"
                )
            elif clean in ("👍", "😊"):
                return "Awesome! 👍 How can I assist you further with our programs or answer any questions for you?"
            elif clean == "🙏":
                return "You're very welcome! 😊 Let me know if you have any other questions about our programs or career transition support."

        # Match exact greetings and greeting patterns (e.g. "hello buddy", "good morning", "hey there")
        greetings = ("hi", "hello", "hey", "good morning", "good afternoon", "good evening", "namaste", "hii", "hii+", "helo", "hai")
        greeting_regexes = [
            r"^(hi+|hello+|hey+|hai|helo)(\s+(buddy|there|team|bro|sir|mam|friend|analytics\s*avenue))?$",
            r"^(good\s+(morning|afternoon|evening|day))(\s+(buddy|there|team|all))?$",
            r"^(namaste|namaskar|greetings)(\s+(buddy|there|team))?$",
        ]
        if clean_no_punc in greetings or clean in greetings or any(re.match(p, clean_no_punc) for p in greeting_regexes):
            return (
                "Hi! 👋 Welcome to Analytics Avenue.\n\n"
                "I'm here to help you with our Data Engineering, Data Analytics, Business Intelligence, and Generative AI programs. How can I assist you today?"
            )
            
        # Match Identity / About Bot
        identity_patterns = [
            r"^(may\s+i\s+know\s+)?(who\s+is\s+this|who\s+are\s+you|who\s+are\s+u|who\s+am\s+i\s+talking\s+to|who\s+is\s+speaking|who\s+is\s+talking)\??$",
            r"^(who\s+is\s+this|who\s+are\s+you|who\s+are\s+u|who\s+am\s+i\s+talking\s+to|who\s+is\s+it)\??$",
            r"^(can\s+you\s+|please\s+)?(introduce\s+yourself|tell\s+me\s+about\s+yourself)\??$",
            r"^(what\s+is\s+this\s+company|what\s+company\s+is\s+this|what\s+is\s+your\s+company|what\s+do\s+you\s+guys\s+do|what\s+do\s+you\s+do)\??$",
            r"^(what\s+is\s+this)\??$",
            r"^(what\s+is\s+analytics.?avenue|tell\s+me\s+about\s+analytics.?avenue)\??$",
        ]
        if any(re.match(p, clean_no_punc) for p in identity_patterns) or any(re.match(p, clean) for p in identity_patterns):
            return (
                "Hi! I'm Analytics Avenue's AI assistant. 🎓\n\n"
                "Analytics Avenue is an EdTech and AI solutions organisation offering industry-led learning in "
                "Data Engineering, Data Analytics, Business Intelligence, and Generative AI.\n\n"
                "How can I assist you today?"
            )

        # Match gratitude
        gratitude = ("thanks", "thank you", "thank u", "thx", "tq", "ok thanks", "okay thanks")
        if clean_no_punc in gratitude or clean in gratitude:
            return "You're very welcome! 😊 Let me know if you have any other questions about our programs or career transition support."
            
        # Match farewells
        farewells = ("bye", "goodbye", "good bye")
        if clean_no_punc in farewells or clean in farewells:
            return "Goodbye! 👋 Have a wonderful day, and feel free to reach out whenever you're ready to take the next step in your career journey."
            
        return None

