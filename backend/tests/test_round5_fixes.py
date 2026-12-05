import pytest
import time
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy.orm import Session
from app.services.ai_gateway import AIGateway
from app.services.langgraph_orchestrator import NODE_TIMEOUTS
from app.services.topic_tracker import ConversationTopicTracker
from app.services.consultation_handler import ConsultationHandler
from app.models import Lead
from app import schemas
from app.config import settings

@pytest.fixture
def anyio_backend():
    return 'asyncio'

def test_dynamic_retriever_timeout():
    """Verify that retriever_agent timeout dynamically tracks RAG_RERANK_TIMEOUT_MS."""
    # Default rerank timeout: 5000ms. retriever budget should be 5 + 1.5 = 6.5s
    settings.RAG_RERANK_TIMEOUT_MS = 5000
    assert NODE_TIMEOUTS.get("retriever_agent") == 6.5
    assert NODE_TIMEOUTS["retriever_agent"] == 6.5

    # Change to 2000ms. retriever budget should be 2 + 1.5 = 3.5s
    settings.RAG_RERANK_TIMEOUT_MS = 2000
    assert NODE_TIMEOUTS.get("retriever_agent") == 3.5
    assert NODE_TIMEOUTS["retriever_agent"] == 3.5

    # Restore to default
    settings.RAG_RERANK_TIMEOUT_MS = 5000


@pytest.mark.anyio
async def test_yes_context_continuity():
    """Verify that a confirmation 'yes' from a lead with awaiting_response is expanded contextually."""
    # Setup mock lead
    lead = Lead(
        id=123,
        phone="919999999999",
        name="Test Lead",
        awaiting_response=True,
        conversation_state="ACTIVE_CONVERSATION",
        data={"topic_tracker": {"awaiting_topic": "course_structure_duration"}},
        memory_v2={}
    )

    # Setup mock DB session
    db = MagicMock(spec=Session)

    # Mock process_message_internal or its inner steps to avoid hitting real APIs
    mock_orchestrator = MagicMock()
    mock_orchestrator.ainvoke = AsyncMock(return_value={
        "response": "Here is more details about course structure and duration.",
        "intent_path": "COURSE.curriculum",
        "early_exit_reason": "COMPLETED",
        "cta_type": "none"
    })

    with patch("app.services.langgraph_orchestrator.get_langgraph_orchestrator", return_value=mock_orchestrator):
        with patch("app.services.lifecycle.MessageLifecycleTracker.update_lifecycle"), \
             patch("app.services.ai_gateway.get_ab_tracker"), \
             patch("app.services.ai_gateway.save_trace"), \
             patch("app.services.ai_gateway.get_knowledge_provider"):
            
            ai_response = await AIGateway.process_message(
                db=db,
                lead=lead,
                message="Yes",
                message_id="msg123",
                request_id="req123",
                channel="whatsapp"
            )

            # Assertions
            # The input_state passed to orchestrator should contain normalized_message with expanded query
            assert mock_orchestrator.ainvoke.call_count == 1
            passed_state = mock_orchestrator.ainvoke.call_args[0][0]
            assert "Yes - tell me more about the course structure and duration" in passed_state["normalized_message"]

            # After processing, awaiting_response should be set back to False in lead object
            assert lead.awaiting_response is False
            assert lead.data["topic_tracker"]["awaiting_topic"] == ""


@pytest.mark.anyio
async def test_buyer_intent_consultation_handoff():
    """Verify that expressing direct interest triggers sales routing, bypasses booking link, and setting consultation requested status."""
    # Setup mock lead
    lead = Lead(
        id=456,
        phone="919999999998",
        name="Interested Lead",
        awaiting_response=False,
        conversation_state="ACTIVE_CONVERSATION",
        data={},
        memory_v2={}
    )

    db = MagicMock(spec=Session)

    mock_orchestrator = MagicMock()
    mock_orchestrator.ainvoke = AsyncMock(return_value={
        "response": "A Senior Data Consultant will be contacting you shortly.",
        "intent_path": "SUPPORT.consultation",
        "early_exit_reason": "COMPLETED",
        "cta_type": "none",
        "consultation_requested_this_turn": True
    })

    with patch("app.services.langgraph_orchestrator.get_langgraph_orchestrator", return_value=mock_orchestrator):
        with patch("app.services.lifecycle.MessageLifecycleTracker.update_lifecycle"), \
             patch("app.services.ai_gateway.get_ab_tracker"), \
             patch("app.services.ai_gateway.save_trace"), \
             patch("app.services.ai_gateway.get_knowledge_provider"):
            
            ai_response = await AIGateway.process_message(
                db=db,
                lead=lead,
                message="I am interested, please speak to a consultant",
                message_id="msg456",
                request_id="req456",
                channel="whatsapp"
            )

            # Assert consultation_requested is set on the response
            assert ai_response.consultation_requested is True
            assert "Senior Data Consultant" in ai_response.response
            assert "razorpay" not in ai_response.response.lower() # No booking link
