"""
test_t1_canonical_regen_loop.py — Verification Suite for T1 Canonical Regeneration Loop

Tests:
1. "Who can join this program"
2. "who can join the program?"
3. "Who can join?"
All must finish with <=1 QA pass and NO recursion error.
Also verifies:
- Regeneration counter increment on every regenerate path; hard cap = 1 retry.
- Never regenerate DIRECT_CANONICAL_FAST_PATH_EMISSION output.
- Propagate canonical ID (AA_Q15_...) into state/contract and eliminate AA_CANONICAL_FAQ unregistered failure.
"""

import pytest
from app.services.agent_state import create_initial_state, AnswerSource
from app.services.langgraph_orchestrator import route_qa_decision
from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine
from app.knowledge.knowledge_service import get_knowledge_service
from app.services.answer_validator import AnswerValidator


@pytest.mark.parametrize("query", [
    "Who can join this program",
    "who can join the program?",
    "Who can join?",
])
def test_t1_canonical_faq_resolution_and_evidence_id(query):
    """Verify eligibility queries resolve to AA_Q15_ENROLLMENT_ELIGIBILITY and register properly."""
    match = CanonicalFactResolutionEngine.match_canonical_faq(query)
    assert match is not None, f"Expected canonical FAQ match for {query!r}"
    faq_entity, score = match
    assert faq_entity.faq_id == "AA_Q15_ENROLLMENT_ELIGIBILITY"

    # Verify that AnswerValidator accepts AA_Q15_ENROLLMENT_ELIGIBILITY as a valid registered canonical token
    val_res = AnswerValidator.validate(
        user_question=query,
        ai_response=faq_entity.answer,
        rag_context=faq_entity.answer,
        intent="ENROLLMENT.eligibility",
        grounding_passed=True,
        grounding_ratio=1.0,
        grounded_count=1,
        evidence_ids=[faq_entity.faq_id],
        answer_type="DETAIL"
    )
    # Check that no unregistered_evidence_id failure occurs
    unreg_fails = [f for f in val_res.failed_checks if "unregistered_evidence_id" in f]
    assert len(unreg_fails) == 0, f"Unregistered evidence failure detected: {unreg_fails}"


def test_t1_canonical_fast_path_suppresses_regeneration():
    """Verify that route_qa_decision NEVER regenerates DIRECT_CANONICAL_FAST_PATH_EMISSION output."""
    state = create_initial_state("req_t1_1", "+919876543210", "Who can join this program")
    state["hit_type"] = "CANONICAL_FAQ"
    state["generation_skipped"] = True
    state["response"] = "Anyone with a degree can join."
    state["canonical_answer"] = "Anyone with a degree can join."
    state["answer_source"] = AnswerSource.CANONICAL_FAQ.value
    state["quality_passed"] = False  # simulated QA hiccup
    state["customer_response_valid"] = True
    state["grounding_passed"] = True
    state["response_generation_attempt"] = 0

    decision = route_qa_decision(state)
    assert decision == "end", f"Canonical emission must NEVER retry; got {decision!r}"


def test_t1_regeneration_counter_increments_and_caps_at_one():
    """Verify that route_qa_decision increments attempt and enforces hard cap of 1 retry."""
    state = create_initial_state("req_t1_2", "+919876543210", "Some complex question")
    state["hit_type"] = "PRIMARY_RAG"
    state["response"] = "Draft response"
    state["rag_chunks"] = [{"text": "Context chunk", "chunk_id": "chunk_1"}]
    state["quality_passed"] = False
    state["customer_response_valid"] = False
    state["grounding_passed"] = False
    state["response_generation_attempt"] = 0

    # First QA decision: attempt 0 -> retry, attempt becomes 1
    decision_1 = route_qa_decision(state)
    assert decision_1 == "retry"
    assert state["response_generation_attempt"] == 1
    assert state["llm_retry_count"] == 1

    # Second QA decision: attempt 1 -> must NOT retry again (hard cap = 1)
    decision_2 = route_qa_decision(state)
    assert decision_2 in ("end", "fallback"), f"Second failure must not retry; got {decision_2!r}"
    assert state["response_generation_attempt"] == 1


@pytest.mark.asyncio
async def test_t1_knowledge_service_propagates_canonical_faq_id():
    """Verify KnowledgeService retrieve_context_async returns canonical_faq_id."""
    ks = get_knowledge_service()
    res = await ks.retrieve_context_async(
        query="Who can join this program",
        request_id="test_t1_req",
        intent_path="ENROLLMENT.eligibility"
    )
    assert res.get("hit_type") == "CANONICAL_FAQ"
    assert res.get("canonical_faq_id") == "AA_Q15_ENROLLMENT_ELIGIBILITY"
    assert "AA_Q15_ENROLLMENT_ELIGIBILITY" in res.get("evidence_registry", {})
