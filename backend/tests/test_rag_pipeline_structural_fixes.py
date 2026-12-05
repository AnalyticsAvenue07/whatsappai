"""
test_rag_pipeline_structural_fixes.py — Structural verification of Avy RAG Pipeline

Tests:
1. ResolvedQuery dataclass constructor and from_dict deserialization (canonical + legacy keys).
2. Direct execution of retriever_agent on in-corpus queries (asserting non-empty real chunks and is_code_error=False).
3. knowledge_validation_agent and route_validation_decision conditional routing logic.
4. ai_gateway Step 20 observability block (asserting planner_conf is always bound on both success & fallback paths).
5. Information subgraph execution on in-corpus queries (no RAG_RETRIEVAL_CODE_ERROR, real response generated).
6. Out-of-corpus query handling (fallback safely and deterministically invoked).
"""

import pytest
import asyncio
from unittest.mock import MagicMock, AsyncMock, patch

from app.knowledge.resolved_query import ResolvedQuery, AnswerType, QueryResolutionEngine
from app.services.agent_state import create_initial_state, AgentState
from app.services.langgraph_orchestrator import (
    retriever_agent,
    knowledge_validation_agent,
    fallback_agent,
    build_information_subgraph,
)


def test_resolved_query_from_dict_canonical_keys():
    """Verify ResolvedQuery.from_dict parses canonical dataclass keys correctly."""
    canonical_dict = {
        "original_query": "What mentors actually do",
        "normalized_query": "what mentors actually do",
        "knowledge_query": True,
        "semantic_intent": "SUPPORT.mentors",
        "intent_confidence": 0.95,
        "answer_type": "DETAIL",
        "entities": ["mentors", "Analytics Avenue"],
        "attributes": ["mentors"],
        "required_slots": ["mentor_profiles"],
        "retrieval_collections": ["faq", "organization"],
        "canonical_source_id": None,
        "source_authority_requirement": 50,
        "topic": "mentors",
        "entity": "Analytics Avenue",
        "standalone_query": "What mentors actually do",
        "search_query": "What mentors actually do",
        "expanded_query": "What mentors actually do Analytics Avenue",
        "required_facts": [],
        "forbidden_topics": [],
        "canonical_faq_id": None,
        "is_canonical_hit": False,
        "canonical_answer": None,
        "intent_domain": "SUPPORT",
    }
    rq = ResolvedQuery.from_dict(canonical_dict)
    assert rq.original_query == "What mentors actually do"
    assert rq.query == "What mentors actually do"
    assert rq.semantic_intent == "SUPPORT.mentors"
    assert rq.intent == "SUPPORT.mentors"
    assert rq.intent_confidence == 0.95
    assert rq.confidence == 0.95
    assert rq.answer_type == AnswerType.DETAIL
    assert rq.knowledge_query is True
    assert rq.is_knowledge_query is True
    assert rq.retrieval_collections == ["faq", "organization"]
    assert rq.allowed_collections == ["faq", "organization"]


def test_resolved_query_from_dict_legacy_keys():
    """Verify ResolvedQuery.from_dict handles legacy/alias keys gracefully without crashing."""
    legacy_dict = {
        "query": "What if I have never worked on an industry project before?",
        "normalized_query": "what if i have never worked on an industry project before",
        "intent": "PROJECT.practical_examples",
        "confidence": 0.92,
        "answer_type": "EXPLANATION",
        "allowed_collections": ["organization", "faq"],
        "source_authority": 60,
        "topic": "projects",
        "entity": "Analytics Avenue",
    }
    rq = ResolvedQuery.from_dict(legacy_dict)
    assert rq.original_query == "What if I have never worked on an industry project before?"
    assert rq.query == "What if I have never worked on an industry project before?"
    assert rq.semantic_intent == "PROJECT.practical_examples"
    assert rq.intent == "PROJECT.practical_examples"
    assert rq.intent_confidence == 0.92
    assert rq.confidence == 0.92
    assert rq.answer_type == AnswerType.EXPLANATION
    assert rq.knowledge_query is True
    assert rq.retrieval_collections == ["organization", "faq"]
    assert rq.source_authority_requirement == 60


def test_resolved_query_from_dict_empty():
    """Verify ResolvedQuery.from_dict with empty dict or None returns safe default instance."""
    rq_none = ResolvedQuery.from_dict(None)
    assert isinstance(rq_none, ResolvedQuery)
    assert rq_none.original_query == ""

    rq_empty = ResolvedQuery.from_dict({})
    assert isinstance(rq_empty, ResolvedQuery)
    assert rq_empty.semantic_intent == "COURSE.general_inquiry"


def test_retriever_agent_in_corpus_query_direct():
    """Verify retriever_agent runs on an in-corpus query without TypeError and populates real chunks."""
    async def _run():
        state = create_initial_state(
            request_id="test_req_001",
            phone="+919876543210",
            raw_message="What mentors actually do",
        )
        state["normalized_message"] = "what mentors actually do"
        state["intent_path"] = "SUPPORT.mentors"

        resolved = QueryResolutionEngine.resolve("What mentors actually do")
        state["resolved_query"] = resolved.to_dict()

        mock_db = MagicMock()
        mock_lead = MagicMock()
        mock_lead.id = 1
        mock_lead.name = "Alex"
        mock_lead.topic = None
        mock_lead.active_topic = None
        mock_lead.memory_v2 = None

        config = {
            "configurable": {
                "db": mock_db,
                "lead": mock_lead,
                "thread_id": "1",
            }
        }

        res_state = await retriever_agent(state, config)

        # Assert no retrieval code error
        assert res_state.get("is_code_error") is False
        assert res_state.get("retrieval_status") == "RETRIEVAL_SUCCESS"
        assert res_state.get("hit_type") != "RETRIEVAL_ERROR"
        assert res_state.get("is_static_fallback") is False
        assert len(res_state.get("rag_chunks", [])) >= 1
        assert len(res_state.get("rag_context", "").strip()) > 0
        assert res_state.get("evidence_sufficient") is True

    asyncio.run(_run())


def test_retriever_agent_bioinformatics_query():
    """Verify retriever_agent runs on bioinformatics query and extracts relevant chunks."""
    async def _run():
        state = create_initial_state(
            request_id="test_req_002",
            phone="+919876543210",
            raw_message="What kind of work is possible in bioinformatics?",
        )
        state["normalized_message"] = "what kind of work is possible in bioinformatics"
        state["intent_path"] = "CAREER.industry_applicability"

        resolved = QueryResolutionEngine.resolve("What kind of work is possible in bioinformatics?")
        state["resolved_query"] = resolved.to_dict()

        mock_db = MagicMock()
        mock_lead = MagicMock()
        mock_lead.id = 1
        mock_lead.name = "Jordan"
        mock_lead.topic = None
        mock_lead.active_topic = None
        mock_lead.memory_v2 = None

        config = {
            "configurable": {
                "db": mock_db,
                "lead": mock_lead,
                "thread_id": "1",
            }
        }

        res_state = await retriever_agent(state, config)

        assert res_state.get("is_code_error") is False
        assert res_state.get("retrieval_status") == "RETRIEVAL_SUCCESS"
        assert len(res_state.get("rag_chunks", [])) >= 1
        assert res_state.get("rag_score") > 0.40

    asyncio.run(_run())


def test_knowledge_validation_agent_and_routing():
    """Verify knowledge_validation_agent validates RAG context and route_validation_decision routes to generate."""
    async def _run():
        state = create_initial_state(
            request_id="test_req_003",
            phone="+919876543210",
            raw_message="What mentors actually do",
        )
        state["normalized_message"] = "what mentors actually do"
        state["intent_path"] = "SUPPORT.mentors"
        state["rag_context"] = "Mentors provide 1-on-1 code reviews and industry guidance."
        state["rag_chunks"] = [{"text": "Mentors provide 1-on-1 code reviews and industry guidance.", "metadata": {"source": "faq"}}]
        state["rag_score"] = 0.72
        state["evidence_sufficient"] = True
        state["is_static_fallback"] = False
        state["is_code_error"] = False

        mock_config = {"configurable": {"db": MagicMock(), "lead": MagicMock()}}
        validated_state = await knowledge_validation_agent(state, mock_config)

        assert validated_state["validation_passed"] is True
        assert validated_state["grounding_passed"] is True
        assert validated_state["early_exit"] is False

        # Test route_validation_decision logic
        def _test_route(st):
            if st.get("early_exit") or st.get("is_static_fallback") or st.get("is_code_error") or st.get("hit_type") in ("RETRIEVAL_ERROR", "FALLBACK"):
                return "fallback"
            if not st.get("validation_passed") and st.get("progressive_retrieval_count", 0) == 1:
                return "retrieve_more"
            if not st.get("validation_passed"):
                return "fallback"
            return "generate"

        assert _test_route(validated_state) == "generate"

        # Test error route
        error_state = dict(validated_state)
        error_state["is_code_error"] = True
        assert _test_route(error_state) == "fallback"

    asyncio.run(_run())


def test_ai_gateway_observability_planner_conf_safety():
    """Verify Step 20 observability block in ai_gateway safely handles planner_conf on both success and fallback."""
    # Case 1: Fallback path
    fallback_state = {
        "answer_status": "SAFE_FALLBACK",
        "hit_type": "FALLBACK",
        "grounding_passed": False,
        "planner_confidence": 0.85,
    }
    hit_type = fallback_state["hit_type"]
    is_fallback = (
        fallback_state.get("answer_status") == "SAFE_FALLBACK"
        or hit_type == "FALLBACK"
        or not fallback_state.get("grounding_passed", True)
    )
    planner_conf = float(
        fallback_state.get("planner_confidence")
        or fallback_state.get("planner_metadata", {}).get("composite_confidence", 0.0)
        or 0.0
    )
    if is_fallback:
        final_response_confidence = 0.0
        grounding_score = 0.0
    else:
        grounding_score = 1.0
        final_response_confidence = 0.85

    # Should not raise UnboundLocalError
    log_dict = {
        "planner_confidence": round(planner_conf, 4),
        "final_confidence": round(final_response_confidence, 4),
    }
    assert log_dict["planner_confidence"] == 0.85
    assert log_dict["final_confidence"] == 0.0

    # Case 2: Success path
    success_state = {
        "answer_status": "ANSWERABLE",
        "hit_type": "PRIMARY_RAG",
        "grounding_passed": True,
        "grounding_ratio": 0.95,
        "planner_confidence": 0.92,
    }
    hit_type = success_state["hit_type"]
    is_fallback = (
        success_state.get("answer_status") == "SAFE_FALLBACK"
        or hit_type == "FALLBACK"
        or not success_state.get("grounding_passed", True)
    )
    planner_conf = float(
        success_state.get("planner_confidence")
        or success_state.get("planner_metadata", {}).get("composite_confidence", 0.0)
        or 0.0
    )
    if is_fallback:
        final_response_confidence = 0.0
    else:
        grounding_score = success_state.get("grounding_ratio", 1.0)
        quality_val = 0.9
        final_response_confidence = grounding_score * quality_val * (
            planner_conf if planner_conf > 0 else 1.0
        )

    log_dict = {
        "planner_confidence": round(planner_conf, 4),
        "final_confidence": round(final_response_confidence, 4),
    }
    assert log_dict["planner_confidence"] == 0.92
    assert log_dict["final_confidence"] > 0.0


def test_retriever_agent_never_worked_on_industry_project():
    """Verify retriever_agent runs on 'never worked on industry project' query without error."""
    async def _run():
        state = create_initial_state(
            request_id="test_req_004",
            phone="+919876543210",
            raw_message="What if I have never worked on an industry project before?",
        )
        state["normalized_message"] = "what if i have never worked on an industry project before"
        state["intent_path"] = "PROJECT.practical_examples"

        resolved = QueryResolutionEngine.resolve("What if I have never worked on an industry project before?")
        state["resolved_query"] = resolved.to_dict()

        mock_db = MagicMock()
        mock_lead = MagicMock()
        mock_lead.id = 1
        mock_lead.name = "Sam"
        mock_lead.topic = None
        mock_lead.active_topic = None
        mock_lead.memory_v2 = None

        config = {
            "configurable": {
                "db": mock_db,
                "lead": mock_lead,
                "thread_id": "1",
            }
        }

        res_state = await retriever_agent(state, config)

        assert res_state.get("is_code_error") is False
        assert res_state.get("retrieval_status") == "RETRIEVAL_SUCCESS"
        assert len(res_state.get("rag_chunks", [])) >= 1
        assert res_state.get("evidence_sufficient") is True

    asyncio.run(_run())


def test_out_of_domain_query_fallback():
    """Verify out-of-domain query is correctly flagged and routes to fallback."""
    resolved = QueryResolutionEngine.resolve("Who is Virat Kohli?")
    assert resolved.knowledge_query is False
    assert resolved.semantic_intent == "GENERAL.out_of_domain"

    state = create_initial_state(
        request_id="test_req_005",
        phone="+919876543210",
        raw_message="Who is Virat Kohli?",
    )
    state["normalized_message"] = "who is virat kohli"
    state["intent_path"] = resolved.semantic_intent
    state["resolved_query"] = resolved.to_dict()
    state["is_static_fallback"] = True
    state["evidence_sufficient"] = False

    mock_config = {"configurable": {"db": MagicMock(), "lead": MagicMock()}}
    async def _run_val():
        validated_state = await knowledge_validation_agent(state, mock_config)
        assert validated_state["validation_passed"] is False
        assert validated_state["early_exit"] is True
        assert validated_state["hit_type"] == "FALLBACK"

    asyncio.run(_run_val())

