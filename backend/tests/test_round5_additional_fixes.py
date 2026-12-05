import pytest
import time
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy.orm import Session
from app.models import Lead
from app.services.ai_gateway import AIGateway
from app.services.memory_manager import MultiLevelMemoryManager
from app.services.consultation_handler import ConsultationHandler
from app.services.recommendation_engine import CareerRecommendationEngine
from app.config import settings

@pytest.fixture
def anyio_backend():
    return 'asyncio'

@pytest.mark.anyio
async def test_career_course_recommendation_flow():
    """Verify that calling the course recommendation path returns the roadmap and sets dialogue pending state."""
    lead = Lead(
        id=999,
        phone="919999999997",
        name="Deepak Raj",
        awaiting_response=False,
        conversation_state="ACTIVE_CONVERSATION",
        data={},
        memory_v2={}
    )
    
    db = MagicMock(spec=Session)
    
    # Setup mock side effect for recommendation agent
    async def mock_recommendation_invoke(input_state, config):
        lead_obj = config["configurable"]["lead"]
        lead_obj.memory_v2 = {
            "dialogue_state": {
                "awaiting_confirmation": True,
                "pending_action": "consultation",
                "pending_topic": "course_recommendation"
            }
        }
        return {
            "response": "Based on your background, here is my recommended learning path: Data Engineering + Generative AI Program...",
            "intent_path": "CAREER.course_recommendation",
            "early_exit_reason": "COMPLETED",
            "cta_type": "soft",
            "consultation_requested_this_turn": False
        }
        
    mock_orchestrator = MagicMock()
    mock_orchestrator.ainvoke = AsyncMock(side_effect=mock_recommendation_invoke)
    
    with patch("app.services.langgraph_orchestrator.get_langgraph_orchestrator", return_value=mock_orchestrator):
        with patch("app.services.lifecycle.MessageLifecycleTracker.update_lifecycle"), \
             patch("app.services.ai_gateway.get_ab_tracker"), \
             patch("app.services.ai_gateway.save_trace"), \
             patch("app.services.ai_gateway.get_knowledge_provider"):
            
            ai_response = await AIGateway.process_message(
                db=db,
                lead=lead,
                message="This is Deepak Raj and I am a Quality Engineer in Manufacturing. Which course would you recommend?",
                message_id="msg999",
                request_id="req999",
                channel="whatsapp"
            )
            
            assert "Data Engineering + Generative AI Program" in ai_response.response
            assert lead.memory_v2.get("dialogue_state", {}).get("awaiting_confirmation") is True
            assert lead.memory_v2.get("dialogue_state", {}).get("pending_action") == "consultation"


@pytest.mark.anyio
async def test_dialogue_state_resumption_yes():
    """Verify that when dialogue_state has pending action 'consultation', a 'Yes' replies triggers consultation handoff."""
    # Setup lead in pending state
    lead = Lead(
        id=998,
        phone="919999999996",
        name="Resuming Lead",
        awaiting_response=False,
        conversation_state="ACTIVE_CONVERSATION",
        data={},
        memory_v2={
            "dialogue_state": {
                "awaiting_confirmation": True,
                "pending_action": "consultation",
                "pending_topic": "course_recommendation"
            }
        }
    )
    
    db = MagicMock(spec=Session)
    
    async def mock_resume_invoke(input_state, config):
        lead_obj = config["configurable"]["lead"]
        lead_obj.consultation_requested = True
        lead_obj.memory_v2 = {
            "dialogue_state": {
                "awaiting_confirmation": False,
                "pending_action": None,
                "pending_topic": None
            }
        }
        return {
            "response": "Thank you! Our consultant will reach you shortly.",
            "intent_path": "SUPPORT.consultation",
            "early_exit_reason": "COMPLETED",
            "cta_type": "none",
            "consultation_requested_this_turn": True
        }
        
    mock_orchestrator = MagicMock()
    mock_orchestrator.ainvoke = AsyncMock(side_effect=mock_resume_invoke)
    
    with patch("app.services.langgraph_orchestrator.get_langgraph_orchestrator", return_value=mock_orchestrator):
        with patch("app.services.lifecycle.MessageLifecycleTracker.update_lifecycle"), \
             patch("app.services.ai_gateway.get_ab_tracker"), \
             patch("app.services.ai_gateway.save_trace"), \
             patch("app.services.ai_gateway.get_knowledge_provider"):
            
            ai_response = await AIGateway.process_message(
                db=db,
                lead=lead,
                message="Yes",
                message_id="msg998",
                request_id="req998",
                channel="whatsapp"
            )
            
            assert ai_response.consultation_requested is True
            assert lead.memory_v2.get("dialogue_state", {}).get("awaiting_confirmation") is False


@pytest.mark.anyio
async def test_interest_scoring_increment():
    """Verify that calling multiple course interest topics increments interest score up to 100."""
    lead = Lead(
        id=997,
        phone="919999999995",
        name="Scoring Lead",
        memory_v2={}
    )
    db = MagicMock(spec=Session)
    
    memory_mgr = MultiLevelMemoryManager.from_lead(lead)
    
    # 1. Check fee topic (+20)
    memory_mgr.crm.update_interest_score("ENROLLMENT.fees", "How much are the fees?")
    assert memory_mgr.crm.interest_score == 20
    assert "fees" in memory_mgr.crm.scored_topics
    
    # 2. Check projects topic (+15)
    memory_mgr.crm.update_interest_score("PROJECT.list", "What projects do you offer?")
    assert memory_mgr.crm.interest_score == 35
    assert "projects" in memory_mgr.crm.scored_topics
    
    # 3. Check strong interest phrasing (+30)
    memory_mgr.crm.update_interest_score("GREETING", "I want to join the data engineering program")
    assert memory_mgr.crm.interest_score == 65
    assert "strong_interest" in memory_mgr.crm.scored_topics
    
    # 4. Check consultation intent (+100)
    memory_mgr.crm.update_interest_score("SUPPORT.consultation", "Book a consultation call")
    assert memory_mgr.crm.interest_score == 100
