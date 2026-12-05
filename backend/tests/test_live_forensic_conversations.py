"""
test_live_forensic_conversations.py — Tests for production conversation cases from screenshots.

Validates:
  1. "What makes Analytics Avenue carrer transition approach unique?"
  2. "Will i get access to recorded sessions id i miss a class?"
  3. "Why should i choose Analytics Avenue over other Data Analytics or Ai training programs?"
  4. "How is Analytics Avenue unique compared with other Edtech/ training brands?"
  5. Fallback phrase generation never produces title-cased fragmented word slices.
"""

import pytest
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine
from app.knowledge.resolved_query import QueryResolutionEngine, WhatsAppNormalizer
from app.services.answer_validator import AnswerValidator
from app.services.customer_response_validator import CustomerResponseValidator


def test_career_transition_unique_approach():
    """Turn 2 from screenshot: 'What makes Analytics Avenue carrer transition approach unique?'"""
    query = "What makes Analytics Avenue carrer transition approach unique?"
    norm_q = WhatsAppNormalizer.normalize(query)
    assert "career" in norm_q

    # Intent classification
    h_intent = HierarchicalIntentClassifierV2.classify(norm_q)
    assert h_intent.full_path == "CAREER.transition"

    # Canonical FAQ matching
    canonical_match = CanonicalFactResolutionEngine.match_canonical_faq(norm_q, intent_path=h_intent.full_path)
    assert canonical_match is not None
    faq, score = canonical_match
    assert faq.faq_id == "AA_Q9_CAREER_TRANSITION"
    assert score >= 0.70
    assert "1:1 Senior Mentor Guidance" in faq.answer

    # Query resolution
    resolved = QueryResolutionEngine.resolve(query)
    assert resolved.is_canonical_hit is True
    assert resolved.canonical_faq_id == "AA_Q9_CAREER_TRANSITION"

    # Answer validation: response must NOT fail entity mismatch on organization_overview
    val_res = AnswerValidator.validate(
        user_question=query,
        ai_response=faq.answer,
        rag_context=faq.answer,
        intent="CAREER.transition",
        grounding_passed=True,
        grounding_ratio=1.0,
    )
    assert val_res.answers_question is True
    assert "entity_mismatch:organization_overview" not in val_res.failed_checks


def test_recorded_sessions_missed_class():
    """Turn 5 from screenshot: 'Will i get access to recorded sessions id i miss a class?'"""
    query = "Will i get access to recorded sessions id i miss a class?"
    norm_q = WhatsAppNormalizer.normalize(query)
    assert "if i miss" in norm_q

    # Intent classification
    h_intent = HierarchicalIntentClassifierV2.classify(norm_q)
    assert h_intent.full_path == "COURSE.mode"

    # Canonical FAQ matching
    canonical_match = CanonicalFactResolutionEngine.match_canonical_faq(norm_q, intent_path=h_intent.full_path)
    assert canonical_match is not None
    faq, score = canonical_match
    assert faq.faq_id == "AA_Q8_RECORDED_SESSIONS"
    assert score >= 0.70
    assert "recorded" in faq.answer.lower()
    assert "miss a live class" in faq.answer.lower()

    # Query resolution
    resolved = QueryResolutionEngine.resolve(query)
    assert resolved.is_canonical_hit is True
    assert resolved.canonical_faq_id == "AA_Q8_RECORDED_SESSIONS"

    # Answer validation
    val_res = AnswerValidator.validate(
        user_question=query,
        ai_response=faq.answer,
        rag_context=faq.answer,
        intent="COURSE.mode",
        grounding_passed=True,
        grounding_ratio=1.0,
    )
    assert val_res.answers_question is True
    assert len(val_res.failed_checks) == 0


def test_why_choose_analytics_avenue_differentiator():
    """Turn 3 & 4 from screenshot: Differentiator questions."""
    q3 = "Why should i choose Analytics Avenue over other Data Analytics or Ai training programs?"
    resolved3 = QueryResolutionEngine.resolve(q3)
    assert resolved3.is_canonical_hit is True
    assert resolved3.canonical_faq_id == "AA_Q3_DIFFERENTIATOR"

    q4 = "How is Analytics Avenue unique compared with other Edtech/ training brands?"
    resolved4 = QueryResolutionEngine.resolve(q4)
    assert resolved4.is_canonical_hit is True
    assert resolved4.canonical_faq_id == "AA_Q3_DIFFERENTIATOR"


def test_fallback_topic_phrase_grammar():
    """Fallback generator must never generate awkward capitalized sliced words."""
    # Test career transition fallback topic
    phrase1 = CustomerResponseValidator._derive_topic_phrase(
        intent_path="CAREER.transition",
        user_question="What makes Analytics Avenue carrer transition approach unique?"
    )
    assert phrase1 != "Makes Carrer Transition Approach"
    assert "career transition" in phrase1.lower()

    # Test recorded sessions fallback topic
    phrase2 = CustomerResponseValidator._derive_topic_phrase(
        intent_path="COURSE.mode",
        user_question="Will i get access to recorded sessions id i miss a class?"
    )
    assert phrase2 != "Will Get Access Recorded"
    assert "recording" in phrase2.lower()

    # Test arbitrary query fallback
    fallback_text = CustomerResponseValidator.get_safe_fallback(
        intent_path="GENERAL.conversational",
        user_question="something completely ambiguous"
    )
    assert "Makes Carrer Transition Approach" not in fallback_text
    assert "Will Get Access Recorded" not in fallback_text
    assert "I want to make sure" in fallback_text
