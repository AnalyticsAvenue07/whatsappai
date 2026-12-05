"""
test_forensic_rag_repair_7_fixes.py — Regression Test Suite for WhatsApp RAG Forensic Repair & 7 Root-Cause Fixes

Covers:
  - Fix 1: Deterministic recovery sanitization, anti-leak denylist, <15 words threshold
  - Fix 2: Evidence selector two-tier acceptance (0.55 / 0.40) & brand query resolution
  - Fix 3: ENROLLMENT.fees routing gap & AA_Q13_FEES_STRUCTURE canonical FAQ
  - Fix 4: Buying-intent reconciliation & procedure queries not swallowed by handoff
  - Fix 5: Non-contradictory 5-pillar career transition & placement framework
  - Fix 6: Compound question decomposition & multi-slot coverage validation
  - Fix 7: Groq empty completion handling & LLM_EMPTY_COMPLETION_RATE observability
"""

import pytest
import re
from typing import Dict, Any, List
from unittest.mock import MagicMock, AsyncMock, patch

from app.services.customer_response_validator import CustomerResponseValidator
from app.knowledge.evidence_selector import EvidenceSelector, SourceSupportStatus
from app.knowledge.resolved_query import ResolvedQuery, AnswerType, QueryResolutionEngine, WhatsAppNormalizer
from app.knowledge.canonical_fact_engine import (
    CanonicalFactResolutionEngine,
    CANONICAL_FAQ_REGISTRY,
    CanonicalFAQEntity,
)
from app.services.consultation_handler import ConsultationHandler
from app.knowledge.multi_query import split_multi_intent_query, decompose_to_atomic_slots
from app.knowledge.query_planner import QueryPlanner
from app.services.answer_validator import AnswerValidator
from app.services.metrics import SystemMetrics, MetricsRegistry


# =============================================================================
# FIX 1 REGRESSION TESTS — Deterministic Recovery Sanitization & Anti-Leak Denylist
# =============================================================================

class TestFix1DeterministicRecoverySanitization:

    def test_denylist_strips_razorpay_and_payment_links(self):
        """Verify third-party URLs and payment links are completely stripped."""
        dirty_chunk = (
            "You can complete your enrollment at https://pages.razorpay.com/analytics-avenue-pay. "
            "Analytics Avenue provides live online sessions with senior mentors in Data Analytics and Generative AI."
        )
        cleaned = CustomerResponseValidator._clean_chunk_content(dirty_chunk)
        assert "razorpay" not in cleaned.lower()
        assert "pages.razorpay.com" not in cleaned.lower()
        assert "http" not in cleaned.lower()

    def test_denylist_strips_marketing_taglines_and_social_proof(self):
        """Verify hero-section taglines and social proof counters are removed."""
        dirty_chunk = (
            "Join 2,400+ professionals and empowering learners with smarter teams. "
            "Our Data Analytics track covers SQL, Power BI, and Python with hands-on industrial capstone projects."
        )
        cleaned = CustomerResponseValidator._clean_chunk_content(dirty_chunk)
        assert "2,400+" not in cleaned
        assert "smarter teams" not in cleaned.lower()
        assert "empowering learners" not in cleaned.lower()

    def test_denylist_strips_raw_navigation_and_document_artifacts(self):
        """Verify UI navigation, footer text, and document headers are removed."""
        dirty_chunk = (
            "Primary Navigation | Testimonial Carousel | Chapter 1 Section Heading: "
            "Analytics Avenue offers premier industry-aligned training programs in Data Science and AI."
        )
        cleaned = CustomerResponseValidator._clean_chunk_content(dirty_chunk)
        assert "primary navigation" not in cleaned.lower()
        assert "testimonial carousel" not in cleaned.lower()
        assert "chapter 1" not in cleaned.lower()

    def test_minimum_meaningful_content_rule(self):
        """Verify that deterministic extraction with <15 words triggers clean consultant handoff fallback."""
        short_chunk = [{"text": "Analytics Avenue courses."}]
        result = CustomerResponseValidator.extract_deterministic_evidence_answer(
            short_chunk,
            user_question="Tell me about your courses",
            intent_path="COURSE.catalog"
        )
        assert "connect you with a consultant" in result.lower()

    def test_clean_deterministic_extraction_with_sufficient_evidence(self):
        """Verify sufficient evidence is sanitized and formatted with WhatsApp bullets."""
        valid_chunk = [{
            "text": (
                "Analytics Avenue provides industry-aligned learning programmes in Data Analytics, "
                "Data Engineering, and Generative AI with hands-on production projects and 1:1 mentorship "
                "from Senior MNC Data Scientists."
            )
        }]
        result = CustomerResponseValidator.extract_deterministic_evidence_answer(
            valid_chunk,
            user_question="Tell me about your programs",
            intent_path="COURSE.catalog"
        )
        assert len(result.split()) >= 15
        assert "Analytics Avenue" in result
        assert "Data Analytics" in result


# =============================================================================
# FIX 2 REGRESSION TESTS — Evidence Selector Two-Tier Acceptance Thresholds
# =============================================================================

class TestFix2EvidenceSelectorRecalibration:

    def test_tier_1_fully_supported(self):
        """Verify score >= 0.55 is classified as FULLY_SUPPORTED."""
        resolved = ResolvedQuery(
            original_query="What tools are taught in Data Analytics?",
            normalized_query="what tools are taught in data analytics",
            semantic_intent="COURSE.curriculum",
            intent_confidence=0.95,
            answer_type=AnswerType.LIST,
            required_slots=["tools"],
            retrieval_query="What tools are taught in Data Analytics?",
            retrieval_collections=["organization", "faq"]
        )
        chunks = [{
            "text": "The tools taught include SQL, Power BI, Python, and Excel with live projects.",
            "score": 0.62,
            "metadata": {"score": 0.62, "reranker_score": 0.62, "collection": "organization"}
        }]
        status, is_sufficient, reason = EvidenceSelector.evaluate_support_status(resolved, chunks)
        assert status == SourceSupportStatus.FULLY_SUPPORTED
        assert is_sufficient is True

    def test_tier_2_partially_supported(self):
        """Verify score between 0.40 and 0.54 is classified as PARTIALLY_SUPPORTED."""
        resolved = ResolvedQuery(
            original_query="What tools are taught?",
            normalized_query="what tools are taught",
            semantic_intent="COURSE.curriculum",
            intent_confidence=0.80,
            answer_type=AnswerType.LIST,
            required_slots=["tools"],
            retrieval_query="what tools are taught",
            retrieval_collections=["organization", "faq"]
        )
        chunks = [{
            "text": "The curriculum covers core analytical tools.",
            "score": 0.45,
            "metadata": {"score": 0.45, "reranker_score": 0.45, "collection": "organization"}
        }]
        status, is_sufficient, reason = EvidenceSelector.evaluate_support_status(resolved, chunks)
        assert status == SourceSupportStatus.PARTIALLY_SUPPORTED
        assert is_sufficient is False

    def test_tier_3_insufficient_evidence(self):
        """Verify score < 0.40 is rejected as INSUFFICIENT_EVIDENCE."""
        resolved = ResolvedQuery(
            original_query="What is the weather in Chennai?",
            normalized_query="what is the weather in chennai",
            semantic_intent="GENERAL.unsupported",
            intent_confidence=0.30,
            answer_type=AnswerType.UNKNOWN,
            required_slots=[],
            retrieval_query="weather in chennai",
            retrieval_collections=["organization", "faq"]
        )
        chunks = [{
            "text": "Analytics Avenue is located in Chennai.",
            "score": 0.32,
            "metadata": {"score": 0.32, "reranker_score": 0.32, "collection": "organization"}
        }]
        status, is_sufficient, reason = EvidenceSelector.evaluate_support_status(resolved, chunks)
        assert status == SourceSupportStatus.INSUFFICIENT_EVIDENCE
        assert is_sufficient is False

    def test_brand_query_resolution(self):
        """Verify 'May i know about your brand?' resolves to AA_Q1_ORG_OVERVIEW."""
        query = "May i know about your brand?"
        match = CanonicalFactResolutionEngine.match_canonical_faq(query, intent_path="ORGANIZATION.overview")
        assert match is not None
        faq_entity, score = match
        assert faq_entity.faq_id == "AA_Q1_ORG_OVERVIEW"
        assert score >= 0.65


# =============================================================================
# FIX 3 REGRESSION TESTS — ENROLLMENT.fees Routing Gap & Canonical Fee FAQ
# =============================================================================

class TestFix3FeesRoutingAndCanonicalFAQ:

    def test_fees_canonical_faq_exists(self):
        """Verify AA_Q13_FEES_STRUCTURE exists in CANONICAL_FAQ_REGISTRY."""
        faq = CanonicalFactResolutionEngine.get_canonical_faq_by_id("AA_Q13_FEES_STRUCTURE")
        assert faq is not None
        assert faq.intent_path == "ENROLLMENT.fees"
        assert "0% EMI" in faq.answer or "EMI" in faq.answer
        assert "scholarship" in faq.answer.lower()

    def test_fees_query_matches_canonical_faq(self):
        """Verify fee queries match AA_Q13_FEES_STRUCTURE."""
        queries = [
            "What is the fee for the program?",
            "What are the fees?",
            "Are EMI options available?",
            "Tell me about the fees"
        ]
        for q in queries:
            match = CanonicalFactResolutionEngine.match_canonical_faq(q, intent_path="ENROLLMENT.fees")
            assert match is not None, f"Failed to match query: {q}"
            faq_entity, score = match
            assert faq_entity.faq_id == "AA_Q13_FEES_STRUCTURE"
            assert score >= 0.65

    def test_fees_query_resolution_collections(self):
        """Verify fee queries are routed to organization and faq collections."""
        resolved = QueryResolutionEngine.resolve("What is the fee for the course?")
        assert "organization" in resolved.retrieval_collections
        assert "faq" in resolved.retrieval_collections


# =============================================================================
# FIX 4 REGRESSION TESTS — Buying-Intent Interception & Procedure Questions
# =============================================================================

class TestFix4BuyingIntentReconciliation:

    def test_procedure_to_join_not_buying_intent(self):
        """Verify 'What is the procedure to join the program?' is NOT classified as buying intent."""
        query = "What is the procedure to join the program?"
        is_buying = ConsultationHandler.is_buying_intent(query, "ENROLLMENT.procedure")
        assert is_buying is False, "Factual joining procedure question must not be classified as buying intent"

    def test_admission_process_not_buying_intent(self):
        """Verify 'Explain the admission process' is NOT classified as buying intent."""
        query = "Explain the admission process"
        is_buying = ConsultationHandler.is_buying_intent(query, "ENROLLMENT.procedure")
        assert is_buying is False

    def test_explicit_callback_is_buying_intent(self):
        """Verify explicit request to be contacted IS classified as buying intent."""
        queries = [
            "Please have a consultant call me",
            "I want a callback to discuss enrollment",
            "Schedule a consultation for me",
            "Can someone please contact me"
        ]
        for q in queries:
            assert ConsultationHandler.is_buying_intent(q, "SUPPORT.consultation") is True


# =============================================================================
# FIX 5 REGRESSION TESTS — Non-Contradictory 5-Pillar Career Support
# =============================================================================

class TestFix5ConsistentCareerSupport:

    def test_career_transition_uses_5_pillars(self):
        """Verify AA_Q9_CAREER_TRANSITION references the 5-pillar framework."""
        faq = CanonicalFactResolutionEngine.get_canonical_faq_by_id("AA_Q9_CAREER_TRANSITION")
        assert faq is not None
        assert "5-pillar" in faq.answer.lower() or "capstone" in faq.answer.lower()
        assert "internship" in faq.answer.lower()
        assert "mock" in faq.answer.lower()

    def test_placement_guarantee_uses_5_pillars(self):
        """Verify AA_Q11_PLACEMENT_GUARANTEE references the 5-pillar framework without 3-mode contradiction."""
        faq = CanonicalFactResolutionEngine.get_canonical_faq_by_id("AA_Q11_PLACEMENT_GUARANTEE")
        assert faq is not None
        assert "5-pillar" in faq.answer.lower()
        assert "3-mode" not in faq.answer.lower()

    def test_placement_profile_matches_faq(self):
        """Verify get_canonical_placement_profile provides the 5 pillars."""
        profile = CanonicalFactResolutionEngine.get_canonical_placement_profile()
        assert len(profile["pillars"]) == 5
        assert "Hands-on Industry Capstones" in profile["pillars"]
        assert "Guaranteed 1-Month Industry Internship" in profile["pillars"]
        assert "1:1 Resume & LinkedIn Optimization" in profile["pillars"]
        assert "Mock Technical & HR Interviews" in profile["pillars"]
        assert "Direct Referral Drives & Alumni Network" in profile["pillars"]


# =============================================================================
# FIX 6 REGRESSION TESTS — Compound Question Decomposition & Multi-Slot Coverage
# =============================================================================

class TestFix6CompoundQuestionDecomposition:

    def test_compound_question_split(self):
        """Verify compound query decomposes into curriculum and mode subqueries."""
        compound_q = "What all will you teach and is this program online or offline?"
        parts = split_multi_intent_query(compound_q)
        assert len(parts) >= 2
        assert any("teach" in p.lower() or "curriculum" in p.lower() for p in parts)
        assert any("online" in p.lower() or "offline" in p.lower() or "mode" in p.lower() for p in parts)

    def test_query_planner_handles_compound_case_e(self):
        """Verify query planner creates atomic queries for multi-topic questions."""
        compound_q = "What all will you teach and is this program online or offline?"
        plan = QueryPlanner.plan_query(compound_q)
        assert len(plan.atomic_queries) >= 1

    def test_answer_validator_multi_slot_coverage(self):
        """Verify answer validator checks slot coverage across decomposed atomic queries."""
        atomic_queries = [
            {"question": "What all will you teach?", "required_slots": ["curriculum_modules", "tools"]},
            {"question": "Is this program online or offline?", "required_slots": ["learning_format", "operating_mode"]}
        ]
        response_text = (
            "We teach SQL, Python, Power BI, and Machine Learning with hands-on capstone projects. "
            "The program is conducted live online nationwide with interactive sessions and recorded access."
        )
        res = AnswerValidator.validate(
            user_question="What all will you teach and is this program online or offline?",
            ai_response=response_text,
            atomic_queries=atomic_queries
        )
        assert res.slot_coverage_score >= 0.50
        assert "compound_query_zero_slot_coverage" not in res.failed_checks


# =============================================================================
# FIX 7 REGRESSION TESTS — Groq Empty Completion & Observability
# =============================================================================

class TestFix7GroqEmptyCompletionHandling:

    def test_metrics_registry_has_empty_completion_counter(self):
        """Verify SystemMetrics and MetricsRegistry track llm_empty_completion_count."""
        metrics_reg = MetricsRegistry()
        assert hasattr(metrics_reg.metrics, "llm_empty_completion_count")
        metrics_reg.increment("llm_empty_completion_count")
        assert metrics_reg.metrics.llm_empty_completion_count == 1

    def test_empty_completion_detection_helper(self):
        """Verify empty completion detection identifies HTTP 200 with empty text."""
        # Simulated Groq response with empty message content
        mock_choice = MagicMock()
        mock_choice.message.content = "   "
        mock_completion = MagicMock()
        mock_completion.choices = [mock_choice]

        def _is_empty_completion(comp: Any) -> bool:
            if not comp or not getattr(comp, "choices", None):
                return True
            first_choice = comp.choices[0]
            msg_obj = getattr(first_choice, "message", None)
            if not msg_obj:
                return True
            content = getattr(msg_obj, "content", "")
            return not bool(content and content.strip())

        assert _is_empty_completion(mock_completion) is True

        mock_choice.message.content = "Analytics Avenue provides Data Analytics programs."
        assert _is_empty_completion(mock_completion) is False
