"""
test_rag_pipeline_recovery_and_resilience.py — Verification of RAG Pipeline Root-Cause Fixes & Resilience

Tests:
1. CustomerResponseValidator._clean_chunk_content and extract_deterministic_evidence_answer
2. False Fallback Prevention Guard (refuse DOMAIN_SAFE_FALLBACK when evidence exists)
3. AnswerValidator YES_NO polarity check on nuanced/hedged answers
4. Consultation intent routing (informational queries route to RAG, explicit bookings route to sales handoff)
5. Canonical fact matching for the 3 production replay queries
6. Orchestrator Node Recovery: response_generation_agent & route_qa_decision recovery on empty LLM generation
7. Orchestrator fallback_agent guard refusing domain safe fallback when evidence exists
"""

import asyncio
import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from app.services.customer_response_validator import CustomerResponseValidator
from app.services.answer_validator import AnswerValidator
from app.services.consultation_handler import ConsultationHandler
from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine
from app.services.agent_state import AgentState, create_initial_state
from app.services.langgraph_orchestrator import (
    response_generation_agent,
    route_qa_decision,
    fallback_agent,
    formatter_agent,
    conversation_manager
)


class TestCustomerResponseValidatorRecovery:
    """Test CustomerResponseValidator deterministic extraction and cleaning."""

    def test_clean_chunk_content_direct_call(self):
        """Assert _clean_chunk_content removes artifacts and returns clean prose without raising."""
        raw_chunk = (
            "[Source: VS_Major FAQS for Automation.pdf] [Collection: faq] [Relevance: 0.95] [Chunk 12]\n"
            "--- Verified Reference: FAQ Section 6.2 ---\n"
            "Section: 'Placement Policy'\n"
            "6.2.1 Eligibility & Prerequisites:\n"
            "• *Placement Support:* We provide comprehensive placement support and career guidance across our 3-mode placement framework.\n"
            "While placement cannot be guaranteed, we work closely with you to maximize your chances of landing the right opportunity."
        )
        cleaned = CustomerResponseValidator._clean_chunk_content(raw_chunk)
        assert cleaned != ""
        assert "[Source:" not in cleaned
        assert "[Chunk" not in cleaned
        assert "6.2.1" not in cleaned
        assert "placement support" in cleaned.lower() or "placement cannot be guaranteed" in cleaned.lower()

    def test_extract_deterministic_evidence_answer_from_chunks(self):
        """Assert extract_deterministic_evidence_answer extracts clean grounded text from chunk dicts."""
        chunks = [
            {
                "chunk_id": "chunk_01",
                "text": "Question: Is job placement guaranteed? Answer: We provide comprehensive placement support and career guidance. While placement cannot be guaranteed, we work closely with you to maximize your chances through our 3-mode placement framework.",
                "source": "VS_Major FAQS for Automation.pdf"
            },
            {
                "chunk_id": "chunk_02",
                "text": "Our programs include 6 industry capstone projects across Supply Chain, BFSI, Retail, Manufacturing, and Healthcare.",
                "source": "VS_Major FAQS for Automation.pdf"
            }
        ]
        recovered = CustomerResponseValidator.extract_deterministic_evidence_answer(
            selected_chunks=chunks,
            user_question="Can you guarantee a ₹42,000–₹50,000 salary package?",
            intent_path="CAREER.placement"
        )
        assert recovered != ""
        assert len(recovered.split()) >= 6
        assert "placement" in recovered.lower()
        assert not recovered.startswith("[")

    def test_extract_deterministic_evidence_answer_empty_chunks(self):
        """Assert extract_deterministic_evidence_answer safely returns consultant fallback when no chunks provided."""
        recovered = CustomerResponseValidator.extract_deterministic_evidence_answer(
            selected_chunks=[],
            user_question="Random question",
            intent_path="GENERAL.inquiry"
        )
        assert "connect you with a consultant" in recovered.lower()



class TestAnswerValidatorYesNoPolarity:
    """Test AnswerValidator YES_NO polarity check for nuanced/hedged answers."""

    def test_hedged_salary_guarantee_passes_polarity_check(self):
        """Nuanced negative answers (e.g. 'we do not guarantee X, but provide Y') must pass Gate 6."""
        user_q = "Can you guarantee a ₹42,000–₹50,000 salary package?"
        response_text = (
            "Analytics Avenue does not guarantee a ₹42,000–₹50,000 salary package or 100% job placement. "
            "However, we provide comprehensive placement assistance, resume optimization, and interview preparation to help you secure competitive career opportunities."
        )
        rag_context = (
            "We provide comprehensive placement support and career guidance. While placement cannot be guaranteed, "
            "we work closely with you to maximize your chances of landing the right opportunity."
        )

        res = AnswerValidator.validate(
            user_question=user_q,
            ai_response=response_text,
            rag_context=rag_context,
            intent="CAREER.salary",
            answer_type="YES_NO",
            grounding_passed=True,
            grounding_ratio=1.0,
            grounded_count=2,
            evidence_ids=["AA_Q11_PLACEMENT_GUARANTEE"]
        )

        assert "answer_type_yes_no_unclear_polarity" not in res.failed_checks
        assert res.answers_question is True

    def test_affirmative_eligibility_passes_polarity_check(self):
        """Affirmative answers with proposition coverage pass YES_NO gate."""
        user_q = "Can non-IT graduates join the program?"
        response_text = (
            "Yes, our data analytics and machine learning programs are designed for learners from diverse backgrounds, "
            "including non-IT graduates and working professionals looking to transition."
        )
        rag_context = "Our programs welcome learners from diverse backgrounds including final-year college students and non-IT graduates."

        res = AnswerValidator.validate(
            user_question=user_q,
            ai_response=response_text,
            rag_context=rag_context,
            intent="ENROLLMENT.eligibility",
            answer_type="YES_NO",
            grounding_passed=True,
            grounding_ratio=1.0,
            grounded_count=2,
            evidence_ids=["E01"]
        )

        assert "answer_type_yes_no_unclear_polarity" not in res.failed_checks
        assert res.answers_question is True


class TestConsultationIntentRouting:
    """Test consultation intent routing distinguishes informational queries from booking requests."""

    def test_informational_consultation_queries_not_buying_intent(self):
        """Informational questions about consultation must return is_buying_intent = False (route to RAG)."""
        queries = [
            "Why is consultation required before joining?",
            "What happens during consultation?",
            "What is discussed in the consultation call?",
            "Why do I need a consultation?",
            "Is consultation mandatory before joining?",
            "Explain what you discuss in consultation",
        ]
        for q in queries:
            is_buying = ConsultationHandler.is_buying_intent(q, intent_path="SUPPORT.consultation")
            assert is_buying is False, f"Query '{q}' should be classified as informational (is_buying=False)"

    def test_explicit_consultation_booking_is_buying_intent(self):
        """Explicit booking/callback requests must return is_buying_intent = True (route to sales handoff)."""
        booking_queries = [
            "Please schedule a consultation call",
            "Book a free consultation session for me",
            "Can someone please call me back?",
            "I want a callback",
            "Connect me with a consultant",
            "Want to talk with a consultant",
        ]
        for q in booking_queries:
            is_buying = ConsultationHandler.is_buying_intent(q, intent_path="SUPPORT.consultation")
            assert is_buying is True, f"Query '{q}' should be classified as buying intent (is_buying=True)"


class TestCanonicalFactsResolution:
    """Test canonical FAQ resolution for the 3 production replay queries."""

    def test_query_key_benefits_matches_canonical_fact(self):
        """'What are the key benefits of joining Analytics Avenue?' matches AA_Q3_DIFFERENTIATOR."""
        query = "What are the key benefits of joining Analytics Avenue?"
        match = CanonicalFactResolutionEngine.match_canonical_faq(query, intent_path="ORGANIZATION.overview")
        assert match is not None
        faq, conf = match
        assert faq.faq_id == "AA_Q3_DIFFERENTIATOR"
        assert "practical business application" in faq.answer

    def test_query_salary_guarantee_matches_canonical_faq(self):
        """'Can you guarantee a ₹42,000–₹50,000 salary package?' matches AA_Q11_PLACEMENT_GUARANTEE."""
        query = "Can you guarantee a ₹42,000–₹50,000 salary package?"
        match = CanonicalFactResolutionEngine.match_canonical_faq(query, intent_path="CAREER.placement")
        assert match is not None
        faq, conf = match
        assert faq.faq_id == "AA_Q11_PLACEMENT_GUARANTEE"
        assert "placement cannot be guaranteed" in faq.answer

    def test_query_consultation_purpose_matches_canonical_faq(self):
        """'Why is consultation required before joining?' matches AA_Q12_CONSULTATION_INFO."""
        query = "Why is consultation required before joining?"
        match = CanonicalFactResolutionEngine.match_canonical_faq(query, intent_path="SUPPORT.consultation")
        assert match is not None
        faq, conf = match
        assert faq.faq_id == "AA_Q12_CONSULTATION_INFO"
        assert "assess your background" in faq.answer


class TestOrchestratorRecoveryAndGuards:
    """Test LangGraph orchestrator deterministic recovery and fallback prevention guards."""

    @pytest.mark.asyncio
    async def test_response_generation_agent_recovers_on_empty_llm_when_evidence_exists(self):
        """When LLM returns empty text on attempt 1, deterministic extraction recovers grounded answer."""
        state = create_initial_state(
            request_id="test_req_empty_llm",
            phone="+919876543210",
            raw_message="Can you guarantee a ₹42,000–₹50,000 salary package?",
            channel="whatsapp",
            lead_id=1,
            lead_name="Deepak"
        )
        state["normalized_message"] = "Can you guarantee a ₹42,000–₹50,000 salary package?"
        state["response_generation_attempt"] = 1
        state["intent_path"] = "CAREER.placement"
        state["evidence_sufficient"] = True
        state["rag_chunks"] = [
            {
                "chunk_id": "chunk_sal_01",
                "text": "We provide comprehensive placement support and career guidance. While placement cannot be guaranteed, we work closely with you to maximize your chances through our 3-mode placement framework.",
                "source": "VS_Major FAQS for Automation.pdf"
            }
        ]
        state["selected_evidence_ids"] = ["chunk_sal_01"]

        # Mock LLM call to return empty completion
        mock_completion = MagicMock()
        mock_completion.choices = [MagicMock(message=MagicMock(content=""))]
        mock_completion.usage = MagicMock(prompt_tokens=10, completion_tokens=0, total_tokens=10)

        mock_lead = MagicMock()
        mock_lead.name = "Deepak"
        mock_lead.phone = "+919876543210"
        mock_lead.memory_v2 = {}

        config = {
            "configurable": {
                "db": MagicMock(),
                "lead": mock_lead,
                "consultant_name": "Senior Consultant"
            }
        }

        with patch("app.services.langgraph_orchestrator.call_gpt_oss_completion", new=AsyncMock(return_value=mock_completion)):
            updated_state = await response_generation_agent(state, config)

        assert updated_state["generation_status"] == "RECOVERED_DETERMINISTIC"
        assert updated_state["quality_passed"] is True
        assert updated_state["answer_status"] == "ANSWERED"
        assert updated_state["fallback_used"] is False
        assert "placement" in updated_state["response"].lower()

    def test_route_qa_decision_recovers_deterministically_when_evidence_exists(self):
        """route_qa_decision on attempt 1 with evidence recovers deterministically and returns 'end'."""
        state = create_initial_state(
            request_id="test_req_qa_retry",
            phone="+919876543210",
            raw_message="What are the key benefits of joining Analytics Avenue?",
            channel="whatsapp",
            lead_id=1
        )
        state["normalized_message"] = "What are the key benefits of joining Analytics Avenue?"
        state["response_generation_attempt"] = 1
        state["quality_passed"] = False
        state["customer_response_valid"] = False
        state["evidence_sufficient"] = True
        state["rag_chunks"] = [
            {
                "chunk_id": "chunk_benefits_01",
                "text": "The key differentiator is our focus on practical business application rather than learning tools in isolation. Students work on real industrial projects.",
                "source": "VS_Major FAQS for Automation.pdf"
            }
        ]
        state["selected_evidence_ids"] = ["chunk_benefits_01"]

        decision = route_qa_decision(state)
        assert decision == "end"
        assert state["generation_status"] == "RECOVERED_DETERMINISTIC"
        assert state["answer_status"] == "ANSWERED"
        assert "practical business application" in state["response"].lower()

    @pytest.mark.asyncio
    async def test_fallback_agent_refuses_domain_safe_fallback_when_evidence_exists(self):
        """fallback_agent must refuse generic safe fallback if evidence chunks exist in state."""
        state = create_initial_state(
            request_id="test_req_fallback_guard",
            phone="+919876543210",
            raw_message="Can you guarantee a ₹42,000–₹50,000 salary package?",
            channel="whatsapp",
            lead_id=1
        )
        state["normalized_message"] = "Can you guarantee a ₹42,000–₹50,000 salary package?"
        state["intent_path"] = "CAREER.placement"
        state["evidence_sufficient"] = True
        state["rag_chunks"] = [
            {
                "chunk_id": "chunk_01",
                "text": "We provide comprehensive placement support. While placement cannot be guaranteed, we work with you to maximize career opportunities.",
                "source": "VS_Major FAQS for Automation.pdf"
            }
        ]
        state["selected_evidence_ids"] = ["chunk_01"]

        config = {"configurable": {"db": MagicMock(), "lead": MagicMock()}}

        updated_state = await fallback_agent(state, config)
        assert updated_state["fallback_used"] is False
        assert updated_state["answer_status"] == "ANSWERED"
        assert "I don't have enough verified information" not in updated_state["response"]
        assert "placement" in updated_state["response"].lower()
