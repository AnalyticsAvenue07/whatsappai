import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy.orm import Session
from app.models import Lead
from app.services.agent_state import create_initial_state
from app.services.langgraph_orchestrator import retriever_agent, knowledge_validation_agent, fallback_agent
from app.services.outbound_queue import OutboundQueue
from app.services.ai_gateway import trigger_failure_handoff

@pytest.fixture
def anyio_backend():
    return 'asyncio'

def test_split_multi_intent_query_import_and_execution():
    """Verify that split_multi_intent_query is imported and splits queries correctly."""
    from app.knowledge.knowledge_service import split_multi_intent_query
    
    query = "Explain me what are all the projects you have done and need to know which project i will be doing after completion of course"
    parts = split_multi_intent_query(query)
    assert len(parts) > 0
    # Ensure it normalized text and split on transitions
    assert any("projects you have done" in p for p in parts)

def test_outbound_queue_depth_accessors():
    """Verify that OutboundQueue has get_queue_depth and qsize methods."""
    oq = OutboundQueue()
    assert oq.get_queue_depth() == 0
    assert oq.qsize() == 0

    # Add a mock task to verify depth changes
    oq._priority_queue.append((1, 1, "whatsapp", {}, "req123", "task_key"))
    assert oq.get_queue_depth() == 1
    assert oq.qsize() == 1

@pytest.mark.anyio
async def test_retrieval_attempts_limit_and_routing():
    """Verify that retrieval_attempts increments and caps progressive retrieval, setting early_exit."""
    state = create_initial_state(request_id="req123", phone="919999999999", raw_message="test query")
    state["normalized_message"] = "test query"
    state["rag_score"] = 0.0  # Force validation failure

    config = {
        "configurable": {
            "db": MagicMock(spec=Session),
            "lead": Lead(id=1, name="Test", phone="919999999999")
        }
    }

    # Mock get_knowledge_provider in orchestrator module
    mock_kp = MagicMock()
    mock_kp.retrieve_context_async = AsyncMock(return_value={
        "context": "unrelated content",
        "final_chunks": [{"text": "unrelated", "metadata": {}}],
        "confidence": "low",
        "metrics": {"best_similarity_score": 0.0}
    })

    with patch("app.services.langgraph_orchestrator.get_knowledge_provider", return_value=mock_kp), \
         patch("app.services.langgraph_orchestrator.get_topic_tracker", return_value=None):
        
        # 1. First retriever run (increments retrieval_attempts to 1)
        state = await retriever_agent(state, config)
        assert state["retrieval_attempts"] == 1

        # 2. First validation run (low rag_score, sets progressive_retrieval_count to 1, validation_passed = False)
        state = await knowledge_validation_agent(state, config)
        assert state["progressive_retrieval_count"] == 1
        assert state.get("early_exit") is not True

        # 3. Second retriever run (increments retrieval_attempts to 2)
        state = await retriever_agent(state, config)
        assert state["retrieval_attempts"] == 2

        # 4. Second validation run (attempts >= 2 -> early_exit = True, MAX_RETRIEVAL_ATTEMPTS_REACHED)
        state = await knowledge_validation_agent(state, config)
        assert state["early_exit"] is True
        assert state["early_exit_reason"] == "MAX_RETRIEVAL_ATTEMPTS_REACHED"
        assert state["quality_passed"] is False
        assert state["grounding_passed"] is False

@pytest.mark.anyio
async def test_trigger_failure_handoff_updates_db_and_sends_alert():
    """Verify trigger_failure_handoff updates database correctly and fires updates alert."""
    db = MagicMock(spec=Session)
    lead = Lead(id=777, name="Handoff Lead", phone="918888888888", data={}, status="NEW", conversation_state="NEW")

    mock_queue = MagicMock()

    with patch("app.services.outbound_queue.get_outbound_queue", return_value=mock_queue), \
         patch("app.crud.update_conversation_state") as mock_crud_state:
        
        await trigger_failure_handoff(
            db=db,
            lead=lead,
            request_id="req-failure-999",
            query="Tell me about AI",
            reason="EXPLICIT_CONSULTANT_REQUEST"
        )

        # Database assertions
        assert lead.status == "needs_human_followup"
        assert lead.handoff_active is True
        assert lead.handoff_reason == "EXPLICIT_CONSULTANT_REQUEST"
        assert lead.conversation_state == "HANDOFF_ACTIVE"
        assert lead.data["last_failure"]["request_id"] == "req-failure-999"
        assert lead.data["last_failure"]["query"] == "Tell me about AI"
        
        # CRUD/Commit assertions
        mock_crud_state.assert_called_once_with(db, 777, "HANDOFF_ACTIVE")
        db.commit.assert_called_once()

        # WhatsApp alert enqueued assertion
        assert mock_queue.push.call_count == 1
        called_payload = mock_queue.push.call_args[0][1]
        assert "req-failure-999" in called_payload["message"]
        assert "EXPLICIT_CONSULTANT_REQUEST" in called_payload["message"]
