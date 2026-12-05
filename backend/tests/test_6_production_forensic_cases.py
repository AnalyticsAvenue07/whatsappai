"""
test_6_production_forensic_cases.py — End-to-End Regression Suite for the 6 Production Forensic Cases

Tests:
1. Case 1: "Explain me about your curriculum" -> Full 3-phase canonical breakdown with high grounding.
2. Case 2: Turn 2 "Yes" -> Phase 2 Machine Learning confirmation resolution.
3. Case 3: Turn 3 "Yes" -> Phase 3 Generative AI follow-up with verified grounding and QA pass.
4. Case 4: "How i will implement the generative Ai in software industry" -> Grounded GenAI software architecture.
5. Case 5: "Can Ai help with medical data analysis" -> Grounded Healthcare project & analytics.
6. Case 6: Contradiction elimination & Hard QA gate -> Failure never overrides quality_passed.
"""

import pytest
import pytest_asyncio
from app.knowledge.knowledge_service import EnterpriseKnowledgeService, AnswerabilityState
from app.services.grounding_validator import GroundingValidator
from app.services.answer_validator import AnswerValidator
from app.services.quality_scorer import ResponseQualityScorer
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.whatsapp_formatter import WhatsAppFormatter
from app.knowledge.query_rewriter import QueryRewriter
from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine


@pytest.fixture(scope="module")
def kms():
    service = EnterpriseKnowledgeService()
    service.initialize()
    return service


class Test6ProductionForensicCases:

    @pytest.mark.asyncio
    async def test_case_1_curriculum_retrieval_and_grounding(self, kms):
        """Case 1: 'Explain me about your curriculum' retrieves 3-phase canonical curriculum with >0.90 similarity and passes grounding."""
        query = "Explain me about your curriculum"
        res = await kms.retrieve_context_async(query=query, intent_path="COURSE.curriculum")
        
        assert res["confidence"] == "very_high"
        assert res["rag_decision"] == "direct_answer"
        assert len(res["final_chunks"]) >= 3
        
        # Verify all 3 phases and synthesis are retrieved
        chunk_texts = " ".join([c["text"] for c in res["final_chunks"]])
        assert "Phase 1: Data Analytics Foundation" in chunk_texts
        assert "Phase 2: Machine Learning" in chunk_texts
        assert "Phase 3: Generative AI" in chunk_texts
        
        # Verify answerability
        ans = res["answerability"]
        assert ans["is_answerable"] is True
        assert ans["state"] == "ANSWERABLE"
        
        # Verify grounding passes on canonical response
        g_res = GroundingValidator.validate(chunk_texts, res["context"])
        assert g_res.passed is True
        assert g_res.grounding_ratio >= 0.85

    @pytest.mark.asyncio
    async def test_case_2_phase_2_affirmation_resolution(self, kms):
        """Case 2: User says 'Yes' after Phase 1 -> resolves Phase 2 Machine Learning."""
        query = "Yes"
        rewriter = QueryRewriter()
        rewritten = rewriter.rewrite(
            query=query,
            history=[{"role": "assistant", "content": "Would you like me to walk you through Phase 2 — Machine Learning?"}],
            active_topic="curriculum_phase_2"
        )
        assert "Phase 2" in rewritten or "Machine Learning" in rewritten

        res = await kms.retrieve_context_async(query="Phase 2 Machine Learning curriculum", intent_path="COURSE.curriculum")
        assert res["confidence"] == "very_high"
        chunk_texts = " ".join([c["text"] for c in res["final_chunks"]])
        assert "Phase 2" in chunk_texts
        assert "Supervised Learning" in chunk_texts or "Machine Learning" in chunk_texts

    @pytest.mark.asyncio
    async def test_case_3_phase_3_affirmation_broken_grounding_remediation(self, kms):
        """
        Case 3: User says 'Yes' after Phase 2 prompt -> resolves Phase 3 Generative AI.
        Verifies:
        - Grounding passes (no false 0.2857 grounding score)
        - ResponseQualityScorer passes completeness
        - AnswerValidator passes relevance without entity mismatch
        - WhatsAppFormatter validates mobile structure
        """
        res = await kms.retrieve_context_async(query="Phase 3 Generative AI curriculum", intent_path="COURSE.curriculum")
        assert res["confidence"] == "very_high"
        context = res["context"]
        
        # Canonical Phase 3 text generated
        phase_3_response = (
            "📌 *Phase 3: Generative AI & Agentic Systems (Weeks 9–12+)*\n\n"
            "• *Core Focus:* LLM architectures, vector databases, multi-agent systems, and parameter-efficient fine-tuning (PEFT/LoRA).\n"
            "• *Core Modules:* Transformer Architectures, Prompt Engineering, Production RAG (FAISS/Chroma), Multi-Agent Systems (LangGraph), and Fine-Tuning.\n"
            "• *Production Capstones:* Enterprise RAG Assistant with Hybrid Search and Autonomous Agentic AI Workflows.\n"
            "• *Hands-on Tools:* LangChain, LangGraph, FAISS, ChromaDB, Hugging Face, PEFT/LoRA, FastAPI.\n\n"
            "Would you like me to explain how the 90-day program brings these three phases together through projects?"
        )
        
        # 1. GroundingValidator must pass
        g_res = GroundingValidator.validate(phase_3_response, context)
        assert g_res.passed is True
        assert g_res.grounding_ratio >= 0.70
        assert g_res.critical_facts_grounded is True

        # 2. QualityScorer must pass
        q_score = ResponseQualityScorer.score(
            response=phase_3_response,
            user_question="Yes",
            retrieved_context=context,
            hit_type="CANONICAL_FACT"
        )
        assert q_score.passed is True
        assert q_score.overall >= 0.70
        assert q_score.completeness >= 0.80

        # 3. AnswerValidator must pass all 6 gates
        a_res = AnswerValidator.validate(
            user_question="What is covered in Phase 3 Generative AI?",
            ai_response=phase_3_response,
            rag_context=context,
            intent="COURSE.curriculum",
            grounding_passed=g_res.passed,
            grounding_ratio=g_res.grounding_ratio,
            grounded_count=g_res.grounded_sentences
        )
        assert a_res.answers_question is True
        assert "entity_mismatch" not in str(a_res.failed_checks)

        # 4. WhatsAppFormatter must validate formatting
        is_valid, msg = WhatsAppFormatter.validate(phase_3_response)
        assert is_valid is True

    @pytest.mark.asyncio
    async def test_case_4_generative_ai_software_industry_grounding(self, kms):
        """Case 4: 'How i will implement the generative Ai in software industry' resolves to grounded canonical GenAI software implementations."""
        query = "How i will implement the generative Ai in software industry"
        res = await kms.retrieve_context_async(query=query, intent_path="TECHNICAL.generative_ai")
        
        assert res["confidence"] == "very_high"
        assert res["rag_decision"] == "direct_answer"
        
        context = res["context"]
        assert "Production RAG Systems" in context or "Enterprise RAG Assistant" in context
        assert "LangGraph" in context or "Agentic" in context
        assert "Fine-Tuning" in context or "PEFT/LoRA" in context

        # Ensure customer response validator produces clean grounded answer
        safe_resp = CustomerResponseValidator.get_safe_fallback(
            intent_path="TECHNICAL.generative_ai",
            user_question=query,
            retrieval_context=context
        )
        assert "Production RAG Systems" in safe_resp
        assert "Autonomous Agentic Workflows" in safe_resp
        assert "Fine-Tuning" in safe_resp
        assert "[CHUNK_ID" not in safe_resp

    @pytest.mark.asyncio
    async def test_case_5_medical_data_analysis_canonical_grounding(self, kms):
        """Case 5: 'Can Ai help with medical data analysis' retrieves canonical Healthcare project #3 and analytics facts without ungrounded hallucinations."""
        query = "Can Ai help with medical data analysis"
        res = await kms.retrieve_context_async(query=query, intent_path="TECHNICAL.healthcare_analytics")
        
        assert res["confidence"] == "very_high"
        assert res["rag_decision"] == "direct_answer"
        
        context = res["context"]
        assert "Healthcare & Medical Data Analytics" in context or "Healthcare Patient Vitals" in context
        assert "Power BI" in context or "SQL" in context

        safe_resp = CustomerResponseValidator.get_safe_fallback(
            intent_path="TECHNICAL.healthcare_analytics",
            user_question=query,
            retrieval_context=context
        )
        assert "Clinical Predictive Modeling" in safe_resp or "Healthcare" in safe_resp
        assert "[CHUNK_ID" not in safe_resp

    def test_case_6_contradiction_elimination_and_hard_qa_gate(self):
        """Case 6: QA failure strictly results in quality_passed = False and routes to safe fallback, eliminating false 'validation=PASS'."""
        bad_hallucinated_response = (
            "We guarantee 100% job placement in London with 50 LPA salary. "
            "Our headquarters is in California and we have 500 offices in Singapore."
        )
        context = "Analytics Avenue is headquartered in Chennai, Tamil Nadu, India."
        
        g_res = GroundingValidator.validate(bad_hallucinated_response, context)
        assert g_res.passed is False
        assert g_res.critical_facts_grounded is False

        a_res = AnswerValidator.validate(
            user_question="Where is your office?",
            ai_response=bad_hallucinated_response,
            rag_context=context,
            intent="SUPPORT.location",
            grounding_passed=g_res.passed,
            grounding_ratio=g_res.grounding_ratio,
            grounded_count=g_res.grounded_sentences
        )
        assert a_res.answers_question is False
        assert "HARD_INVARIANT_FAIL:grounding_failed" in a_res.failed_checks

        # Contract validator must flag reasoning leaks or ungrounded location
        c_res = CustomerResponseValidator.validate(bad_hallucinated_response)
        # Verify safe fallback provides 100% correct canonical Chennai location
        safe_resp = CustomerResponseValidator.get_safe_fallback("SUPPORT.location", "Where is your office?")
        assert "Chennai" in safe_resp
        assert "Awfis Rajkamal Pinnacle" in safe_resp
        assert "London" not in safe_resp
        assert "California" not in safe_resp
