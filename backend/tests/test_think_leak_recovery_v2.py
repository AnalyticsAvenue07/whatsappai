"""
test_think_leak_recovery_v2.py — Comprehensive Verification Suite for:
1. P0-A: Source suppression and prompt anti-think reinforcement.
2. P0-B: Think-leak stripped and recovered (post-think content reused).
3. P0-C: CircuitBreaker exception type instrumentation and regeneration backoff logging.
4. P0-D: RAG-aware fallback using retrieved knowledge chunks.
5. End-to-end production message verification with distinct topical replies.
"""

import asyncio
import time
import httpx
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.agent_state import create_initial_state
from app.services.circuit_breaker import CircuitBreaker, get_circuit_breakers
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.langgraph_orchestrator import (
    response_generation_agent,
    quality_assurance_agent,
    route_qa_decision,
)
from app.services.ai_gateway import AIGateway
from app.knowledge.prompt_builder import PromptBuilder


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ─── 1. P0-B: Think-Leak Stripping & Recovery in Validator ─────────────────────

def test_think_leak_stripped_and_recovered_in_validator():
    """
    Test that a response wrapped in <think>...</think> with a substantive answer
    after </think> is cleanly stripped and marked safe without regeneration.
    """
    raw_llm_output = (
        "<think>\n"
        "The user is asking about projects covered in our Data Engineering program.\n"
        "I should highlight industry capstone projects.\n"
        "</think>\n"
        "In our programme, you will build 10+ industry capstone projects including "
        "Real-Time Kafka Streaming Pipelines, Snowflake Data Warehousing, and Generative AI RAG systems. 😊"
    )

    res = CustomerResponseValidator.validate(
        raw_llm_output,
        intent="PROJECT.list",
        request_id="test_req_think_strip_1",
    )

    assert res.is_safe is True
    assert res.should_regenerate is False
    assert res.stripped_response is not None
    assert "<think>" not in res.stripped_response
    assert "</think>" not in res.stripped_response
    assert "Real-Time Kafka Streaming Pipelines" in res.stripped_response


def test_think_leak_without_post_think_fails_validation():
    """
    Test that if <think>...</think> contains reasoning but no usable post-think answer,
    validation fails and requests regeneration.
    """
    pure_leak = "<think>Analyzing user query: user wants course details. Planning reply step 1...</think>"
    res = CustomerResponseValidator.validate(
        pure_leak,
        intent="COURSE.curriculum",
        request_id="test_req_empty_post_think",
    )

    assert res.is_safe is False
    assert res.should_regenerate is True
    assert res.stripped_response is None


def test_think_leak_with_remaining_violations_fails_validation():
    """
    Test that if post-think content itself contains illegal leaks (e.g. system prompt echoes),
    validation fails safely.
    """
    bad_post_think = (
        "<think>Plan response</think> "
        "As per my system prompt instructions, here is what you need to know."
    )
    res = CustomerResponseValidator.validate(
        bad_post_think,
        intent="GENERAL.info",
        request_id="test_req_bad_stripped_content",
    )

    assert res.is_safe is False
    assert res.should_regenerate is True


# ─── 2. P0-B in LangGraph Orchestrator (Attempt 0 Recovery) ───────────────────

@pytest.mark.anyio
async def test_orchestrator_recovers_stripped_answer_on_attempt_0():
    """
    Test that when Groq returns a <think> leak on attempt 0, the orchestrator
    strips and recovers the clean text, updates state['response'], and passes QA
    on attempt 0 without triggering any unnecessary regeneration.
    """
    clean_answer = (
        "Analytics Avenue is based in Chennai, Tamil Nadu. We offer interactive live programmes in Data Engineering. 📍"
    )
    llm_output = f"<think>Drafting company details...</think>\n{clean_answer}"

    class MockChoice:
        def __init__(self, content):
            self.message = MagicMock(content=content)

    class MockUsage:
        prompt_tokens = 60
        completion_tokens = 40
        total_tokens = 100

    class MockCompletion:
        choices = [MockChoice(llm_output)]
        usage = MockUsage()

    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(return_value=MockCompletion())

    req_id = f"cwa_test_recover_attempt0_{int(time.time())}"
    state = create_initial_state(
        request_id=req_id,
        phone="919025279547",
        raw_message="Where is Analytics Avenue located?",
    )
    state["intent_path"] = "SUPPORT.company"
    state["rag_context"] = (
        "Analytics Avenue is based in Chennai, Tamil Nadu. We offer interactive live programmes in Data Engineering."
    )

    config = {
        "configurable": {
            "request_id": req_id,
            "db": MagicMock(),
            "lead": MagicMock(id=1, phone="919025279547", name="Deepak Raj"),
        }
    }

    with patch("app.services.ai_service._get_async_groq_client", return_value=mock_client), \
         patch("app.services.circuit_breaker.get_circuit_breakers") as mock_cb:

        mock_breaker = MagicMock()
        mock_breaker.call_async = AsyncMock(side_effect=lambda fn, **kw: fn())
        mock_cb.return_value = MagicMock(groq=mock_breaker)

        # Run generation node
        state_after_gen = await response_generation_agent(state, config)

        assert state_after_gen["response_generation_attempt"] == 0
        assert state_after_gen["customer_response_valid"] is True
        assert state_after_gen["response"] == clean_answer
        assert "<think>" not in state_after_gen["response"]

        # Run QA node
        state_after_qa = await quality_assurance_agent(state_after_gen, config)
        decision = route_qa_decision(state_after_qa)

        # Must end cleanly on attempt 0 without retrying
        assert decision == "end"


# ─── 3. P0-D: RAG-Aware Safe Fallback ─────────────────────────────────────────

def test_get_safe_fallback_with_rag_context():
    """
    Test that when retrieval_context is provided, get_safe_fallback synthesizes
    a direct, deterministic response using the retrieved knowledge rather than boilerplate.
    """
    retrieved_chunks = (
        "Our curriculum includes 12 hands-on enterprise projects:\n"
        "1. Real-time Clickstream Analytics with Kafka & Flink\n"
        "2. Multi-tier Lakehouse Architecture with Databricks & Delta Lake\n"
        "3. Enterprise LLM RAG Pipeline with Hybrid Search and LangGraph."
    )

    fallback_response = CustomerResponseValidator.get_safe_fallback(
        intent_path="PROJECT.list",
        user_question="Explain me what are all the projects",
        retrieval_context=retrieved_chunks,
    )

    assert "Real-time Clickstream Analytics" in fallback_response
    assert "Databricks & Delta Lake" in fallback_response
    # Verify it does NOT contain generic welcome boilerplate
    assert "Hi there! Welcome to Analytics Avenue" not in fallback_response


def test_get_safe_fallback_without_rag_context_uses_intent_template():
    """
    Test that when retrieval_context is empty, get_safe_fallback falls back to
    the appropriate intent-specific template.
    """
    # Location/company intent
    resp_location = CustomerResponseValidator.get_safe_fallback(
        intent_path="SUPPORT.company",
        user_question="Where is Analytics Avenue located?",
        retrieval_context="",
    )
    assert "Chennai, Tamil Nadu" in resp_location

    # Fees intent
    resp_fees = CustomerResponseValidator.get_safe_fallback(
        intent_path="ENROLLMENT.fees",
        user_question="What is the price?",
        retrieval_context="",
    )
    assert "course fees" in resp_fees.lower() or "emi" in resp_fees.lower()


# ─── 4. P0-C: CircuitBreaker Exception Type Instrumentation ───────────────────

@pytest.mark.anyio
async def test_circuit_breaker_records_full_exception_type():
    """
    Test that CircuitBreaker.call_async records the exact exception class name
    (e.g. httpx.ConnectError) in last_error.
    """
    cb = CircuitBreaker("test_groq_breaker", failure_threshold=3)

    async def failing_call():
        raise httpx.ConnectError("Connection refused by peer")

    with pytest.raises(httpx.ConnectError):
        await cb.call_async(failing_call)

    assert cb._failure_count == 1
    assert "ConnectError" in str(cb._last_error)
    assert "Connection refused by peer" in str(cb._last_error)


# ─── 5. P0-A: Anti-Think Prompt Reinforcement in PromptBuilder ────────────────

def test_prompt_builder_includes_critical_anti_think_rule():
    """
    Test that PromptBuilder places the explicit CRITICAL OUTPUT RULE block
    at the end of the constructed system prompt.
    """
    prompt = PromptBuilder.build(
        base_system_prompt="You are a helpful mentor.",
        retrieved_context="Context facts here.",
        memory_context="No prior memory.",
        user_question="Tell me about your courses.",
        channel="whatsapp",
    )

    assert "CRITICAL OUTPUT RULE — READ LAST" in prompt
    assert "Do NOT include <think>, </think>" in prompt
    # Ensure it appears towards the very bottom
    pos_rule = prompt.find("CRITICAL OUTPUT RULE — READ LAST")
    pos_user_msg = prompt.find("USER'S CURRENT MESSAGE")
    assert pos_rule > pos_user_msg


# ─── 6. End-to-End Production Messages Topically Distinct ────────────────────

@pytest.mark.anyio
async def test_production_candidate_messages_produce_distinct_topical_responses():
    """
    Verify the two production messages from the incident:
    Msg 1: 'This is Deepak Raj and i am a quality Engineer suggest me a course'
    Msg 2: 'Explain me what are all the projects you have done'
    Confirm both return relevant, distinct responses.
    """
    lead = MagicMock(
        id=99,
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

    resp_career = (
        "For a Quality Engineer looking to transition into data, our Data Engineering "
        "+ Generative AI program is the most suitable pathway."
    )
    resp_projects = (
        "You will build 10+ industry projects including Real-time Fraud Detection Pipelines, "
        "Lakehouse Architectures with Spark, and LLM RAG Applications."
    )

    async def mock_groq_call(*args, **kwargs):
        messages = kwargs.get("messages", [])
        user_msg = messages[-1]["content"] if messages else ""
        if "quality" in user_msg.lower() or "course" in user_msg.lower():
            return MockDirectResp(f"<think>Analyzing profile for quality engineer...</think>\n{resp_career}")
        return MockDirectResp(f"<think>Analyzing projects list...</think>\n{resp_projects}")

    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(side_effect=mock_groq_call)

    # Message 1: Course recommendation for quality engineer
    req_id_1 = "cwa_prod_test_1"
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
    req_id_2 = "cwa_prod_test_2"
    msg_2 = "Explain me what are all the projects you have done"
    state_2 = create_initial_state(
        request_id=req_id_2,
        phone="919025279547",
        raw_message=msg_2,
    )
    state_2["normalized_message"] = msg_2
    state_2["intent_path"] = "PROJECT.list"
    state_2["rag_context"] = "Projects include Fraud Detection Pipelines and Lakehouse Architectures."

    config_2 = {
        "configurable": {
            "request_id": req_id_2,
            "db": MagicMock(),
            "lead": MagicMock(id=1, phone="919025279547", name="Deepak Raj"),
        }
    }

    with patch("app.services.ai_service._get_async_groq_client", return_value=mock_client), \
         patch("app.services.circuit_breaker.get_circuit_breakers") as mock_cb:

        mock_breaker = MagicMock()
        mock_breaker.call_async = AsyncMock(side_effect=lambda fn, **kw: fn())
        mock_cb.return_value = MagicMock(groq=mock_breaker)

        # Execute Generation & QA for Message 1
        gen_state_1 = await response_generation_agent(state_1, config_1)
        assert gen_state_1["customer_response_valid"] is True
        assert "Data Engineering" in gen_state_1["response"] or "Quality Engineer" in gen_state_1["response"]
        assert "<think>" not in gen_state_1["response"]

        qa_state_1 = await quality_assurance_agent(gen_state_1, config_1)
        assert route_qa_decision(qa_state_1) == "end"

        # Execute Generation & QA for Message 2
        gen_state_2 = await response_generation_agent(state_2, config_2)
        assert gen_state_2["customer_response_valid"] is True
        assert "projects" in gen_state_2["response"].lower() or "fraud detection" in gen_state_2["response"].lower()
        assert "<think>" not in gen_state_2["response"]

        qa_state_2 = await quality_assurance_agent(gen_state_2, config_2)
        assert route_qa_decision(qa_state_2) == "end"

        # Responses must be completely distinct
        assert gen_state_1["response"] != gen_state_2["response"]
