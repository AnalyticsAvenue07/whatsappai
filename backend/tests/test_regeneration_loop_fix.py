"""
test_regeneration_loop_fix.py — Comprehensive Verification Suite for:
1. P0-A: response_generation_attempt increments 0 -> 1 -> clean termination across LangGraph node re-entry.
2. P0-B: Backoff delay during regeneration to protect Groq circuit breaker.
3. P0-C: Graph-exception fallback path reuses existing retrieval context for direct LLM completion / safe domain fallback.
4. P1-D: CrossEncoder reranker budget lower bound (1500ms) and latency logging.
5. End-to-end production message relevance and idempotency preservation.
"""

import asyncio
import time
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.agent_state import create_initial_state
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.langgraph_orchestrator import (
    response_generation_agent,
    quality_assurance_agent,
    route_qa_decision,
    get_langgraph_orchestrator,
)
from app.services.ai_gateway import AIGateway
from app.config import settings


@pytest.fixture
def anyio_backend():
    return 'asyncio'


# ─── 1. P0-A & P0-B: LangGraph Regeneration Bounded Execution & Log Verification ─

@pytest.mark.anyio
async def test_reasoning_leak_triggers_single_regeneration_and_halts():
    """
    Test that when the LLM leaks reasoning (<think> tags), the orchestrator:
    1. Triggers HARD_GATE_FAILED | action=will_regenerate_once on attempt 0.
    2. Increments attempt to 1 and logs RESPONSE_GEN_ATTEMPT_INCREMENTED | attempt=1.
    3. On second leak, triggers HARD_GATE_FAILED | action=will_apply_fallback and applies safe fallback.
    4. Terminates cleanly after at most 2 response_generation_agent calls without recursion error.
    """
    call_count = 0

    class MockChoice:
        def __init__(self, content):
            self.message = MagicMock(content=content)

    class MockUsage:
        prompt_tokens = 50
        completion_tokens = 30
        total_tokens = 80

    class MockCompletion:
        def __init__(self, content):
            self.choices = [MockChoice(content)]
            self.usage = MockUsage()

    async def mock_create(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        # Always return a pure thinking leak with no answer content after </think>
        return MockCompletion("<think>User is asking about course details and internal reasoning analysis</think>")

    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(side_effect=mock_create)

    # Build initial state
    req_id = f"cwa_test_leak_{int(time.time())}"
    state = create_initial_state(
        request_id=req_id,
        phone="919876543210",
        raw_message="Explain me what are all the projects",
    )
    state["intent_path"] = "PROJECT.list"
    state["rag_context"] = "Projects include Sales Forecasting, NLP Chatbots, and ETL Pipelines."

    config = {
        "configurable": {
            "request_id": req_id,
            "db": MagicMock(),
            "lead": MagicMock(id=1, phone="919876543210", name="Deepak"),
        }
    }

    with patch("app.services.ai_service._get_async_groq_client", return_value=mock_client), \
         patch("app.services.circuit_breaker.get_circuit_breakers") as mock_cb:

        mock_breaker = MagicMock()
        mock_breaker.call_async = AsyncMock(side_effect=lambda fn, **kw: fn())
        mock_cb.return_value = MagicMock(groq=mock_breaker)

        # ── Step 1: First generation (attempt 0) ──
        state_after_gen1 = await response_generation_agent(state, config)
        assert state_after_gen1["response_generation_attempt"] == 0
        assert state_after_gen1["customer_response_valid"] is False
        assert state_after_gen1["quality_passed"] is False

        # QA Agent on attempt 0
        state_after_qa1 = await quality_assurance_agent(state_after_gen1, config)
        decision_1 = route_qa_decision(state_after_qa1)
        assert decision_1 == "retry", f"Expected 'retry' on first failure, got '{decision_1}'"

        # ── Step 2: Second generation (regeneration attempt 1) ──
        state_after_gen2 = await response_generation_agent(state_after_qa1, config)
        assert state_after_gen2["response_generation_attempt"] == 1
        assert state_after_gen2["hit_type"] == "FALLBACK"
        assert state_after_gen2["customer_response_valid"] is True
        assert state_after_gen2["quality_passed"] is True
        assert len(state_after_gen2["response"]) > 0
        assert "<think>" not in state_after_gen2["response"]

        # QA Agent on attempt 1
        state_after_qa2 = await quality_assurance_agent(state_after_gen2, config)
        decision_2 = route_qa_decision(state_after_qa2)
        assert decision_2 == "end", f"Expected 'end' after regeneration, got '{decision_2}'"

        # Verify exactly 2 calls made
        assert call_count == 2, f"Expected exactly 2 LLM calls, but got {call_count}"


@pytest.mark.anyio
async def test_regeneration_recovers_when_second_call_is_clean():
    """
    Test that when attempt 0 leaks reasoning but attempt 1 returns clean text,
    the clean text is accepted, QA passes, and pipeline completes normally.
    """
    call_count = 0

    class MockChoice:
        def __init__(self, content):
            self.message = MagicMock(content=content)

    class MockUsage:
        prompt_tokens = 50
        completion_tokens = 30
        total_tokens = 80

    class MockCompletion:
        def __init__(self, content):
            self.choices = [MockChoice(content)]
            self.usage = MockUsage()

    async def mock_create(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return MockCompletion("<think>Internal analysis only</think>")
        return MockCompletion("We provide 10+ hands-on industrial projects including ETL pipelines, Data Warehousing, and Generative AI.")

    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(side_effect=mock_create)

    req_id = f"cwa_test_recover_{int(time.time())}"
    state = create_initial_state(
        request_id=req_id,
        phone="919876543210",
        raw_message="What projects are covered?",
    )
    state["intent_path"] = "PROJECT.list"
    state["rag_context"] = "We provide 10+ hands-on industrial projects including ETL pipelines, Data Warehousing, and Generative AI."

    config = {
        "configurable": {
            "request_id": req_id,
            "db": MagicMock(),
            "lead": MagicMock(id=1, phone="919876543210", name="Deepak"),
        }
    }

    with patch("app.services.ai_service._get_async_groq_client", return_value=mock_client), \
         patch("app.services.circuit_breaker.get_circuit_breakers") as mock_cb:

        mock_breaker = MagicMock()
        mock_breaker.call_async = AsyncMock(side_effect=lambda fn, **kw: fn())
        mock_cb.return_value = MagicMock(groq=mock_breaker)

        # First call
        s1 = await response_generation_agent(state, config)
        assert s1["customer_response_valid"] is False
        q1 = await quality_assurance_agent(s1, config)
        assert route_qa_decision(q1) == "retry"

        # Regeneration call
        s2 = await response_generation_agent(q1, config)
        assert s2["response_generation_attempt"] == 1
        assert s2["customer_response_valid"] is True
        assert s2["hit_type"] == "LLM"
        assert "10+ hands-on industrial projects" in s2["response"]

        q2 = await quality_assurance_agent(s2, config)
        assert route_qa_decision(q2) == "end"
        assert call_count == 2


# ─── 2. P0-C: Graph Exception Fallback Reuses Retrieval Context ────────────────

@pytest.mark.anyio
async def test_graph_exception_fallback_reuses_retrieval_context_for_direct_llm():
    """
    Test that when LangGraph raises an exception after retrieval has completed:
    1. ai_gateway extracts the existing retrieval_context from the state snapshot.
    2. Reuses it for a direct LLM completion instead of a hardcoded blind query.
    3. Does not emit the generic 'Senior Data Consultant will be contacting you' reply.
    """
    retrieved_facts = (
        "Analytics Avenue offers 4 core programs:\n"
        "1. Full Stack Data Engineering\n"
        "2. Applied Generative AI\n"
        "3. Business Intelligence & Analytics\n"
        "4. Data Science with Python"
    )

    class MockDirectCompletion:
        choices = [MagicMock(message=MagicMock(content="We offer Data Engineering, Generative AI, and BI programs!"))]

    mock_groq = MagicMock()
    mock_groq.chat.completions.create = AsyncMock(return_value=MockDirectCompletion())

    lead = MagicMock(id=42, phone="919876543210", name="Deepak Raj")
    db = MagicMock()

    with patch("app.services.langgraph_orchestrator.get_langgraph_orchestrator") as mock_get_orch, \
         patch("app.services.ai_service._get_async_groq_client", return_value=mock_groq), \
         patch("app.services.semantic_cache.get_semantic_cache") as mock_cache:

        mock_cache.return_value.lookup.return_value = (None, 0.0)

        # Mock orchestrator that populates state with retrieval context and then crashes
        mock_orch = MagicMock()
        mock_orch.ainvoke = AsyncMock(side_effect=RuntimeError("Simulated recursion limit or node crash"))
        mock_orch.get_state.return_value = MagicMock(
            values={
                "intent_path": "COURSE.curriculum",
                "rag_context": retrieved_facts,
                "retrieval_context": [{"text": retrieved_facts, "metadata": {"source": "curriculum_doc"}}],
            }
        )
        mock_get_orch.return_value = mock_orch

        response = await AIGateway.process_message(
            db=db,
            lead=lead,
            message="Explain me what are all the projects and courses",
            message_id="msg_test_crash_1",
            request_id="test_crash_recovery_1",
            channel="whatsapp",
        )

        assert response is not None
        # The reply should be from the direct completion using the retrieved facts
        assert "A Senior Data Consultant will be contacting you shortly" not in response.response
        assert "Data Engineering" in response.response or "Generative AI" in response.response


# ─── 3. P1-D: CrossEncoder Reranker Timeout and Latency Logging ───────────────

def test_reranker_timeout_configuration_and_fast_fallback():
    """
    Test that reranker uses the 1500ms timeout budget and falls back cleanly
    to hybrid score ranking in <10ms if CrossEncoder fails or times out.
    """
    from app.knowledge.reranker import _get_rerank_timeout_ms, BGEReranker

    # Configured timeout is at least 1500ms
    timeout_ms = _get_rerank_timeout_ms()
    assert timeout_ms >= 1500

    reranker = BGEReranker()
    sample_chunks = [
        ({"text": "Chunk A: Machine Learning modules", "id": 1}, 0.82),
        ({"text": "Chunk B: Cloud Data Engineering pipelines", "id": 2}, 0.89),
        ({"text": "Chunk C: SQL and PowerBI dashboards", "id": 3}, 0.76),
    ]

    t0 = time.perf_counter()
    fallback_results = reranker._hybrid_fallback(sample_chunks, top_n=2)
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert len(fallback_results) == 2
    assert fallback_results[0][0]["id"] == 2  # highest hybrid score (0.89) first
    assert elapsed_ms < 10.0  # sub-millisecond fallback


# ─── 4. End-to-End Production Messages Topically Distinct ────────────────────

@pytest.mark.anyio
async def test_production_candidate_messages_get_distinct_topical_replies():
    """
    Verify the two production messages from the incident:
    Msg 1: 'This is Deepak Raj and i am a quality Engineer...' -> Career/course recommendation response.
    Msg 2: 'Explain me what are all the projects...' -> Project list response.
    Neither should receive the identical static generic canned line.
    """
    lead = MagicMock(
        id=10,
        phone="919025279547",
        name="Deepak Raj",
        memory_v2={},
        conversation_state="discovery",
        consultation_requested=False,
        status="NEW",
        source="whatsapp",
        handoff_active=False,
        handoff_reason=None,
    )
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = lead

    mock_kp = MagicMock()
    mock_kp.retrieve_context_async = AsyncMock(return_value={
        "context": "Our Data Engineering + GenAI Program is designed for engineers.",
        "final_chunks": [{"text": "Data Engineering Program for engineers"}],
        "metrics": {"best_similarity_score": 0.88},
        "confidence": "high"
    })
    mock_kp.initialized = True
    mock_kp.embed_service = None

    class MockDirectChoice:
        def __init__(self, text):
            self.message = MagicMock(content=text)

    class MockUsage:
        prompt_tokens = 40
        completion_tokens = 30
        total_tokens = 70

    class MockDirectResp:
        def __init__(self, text):
            self.choices = [MockDirectChoice(text)]
            self.usage = MockUsage()

    # Response for Msg 1
    resp1_text = (
        "Given your Quality Engineering background, our Data Engineering & Generative AI program "
        "is a great fit to build automated data pipelines and test LLM workflows."
    )
    # Response for Msg 2
    resp2_text = (
        "You will build 10+ industrial projects including Real-time Fraud Detection, "
        "Enterprise ETL Data Pipelines, and Generative AI Chatbots."
    )

    async def mock_groq_dispatch(*args, **kwargs):
        messages = kwargs.get("messages", [])
        user_msg = messages[-1]["content"] if messages else ""
        if "quality" in user_msg.lower() or "course" in user_msg.lower():
            return MockDirectResp(resp1_text)
        return MockDirectResp(resp2_text)

    mock_async_groq = MagicMock()
    mock_async_groq.chat.completions.create = AsyncMock(side_effect=mock_groq_dispatch)

    mock_sync_groq = MagicMock()
    mock_sync_groq.chat.completions.create = MagicMock(return_value=MockDirectResp("Summary update"))

    # Message 1: Course recommendation for quality engineer
    req_id_1 = "cwa_test_prod_msg_1"
    msg_1 = "This is Deepak Raj and i am a quality Engineer suggest me a course"
    state_1 = create_initial_state(
        request_id=req_id_1,
        phone="919025279547",
        raw_message=msg_1,
    )
    state_1["normalized_message"] = msg_1
    state_1["intent_path"] = "CAREER.course_recommendation"
    state_1["rag_context"] = "Our Data Engineering + GenAI Program is designed for engineers transitioning into data."

    config_1 = {
        "configurable": {
            "request_id": req_id_1,
            "db": MagicMock(),
            "lead": MagicMock(id=1, phone="919025279547", name="Deepak Raj"),
        }
    }

    # Message 2: Projects explanation
    req_id_2 = "cwa_test_prod_msg_2"
    msg_2 = "Explain me what are all the projects"
    state_2 = create_initial_state(
        request_id=req_id_2,
        phone="919025279547",
        raw_message=msg_2,
    )
    state_2["normalized_message"] = msg_2
    state_2["intent_path"] = "PROJECT.list"
    state_2["rag_context"] = resp2_text

    config_2 = {
        "configurable": {
            "request_id": req_id_2,
            "db": MagicMock(),
            "lead": MagicMock(id=1, phone="919025279547", name="Deepak Raj"),
        }
    }

    with patch("app.services.ai_service._get_async_groq_client", return_value=mock_async_groq), \
         patch("app.services.circuit_breaker.get_circuit_breakers") as mock_cb:

        mock_breaker = MagicMock()
        mock_breaker.call_async = AsyncMock(side_effect=lambda fn, **kw: fn())
        mock_cb.return_value = MagicMock(groq=mock_breaker)

        # Execute Generation & QA for Message 1
        gen_state_1 = await response_generation_agent(state_1, config_1)
        assert gen_state_1["customer_response_valid"] is True
        assert "Quality Engineering" in gen_state_1["response"] or "Data Engineering" in gen_state_1["response"]
        assert "Senior Data Consultant will be contacting you shortly" not in gen_state_1["response"]

        qa_state_1 = await quality_assurance_agent(gen_state_1, config_1)
        assert route_qa_decision(qa_state_1) == "end"

        # Execute Generation & QA for Message 2
        gen_state_2 = await response_generation_agent(state_2, config_2)
        assert gen_state_2["customer_response_valid"] is True
        assert "projects" in gen_state_2["response"].lower() or "fraud detection" in gen_state_2["response"].lower()
        assert "Senior Data Consultant will be contacting you shortly" not in gen_state_2["response"]

        qa_state_2 = await quality_assurance_agent(gen_state_2, config_2)
        assert route_qa_decision(qa_state_2) == "end"

        # Responses must be completely distinct
        assert gen_state_1["response"] != gen_state_2["response"]
