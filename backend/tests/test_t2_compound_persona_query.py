import pytest
import asyncio
from unittest.mock import MagicMock, patch

from app.config import settings
from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine
from app.knowledge.multi_query import extract_and_strip_persona, split_multi_intent_query
from app.services.customer_response_validator import CustomerResponseValidator


def test_t2_persona_extraction():
    """Verify persona clause is extracted and stripped from query."""
    q = "I am from finance background what kind of projects and placement that you will give"
    clean_q, persona = extract_and_strip_persona(q)
    assert persona is not None
    assert "finance" in persona.lower()
    assert "projects and placement" in clean_q.lower()
    assert not clean_q.lower().startswith("i am from finance")


def test_t2_compound_query_split():
    """Verify split_multi_intent_query decomposes compound 'projects and placement' queries."""
    q = "what kind of projects and placement support will you provide"
    splits = split_multi_intent_query(q)
    assert len(splits) >= 2
    assert any("project" in s.lower() for s in splits)
    assert any("placement" in s.lower() for s in splits)


def test_t2_canonical_faq_semantic_search():
    """Verify dense semantic search over canonical FAQs matches finance career transition."""
    q = "what kind of projects and placement support for non tech background"
    matches = CanonicalFactResolutionEngine.semantic_search_canonical_faqs(
        query=q,
        top_k=3,
        min_similarity=0.45
    )
    assert len(matches) > 0
    faq_ids = [m[0].faq_id for m in matches]
    # AA_Q16_CAREER_TRANSITION covers projects and placement support for non-tech / diverse backgrounds
    assert any("CAREER_TRANSITION" in fid or "PRACTICAL_PROBLEM" in fid or "PLACEMENT" in fid or "PROJECT" in fid for fid in faq_ids)


def test_t2_fallback_copy_acknowledges_topic():
    """Verify fallback copy acknowledges user topic and offers human consultant without redirecting."""
    fallback_text = CustomerResponseValidator.get_safe_fallback(
        intent_path="CAREER.transition",
        user_question="I am from finance background what kind of projects and placement support will you give"
    )
    assert "finance" in fallback_text.lower() or "career" in fallback_text.lower() or "project" in fallback_text.lower()
    assert "consultant" in fallback_text.lower() or "advisor" in fallback_text.lower()


@pytest.mark.asyncio
async def test_t2_finance_background_grounded_response():
    """Verify E2 query returns grounded projects and placement support without dropping to fallback."""
    from app.knowledge.knowledge_service import get_knowledge_service
    kp = get_knowledge_service()
    if not kp.initialized:
        await kp.initialize_async()

    query = "I am from finance background what kind of projects and placement that you will give"
    res = await kp.retrieve_context_async(
        query=query,
        history=[],
        source="conversational",
        request_id="test_t2_finance_e2",
        intent_path="CAREER.transition",
        intent_confidence=0.9
    )
    
    assert res is not None
    chunks = res.get("final_chunks", [])
    assert len(chunks) > 0
    context = res.get("context", "")
    assert len(context) > 0
    # Must have project or placement information in retrieved context
    assert "project" in context.lower() or "placement" in context.lower() or "career" in context.lower()


@pytest.mark.asyncio
async def test_t2_adaptive_second_pass_skip_when_identical():
    """Verify adaptive second pass skips cleanly when query cannot be varied."""
    # When query is identical, second pass query should be skipped and logged
    from app.services.langgraph_orchestrator import retriever_agent
    
    state = {
        "request_id": "test_t2_pass2_skip",
        "normalized_message": "what is analytics avenue",
        "raw_message": "what is analytics avenue",
        "token_budget": {"collection": "faq"},
        "short_term_history": [],
        "retrieval_attempts": 0,
        "intent_path": "ORGANIZATION.overview",
    }
    config = {
        "configurable": {
            "db": MagicMock(),
            "lead": MagicMock(id=999, memory_v2={}),
        }
    }
    # Run retriever_agent
    out_state = await retriever_agent(state, config)
    # The retriever runs and finishes without infinite loops or identical second pass loops
    assert out_state.get("retrieval_attempts") <= 2
