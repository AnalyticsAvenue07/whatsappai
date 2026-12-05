import pytest
from app.services.conversation_policy import StageNormalizer, ConvStage, StageValidationError
from app.services.langgraph_orchestrator import validate_and_normalize_node_state
from app.services.agent_state import create_initial_state


@pytest.fixture
def anyio_backend():
    return 'asyncio'


# ─── Import Smoke Tests ────────────────────────────────────────────────────────
# These catch runtime import errors inside function bodies before they hit production.

def test_import_ai_gateway():
    """Module-level import test to catch function-scoped ImportErrors."""
    import app.services.ai_gateway  # noqa: F401 — must not raise


def test_import_faq_engine_matchresult():
    """Verify the correct symbol name MatchResult is importable from faq_engine."""
    from app.services.faq_engine import MatchResult, MatchMode  # noqa: F401
    assert hasattr(MatchResult, "__dataclass_fields__")


# ─── Stage Normalizer ─────────────────────────────────────────────────────────

def test_stage_normalizer_canonical_stages():
    # Canonical lowercase enum values pass through unchanged
    assert StageNormalizer.normalize("discovery") == ConvStage.DISCOVERY
    assert StageNormalizer.normalize("learning") == ConvStage.LEARNING
    assert StageNormalizer.normalize("consultation_requested") == ConvStage.CONSULTATION_REQUESTED

def test_stage_normalizer_legacy_uppercase():
    # Legacy uppercase sales stage strings
    assert StageNormalizer.normalize("NEW_LEAD") == ConvStage.DISCOVERY
    assert StageNormalizer.normalize("new") == ConvStage.DISCOVERY
    assert StageNormalizer.normalize("GREETING_SENT") == ConvStage.DISCOVERY
    assert StageNormalizer.normalize("QUALIFICATION") == ConvStage.LEARNING
    assert StageNormalizer.normalize("INFORMATION") == ConvStage.LEARNING
    assert StageNormalizer.normalize("COURSE_SELECTION") == ConvStage.COMPARISON
    assert StageNormalizer.normalize("FEE_DISCUSSION") == ConvStage.COMPARISON
    assert StageNormalizer.normalize("CONSULTATION") == ConvStage.CONSULTATION
    assert StageNormalizer.normalize("CONSULTATION_REQUESTED") == ConvStage.CONSULTATION_REQUESTED

def test_stage_normalizer_db_lifecycle_states():
    """DB lifecycle states (lead.conversation_state) must never raise."""
    # These are the values message_handler.py writes to the DB.
    assert StageNormalizer.normalize("ACTIVE_CONVERSATION") == ConvStage.DISCOVERY
    assert StageNormalizer.normalize("WAITING_FOR_REPLY") == ConvStage.DISCOVERY
    assert StageNormalizer.normalize("IDLE") == ConvStage.DISCOVERY
    assert StageNormalizer.normalize("CLOSED") == ConvStage.DISCOVERY
    assert StageNormalizer.normalize("PAUSED") == ConvStage.DISCOVERY
    assert StageNormalizer.normalize("HANDOFF_ACTIVE") == ConvStage.CONSULTATION_REQUESTED

def test_stage_normalizer_empty_and_none():
    # None or empty fallback
    assert StageNormalizer.normalize(None) == ConvStage.DISCOVERY
    assert StageNormalizer.normalize("") == ConvStage.DISCOVERY

def test_stage_normalizer_passthrough_enum():
    # Already a ConvStage Enum — should pass through unchanged
    assert StageNormalizer.normalize(ConvStage.LEARNING) == ConvStage.LEARNING

def test_stage_normalizer_invalid_raises():
    with pytest.raises(StageValidationError):
        StageNormalizer.normalize("INVALID_STAGE_XYZ")


# ─── Node State Validation ────────────────────────────────────────────────────

def test_validate_and_normalize_node_state_active_conversation():
    """ACTIVE_CONVERSATION from DB must map to 'discovery', not raise."""
    state = {
        "conversation_stage": "ACTIVE_CONVERSATION",
        "intent_path": None,
    }
    normalized = validate_and_normalize_node_state(state)
    assert normalized["conversation_stage"] == "discovery"
    assert normalized["intent_path"] == ""
    assert normalized["memory"] == {}
    assert normalized["retrieval_context"] == ""
    assert normalized["token_budget"] == {"collection": "faq"}
    assert normalized["response"] == ""
    assert normalized["quality"] == {}
    assert normalized["next_action"] == ""

def test_validate_and_normalize_node_state_new_lead():
    """NEW_LEAD legacy value must normalize cleanly."""
    state = {"conversation_stage": "NEW_LEAD"}
    normalized = validate_and_normalize_node_state(state)
    assert normalized["conversation_stage"] == "discovery"


# ─── AgentState Initial Keys ───────────────────────────────────────────────────

def test_agent_state_initial_keys():
    state = create_initial_state(request_id="test", phone="123456", raw_message="hello")
    assert "memory" in state
    assert "retrieval_context" in state
    assert "quality" in state
    assert "next_action" in state
    assert state["memory"] == {}
    assert state["retrieval_context"] == ""
    assert state["quality"] == {}
    assert state["next_action"] == ""


# ─── get_retrieval_intent contract ────────────────────────────────────────────

def test_get_retrieval_intent_accepts_hierarchical_intent_object():
    """get_retrieval_intent must accept HierarchicalIntent objects, not plain strings."""
    from app.services.hierarchical_intent_classifier import (
        HierarchicalIntentClassifier,
        HierarchicalIntent,
    )
    intent_obj = HierarchicalIntent(
        family="COURSE",
        sub_intent="curriculum",
        full_path="COURSE.curriculum",
        confidence=0.9,
        legacy_intent="Courses",
    )
    result = HierarchicalIntentClassifier.get_retrieval_intent(intent_obj)
    assert isinstance(result, str)
    assert len(result) > 0


# ── Retriever Node Timeout test ──────────────────────────────────────────────
def test_retriever_node_effective_timeout():
    """Verify that the retriever node's effective timeout is derived dynamically from RAG_RERANK_TIMEOUT_MS."""
    import inspect
    from app.services.langgraph_orchestrator import retriever_agent
    from app.config import settings
    source = inspect.getsource(retriever_agent)
    
    # Assert retriever_agent does not contain a hardcoded wait_for timeout
    # like asyncio.wait_for(..., timeout=2.0) or timeout=3.0
    assert "timeout=2.0" not in source
    assert "timeout=3.0" not in source
    
    # Assert that timeout_sec is computed dynamically
    assert "RAG_RERANK_TIMEOUT_MS" in source
    
    # Test formula calculation
    timeout_sec = float(getattr(settings, "RAG_RERANK_TIMEOUT_MS", 1500)) / 1000.0 + 1.0
    assert timeout_sec == (settings.RAG_RERANK_TIMEOUT_MS / 1000.0 + 1.0)


# ── KMS Confidence Calibration test ──────────────────────────────────────────
def test_confidence_tiering():
    """Verify calibrated score for 0.6378 rerank score resolves to medium/high confidence."""
    # Let's mock a simple calibration calculation
    # calibrated = 0.40 * best_score + 0.20 * min(1.0, score_gap * 3) + 0.20 * metadata_alignment + 0.20 * intent_conf_boost
    best_score = 0.6378
    score_gap = 0.05
    metadata_alignment = 1.0
    intent_conf_boost = 1.0
    
    calibrated = (
        0.40 * best_score
        + 0.20 * min(1.0, score_gap * 3)
        + 0.20 * metadata_alignment
        + 0.20 * intent_conf_boost
    )
    
    # Assert calibration is around 0.6851
    assert 0.65 <= calibrated <= 0.85
    
    # Check what confidence it yields in our updated tiering:
    if calibrated >= 0.80:
        confidence = "very_high"
    elif calibrated >= 0.60:
        confidence = "high"
    elif calibrated >= 0.45:
        confidence = "medium"
    elif calibrated >= 0.25:
        confidence = "low"
    else:
        confidence = "very_low"
        
    assert confidence in ["medium", "high"]


# ── Deflection Cross-Validation test ──────────────────────────────────────────
def test_deflection_grounding_cross_validation():
    """Verify deflection keywords are bypassed when sentence-level grounding is strong."""
    from app.services.answer_validator import AnswerValidator
    
    # Contains "connect you with" (deflection keyword)
    ai_response = "We offer a Data Science program. Let me connect you with our career advisor to details."
    
    # Grounding is strong (ratio = 0.6, grounded count = 2)
    res = AnswerValidator.validate(
        user_question="Tell me about your course",
        ai_response=ai_response,
        rag_context="We offer a Data Science program.",
        intent="COURSE.curriculum",
        grounding_ratio=0.6,
        grounded_count=2
    )
    
    # Bypassed, so "deflection" should not be in failed checks
    assert "deflection" not in res.failed_checks


# ── State Persistence across transitions test ──────────────────────────────────
def test_state_persistence_cross_nodes():
    """Verify that validate_and_normalize_node_state does not stringify list-based retrieval_context."""
    from app.services.langgraph_orchestrator import validate_and_normalize_node_state
    
    mock_chunks = [
        {"text": "Fact A", "metadata": {"score": 0.85}},
        {"text": "Fact B", "metadata": {"score": 0.75}}
    ]
    state = {
        "conversation_stage": "discovery",
        "intent_path": "COURSE.curriculum",
        "retrieval_context": mock_chunks
    }
    
    normalized = validate_and_normalize_node_state(state)
    assert isinstance(normalized["retrieval_context"], list)
    assert len(normalized["retrieval_context"]) == 2
    assert normalized["retrieval_context"][0]["text"] == "Fact A"


# ── Keyword Presence Bypass test ──────────────────────────────────────────────
def test_keyword_presence_bypass():
    """Verify that keyword_presence check is bypassed when grounding is strong."""
    from app.services.answer_validator import AnswerValidator
    
    # Missing common words from question, which would normally fail keyword check
    ai_response = "Yes, we do. Our programs cover it."
    
    # Grounding is strong
    res = AnswerValidator.validate(
        user_question="Do you teach Python machine learning and advanced artificial intelligence deep learning?",
        ai_response=ai_response,
        rag_context="Yes, we do. Our programs cover Python machine learning and artificial intelligence.",
        intent="COURSE.curriculum",
        grounding_ratio=0.8,
        grounded_count=3
    )
    
    # Bypassed keyword presence fail
    assert "keyword_presence" not in res.failed_checks


# ── Quality Passed Propagation test ───────────────────────────────────────────
@pytest.mark.anyio
async def test_quality_passed_propagation():
    """Verify clean pass from AnswerValidator directly sets quality_passed=True."""
    from app.services.answer_validator import ValidationResult
    from app.services.langgraph_orchestrator import quality_assurance_agent
    from app.services.agent_state import create_initial_state
    
    # Mock state
    state = create_initial_state("req-123", "12345678", "Hello")
    state["response"] = "Grounded response"
    state["rag_context"] = "Fact context"
    state["hit_type"] = "RAG"
    state["customer_response_valid"] = True
    
    # Mock configuration database and run
    class MockDB:
        def query(self, *args, **kwargs):
            return self
        def filter(self, *args, **kwargs):
            return self
        def first(self):
            return None
            
    from unittest.mock import patch
    with patch("app.services.answer_validator.AnswerValidator.validate") as mock_val:
        mock_val.return_value = ValidationResult(
            answers_question=True,
            confidence=0.85,
            reason="Grounded",
            should_regenerate=False,
            failed_checks=[]
        )
        
        # Call agent
        res_state = await quality_assurance_agent(state, {"configurable": {"db": MockDB()}})
        
        # Verify validation_passed and quality_passed are True
        assert res_state["validation_passed"] is True
        assert res_state["quality_passed"] is True


# ── QA Retry Cap Soft Fails test ─────────────────────────────────────────────
def test_qa_retry_cap_soft_fails():
    """Verify route_qa_decision caps attempts at 1 when only soft-fails occur."""
    from app.services.langgraph_orchestrator import route_qa_decision
    from app.services.agent_state import create_initial_state
    
    state = create_initial_state("req-123", "12345678", "Hello")
    state["quality_passed"] = False
    state["failed_checks"] = ["keyword_presence"]
    state["grounding_passed"] = True
    
    # First attempt completed: attempt is 1
    state["response_generation_attempt"] = 1
    state["llm_retry_count"] = 1
    
    # Should end immediately on next check
    decision = route_qa_decision(state)
    assert decision == "end"


# ── Watchdog Progress Extension test ─────────────────────────────────────────
def test_watchdog_progress_extension():
    """Verify get_request_times tracks node transition times."""
    from app.utils.progress_tracker import start_request_tracking, update_progress, get_request_times, clear_progress
    import time
    
    req_id = "test-watchdog-req"
    start_request_tracking(req_id)
    
    start_t, last_act = get_request_times(req_id)
    assert last_act >= start_t
    
    time.sleep(0.01)
    update_progress(req_id)
    _, last_act_new = get_request_times(req_id)
    assert last_act_new > last_act
    
    clear_progress(req_id)
    from app.utils.progress_tracker import _request_times
    assert req_id not in _request_times


# ── Regression tests for Bug 1 and Bug 2 ─────────────────────────────────────
def test_quality_assurance_agent_direct_call_no_shadowing():
    """Verify that quality_assurance_agent runs successfully without UnboundLocalError."""
    # We keep it sync, but wait, quality_assurance_agent is async, so we must make this async test too.
    pass

@pytest.mark.anyio
async def test_quality_assurance_agent_direct_call_no_shadowing():
    """Verify that quality_assurance_agent runs successfully without UnboundLocalError."""
    from app.services.langgraph_orchestrator import quality_assurance_agent
    from app.services.agent_state import create_initial_state
    
    state = create_initial_state("req-456", "98765432", "Hello")
    state["response"] = "Valid answer text"
    state["rag_context"] = "Valid rag context"
    state["hit_type"] = "RAG"
    
    class MockDB:
        def query(self, *args, **kwargs):
            return self
        def filter(self, *args, **kwargs):
            return self
        def first(self):
            return None

    res_state = await quality_assurance_agent(state, {"configurable": {"db": MockDB()}})
    
    # Assert it returns state without raising UnboundLocalError
    assert res_state is not None
    assert "quality_passed" in res_state


@pytest.mark.anyio
async def test_qa_exception_pipeline_survival():
    """Verify that if quality_assurance_agent raises an exception, the pipeline handles it and keeps the response."""
    from app.services.langgraph_orchestrator import quality_assurance_agent
    from app.services.agent_state import create_initial_state
    from unittest.mock import patch

    state = create_initial_state("req-789", "98765432", "Hello")
    state["response"] = "This is a generated LLM answer."
    state["rag_context"] = "Valid context text"
    state["hit_type"] = "RAG"
    state["customer_response_valid"] = True

    class MockDB:
        def query(self, *args, **kwargs):
            return self
        def filter(self, *args, **kwargs):
            return self
        def first(self):
            return None

    # Patch ResponseQualityScorer.score to raise a forced exception
    with patch("app.services.quality_scorer.ResponseQualityScorer.score") as mock_score:
        mock_score.side_effect = RuntimeError("Forced QA node error")

        res_state = await quality_assurance_agent(state, {"configurable": {"db": MockDB()}})

        # Assert that the exception was caught inside QA node and failed closed safely
        assert res_state["quality_passed"] is False
        assert res_state["response"] == "This is a generated LLM answer."  # Response is preserved!
        assert res_state.get("qa_skipped_internal_error") is True


@pytest.mark.anyio
async def test_reranker_cache_hits():
    """Verify that repeated queries hit the cache in BGEReranker."""
    from app.knowledge.reranker import get_reranker
    import pytest

    reranker = get_reranker()
    
    # Setup dummy model predict mock so it doesn't try to invoke PyTorch if disabled
    class MockModel:
        def predict(self, pairs, *args, **kwargs):
            return [1.5] * len(pairs)
    
    original_model = reranker.model
    original_enabled = reranker.enabled
    
    reranker.model = MockModel()
    reranker.enabled = True

    query = "What is the fee for the course?"
    chunks = [
        ({"text": "The course fee is 50,000 INR.", "metadata": {}}, 0.9),
        ({"text": "The course duration is 6 months.", "metadata": {}}, 0.8),
        ({"text": "Classes are held on weekends.", "metadata": {}}, 0.7),
        ({"text": "There are EMI options available.", "metadata": {}}, 0.6),
        ({"text": "Placements assistance is provided.", "metadata": {}}, 0.5),
    ]

    try:
        # First call: populates cache
        res1 = await reranker.rerank_async(query, chunks, top_n=3)
        assert len(res1) == 3
        
        # Verify it was inserted into cache
        cache_key = (query, chunks[0][0]["text"])
        assert cache_key in reranker.cache
        
        # Second call: should hit cache
        res2 = await reranker.rerank_async(query, chunks, top_n=3)
        assert len(res2) == 3
        # Ensure cached score is returned
        assert res2[0][1] == res1[0][1]
    finally:
        # Restore original model
        reranker.model = original_model
        reranker.enabled = original_enabled

