import os
import sys
import pytest
import re

# Ensure backend directory is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.knowledge.query_planner import QueryPlanner
from app.knowledge.multi_query import get_subquery_intent
from app.knowledge.semantic_query_understanding import SemanticQueryUnderstanding
from app.knowledge.context_builder import ContextBuilder
from app.services.consultation_handler import ConsultationHandler
from app.services.notification_eligibility import NotificationEligibility
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.grounding_validator import GroundingValidator
from app.services.answer_validator import AnswerValidator
from app.models import Lead


def test_case_1_greeting():
    """1. 'Hi' -> Normal greeting, NO hot-lead CRM notification."""
    plan = QueryPlanner.plan_query("Hi")
    assert plan.primary_intent in ("GREETING", "SUPPORT.greeting")
    assert len(plan.atomic_queries) == 0
    assert not ConsultationHandler.is_buying_intent("Hi")
    assert not ConsultationHandler.is_strong_interest("Hi")


def test_case_2_catalog():
    """2. 'What courses do you offer?' -> COURSE.catalog, normal answer, NO CRM hot-lead notification."""
    plan = QueryPlanner.plan_query("What courses do you offer?")
    assert plan.primary_intent == "COURSE.catalog"
    assert not ConsultationHandler.is_buying_intent("What courses do you offer?")
    assert not ConsultationHandler.is_strong_interest("What courses do you offer?")


def test_case_3_interested_in_course():
    """3. 'I am interested in this course' -> Sales/enrollment intent, CRM notification eligible."""
    msg = "I am interested in this course"
    assert ConsultationHandler.is_buying_intent(msg)
    lead = Lead(name="Test Lead", phone="919876543210", email="lead@test.com")
    eligible, reason = NotificationEligibility.is_eligible(
        lead=lead, channel="whatsapp", intent="COURSE.enrollment_intent", notification_type="consultation"
    )
    assert eligible


def test_case_4_purchase_intent():
    """4. 'I am interested in joining this program how do I purchase it?' -> Purchase/enrollment intent, CRM notification."""
    msg = "I am interested in joining this program how do I purchase it?"
    assert ConsultationHandler.is_buying_intent(msg)
    lead = Lead(name="Test Lead", phone="919876543210", email="lead@test.com")
    eligible, reason = NotificationEligibility.is_eligible(
        lead=lead, channel="whatsapp", intent="COURSE.purchase_intent", notification_type="consultation"
    )
    assert eligible


def test_case_5_schedule_consultant():
    """5. 'Schedule a call with consultant' -> SUPPORT.consultation, CRM notification to Crm Updates."""
    msg = "Schedule a call with consultant"
    plan = QueryPlanner.plan_query(msg)
    assert plan.primary_intent == "SUPPORT.consultation"
    assert ConsultationHandler.is_buying_intent(msg, plan.primary_intent)
    
    lead = Lead(name="Test Lead", phone="919876543210", email="lead@test.com")
    eligible, reason = NotificationEligibility.is_eligible(
        lead=lead, channel="whatsapp", intent="SUPPORT.consultation", notification_type="consultation"
    )
    assert eligible
    
    notification = ConsultationHandler.format_notification(
        lead=lead,
        summary="• Candidate requested a call with a consultant.",
        state="CONSULTATION",
        detected_intent="SUPPORT.consultation",
        latest_message=msg,
        correlation_id="req_test_consultation_1"
    )
    assert "HOT LEAD / CONSULTATION REQUEST" in notification
    assert "Test Lead" in notification
    assert "919876543210" in notification
    assert "SUPPORT.consultation" in notification
    assert "req_test_consultation_1" in notification
    assert "[CHUNK_ID:" not in notification


def test_case_6_book_consultation():
    """6. 'Book a consultation with your team' -> SUPPORT.consultation, CRM notification."""
    msg = "Book a consultation with your team"
    plan = QueryPlanner.plan_query(msg)
    assert plan.primary_intent == "SUPPORT.consultation"
    assert ConsultationHandler.is_buying_intent(msg, plan.primary_intent)


def test_case_7_genai_curriculum():
    """7. 'Explain your GenAI curriculum' -> COURSE.curriculum, GenAI curriculum only, NO CRM hot-lead notification."""
    msg = "Explain your GenAI curriculum"
    plan = QueryPlanner.plan_query(msg)
    assert plan.primary_intent == "COURSE.curriculum"
    assert not ConsultationHandler.is_buying_intent(msg)


def test_case_8_ml_manufacturing():
    """8. 'How is machine learning used in manufacturing?' -> TECHNICAL.ml_application, relevant answer, NO chunk metadata."""
    msg = "How is machine learning used in manufacturing?"
    plan = QueryPlanner.plan_query(msg)
    assert plan.primary_intent == "TECHNICAL.ml_application"
    assert not ConsultationHandler.is_buying_intent(msg)
    
    sub_intent = get_subquery_intent(msg, default_intent="TECHNICAL.ml_application")
    assert sub_intent == "TECHNICAL.ml_application"
    
    # Check fallback / answer does not leak metadata
    fallback = CustomerResponseValidator.get_safe_fallback(intent_path="TECHNICAL.ml_application", user_question=msg)
    assert "predictive maintenance" in fallback.lower()
    assert "[CHUNK_ID:" not in fallback
    assert "chunk_id=" not in fallback
    assert "[Source:" not in fallback
    
    val_res = CustomerResponseValidator.validate(fallback, intent="TECHNICAL.ml_application")
    assert val_res.is_safe


def test_case_9_career_gap_manufacturing():
    """9. 'I have a career gap and worked in manufacturing. How can your course help?' -> COURSE.career_fit, NO catalog drift, NO chunk metadata."""
    msg = "I have a career gap of around 3-4 years previously I worked in manufacturing domain how could your course help for my career?"
    plan = QueryPlanner.plan_query(msg)
    assert plan.primary_intent == "COURSE.career_fit"
    assert "career_gap_support" in plan.answer_slots
    assert "background_transition" in plan.answer_slots
    
    # Ensure multi_query does not drift to catalog
    sub_intent = get_subquery_intent(msg, default_intent="COURSE.career_fit")
    assert sub_intent == "COURSE.career_fit"
    
    fallback = CustomerResponseValidator.get_safe_fallback(intent_path="COURSE.career_fit", user_question=msg)
    assert "career gap" in fallback.lower() or "manufacturing" in fallback.lower()
    assert "[CHUNK_ID:" not in fallback
    
    val_res = CustomerResponseValidator.validate(fallback, intent="COURSE.career_fit")
    assert val_res.is_safe


def test_case_10_value_proposition_growth():
    """10. 'How can your program help me grow in my career?' -> COURSE.value_proposition, grounded answer."""
    msg = "How can your program help me grow in my career?"
    plan = QueryPlanner.plan_query(msg)
    assert plan.primary_intent == "COURSE.value_proposition"
    
    sub_intent = get_subquery_intent(msg, default_intent="COURSE.value_proposition")
    assert sub_intent == "COURSE.value_proposition"
    
    fallback = CustomerResponseValidator.get_safe_fallback(intent_path="COURSE.value_proposition", user_question=msg)
    assert "practical learning" in fallback.lower() or "mentors" in fallback.lower() or "grow" in fallback.lower()
    assert "[CHUNK_ID:" not in fallback
    
    val_res = CustomerResponseValidator.validate(fallback, intent="COURSE.value_proposition")
    assert val_res.is_safe


def test_context_builder_no_chunk_id_leak():
    """Test that context builder uses clean reference headers, stores internal evidence_id markers, and never leaks [CHUNK_ID: ...]"""
    chunks_with_scores = [
        ({"text": "Python is used for data engineering.", "metadata": {"chunk_id": "c1a2b3c4d5", "document": "DataEngineering.pdf", "collection": "curriculum"}}, 0.95),
        ({"text": "Machine Learning covers predictive maintenance.", "metadata": {"chunk_id": "c6e7f8g9h0", "document": "MLOps.pdf", "collection": "tech"}}, 0.88)
    ]
    context_str, final_chunks, word_count = ContextBuilder.build_context(chunks_with_scores, max_words=300)
    assert "[CHUNK_ID:" not in context_str
    assert "c1a2b3c4d5" not in context_str
    assert final_chunks[0]["metadata"]["evidence_id"] == "E1"
    assert final_chunks[1]["metadata"]["evidence_id"] == "E2"
    assert "Verified Reference:" in context_str


def test_unified_grounding_decision():
    """Test unified grounding between GroundingValidator and AnswerValidator"""
    context = "[E1] [Source: FAQ.pdf]\nAnalytics Avenue provides 100% live interactive sessions with senior industry mentors."
    good_response = "Analytics Avenue provides live interactive sessions with senior industry mentors."
    
    g_res = GroundingValidator.validate(good_response, context)
    assert g_res.passed
    assert g_res.grounding_ratio >= 0.8
    
    a_res = AnswerValidator.validate(
        user_question="Do you offer live sessions?",
        ai_response=good_response,
        rag_context=context,
        intent="COURSE.curriculum",
        grounding_passed=g_res.passed,
        grounding_ratio=g_res.grounding_ratio,
        grounded_count=g_res.grounded_sentences
    )
    assert a_res.answers_question
    assert a_res.provenance_passed
    assert not any("grounding" in fc for fc in a_res.failed_checks)
