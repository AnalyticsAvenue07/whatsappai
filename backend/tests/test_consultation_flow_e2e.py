import sys
import os
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure backend on path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.database import Base
from app import models, crud
from app.services.message_handler import MessageHandler
from app.services.outbound_queue import get_outbound_queue

TEST_DATABASE_URL = "sqlite:///test_temp.db"

# Simple custom helper classes for serializable mock data
class MockMessage:
    def __init__(self, content):
        self.content = content

class MockChoice:
    def __init__(self, content):
        self.message = MockMessage(content)

class MockUsage:
    def __init__(self, prompt, completion, total):
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.total_tokens = total

class MockCompletion:
    def __init__(self, content):
        self.choices = [MockChoice(content)]
        self.usage = MockUsage(5, 5, 10)

class MockGroundingRes:
    def __init__(self):
        self.passed = True
        self.grounding_ratio = 1.0
        self.grounded_sentences = 1

class MockAnswerRes:
    def __init__(self):
        self.answers_question = True
        self.failed_checks = []

@pytest.fixture
def anyio_backend():
    return 'asyncio'

@pytest.fixture(scope="function")
def test_db():
    engine = create_engine(TEST_DATABASE_URL, connect_args={"check_same_thread": False})
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    
    # Drop all first if exists to ensure clean state, then create
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    
    try:
        yield TestingSessionLocal
    finally:
        # Close and drop tables
        Base.metadata.drop_all(bind=engine)
        engine.dispose()
        # Delete file if exists
        try:
            if os.path.exists("test_temp.db"):
                os.remove("test_temp.db")
        except Exception:
            pass

@pytest.mark.anyio
async def test_consultation_flow_e2e(test_db):
    # Patch SessionLocal on the database module and all modules where it is imported at the module level
    with patch("app.database.SessionLocal", new=test_db), \
         patch("app.services.langgraph_orchestrator.SessionLocal", new=test_db), \
         patch("app.services.outbound_queue.SessionLocal", new=test_db):
        
        # 1. Create a lead in the mock DB
        db = test_db()
        lead = models.Lead(
            lead_id="test_lead_99",
            name="Alice Smith",
            phone="919999999999",
            email="alice@example.com",
            status="Fresh Lead",
            source="whatsapp",
            welcome_whatsapp_sent=True,
            conversation_state="ACTIVE_CONVERSATION"
        )
        db.add(lead)
        db.commit()
        db.refresh(lead)
        db.close()

        # 2. Mock external services: WhatsAppService and Groq client
        mock_whatsapp = MagicMock()
        mock_whatsapp.send_to_phone = AsyncMock(return_value={"success": True})
        mock_whatsapp.send_to_group_safe = AsyncMock(return_value={"success": True})
        
        mock_client = MagicMock()
        mock_completion = MockCompletion("Here is the syllabus for the Python course.")
        mock_client.chat.completions.create = AsyncMock(return_value=mock_completion)

        # Mock knowledge provider
        mock_kp = MagicMock()
        mock_kp.initialized = True
        mock_kp.embed_service = MagicMock()
        # Mock embed_queries to return a real serializable list of floats instead of a MagicMock
        mock_kp.embed_service.embed_queries = MagicMock(return_value=[[0.1] * 1024])
        
        mock_retrieval_res = {
            "context": "Syllabus details: The course includes Python, SQL, and data engineering.",
            "final_chunks": [{"text": "Syllabus details: Python, SQL", "metadata": {"source": "curriculum"}}],
            "confidence": "high",
            "metrics": {
                "best_similarity_score": 0.99
            },
            "is_static_fallback": False
        }
        mock_kp.retrieve_context_async = AsyncMock(return_value=mock_retrieval_res)
        mock_kp.retrieve_context = MagicMock(return_value=mock_retrieval_res)

        # Mock validators using helper classes
        mock_grounding_res = MockGroundingRes()
        mock_answer_res = MockAnswerRes()

        # Clear outbound queue first
        queue = get_outbound_queue()
        queue._priority_queue.clear()

        with patch("app.services.whatsapp_service.WhatsAppService", return_value=mock_whatsapp), \
             patch("app.services.ai_service._get_async_groq_client", return_value=mock_client), \
             patch("app.services.ai_service.call_gpt_oss_sync", return_value=mock_completion), \
             patch("app.services.message_handler.MessageHandler.whatsapp_service", mock_whatsapp), \
             patch("app.services.langgraph_orchestrator.get_knowledge_provider", return_value=mock_kp), \
             patch("app.services.grounding_validator.GroundingValidator.validate", return_value=mock_grounding_res), \
             patch("app.services.answer_validator.AnswerValidator.validate", return_value=mock_answer_res):

            # 3. Simulate first message: buying intent/consultation query
            customer_msg = "Could you schedule a call with the consultant?"
            await MessageHandler.process_incoming_message(
                from_number="919999999999",
                message=customer_msg,
                phone="919999999999",
                message_id="msg_123",
                request_id="req_test_1"
            )

            # 4. Assert client response in the outbound queue is correct
            queued_items = [item[3] for item in queue._priority_queue]
            
            # Check for AI reply to candidate
            ai_replies = [item for item in queued_items if item.get("message_type") == "AI_REPLY"]
            assert len(ai_replies) == 1
            ai_reply = ai_replies[0]
            assert ai_reply["phone"] == "919999999999"
            assert "reach out" in ai_reply["message"].lower()
            assert "senior consultant" in ai_reply["message"].lower()
            assert "available" in ai_reply["message"].lower()

            # Check for group notification
            crm_notifications = [item for item in queued_items if item.get("message_type") == "CRM_NOTIFICATION"]
            assert len(crm_notifications) == 1
            crm_notification = crm_notifications[0]
            
            # Check 10 required fields in the CRM notification
            msg_text = crm_notification["message"]
            assert "Alice Smith" in msg_text
            assert "919999999999" in msg_text
            assert "alice@example.com" in msg_text
            assert "CONSULTATION" in msg_text
            assert "Buying Intent" in msg_text
            assert "SUPPORT.consultation" in msg_text
            assert "Conversation Summary" in msg_text
            assert "IST" in msg_text
            assert "msg_123" in msg_text or "req_test_1" in msg_text

            # Check lead state was updated to interested and conversation state to CONSULTATION
            db = test_db()
            updated_lead = db.query(models.Lead).filter_by(lead_id="test_lead_99").first()
            assert updated_lead.status == "interested"
            assert updated_lead.conversation_state == "CONSULTATION"
            assert updated_lead.consultation_requested is True
            db.close()

            # 5. Simulate second message: Curriculum / FAQ question (continue conversation normally)
            queue._priority_queue.clear()
            
            await MessageHandler.process_incoming_message(
                from_number="919999999999",
                message="what is the syllabus?",
                phone="919999999999",
                message_id="msg_124",
                request_id="req_test_2"
            )

            # Retrieve queued items for the second turn
            queued_items_turn2 = [item[3] for item in queue._priority_queue]
            ai_replies_turn2 = [item for item in queued_items_turn2 if item.get("message_type") == "AI_REPLY"]
            assert len(ai_replies_turn2) == 1
            assert "syllabus" in ai_replies_turn2[0]["message"].lower()

            # Verify no second group notification was enqueued
            crm_notifications_turn2 = [item for item in queued_items_turn2 if item.get("message_type") == "CRM_NOTIFICATION"]
            assert len(crm_notifications_turn2) == 0
