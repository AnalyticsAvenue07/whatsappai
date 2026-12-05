import os
import sys
import pytest
import re

# Ensure backend directory is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.knowledge.query_planner import QueryPlanner
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.grounding_validator import GroundingValidator
from app.services.answer_validator import AnswerValidator
from app.knowledge.evidence_registry import EvidenceRegistry
from app.knowledge.prompt_builder import PromptBuilder
from app.services.consultation_handler import ConsultationHandler
from app.services.whatsapp_templates import extract_template_params_for_lead, enqueue_pipeline_whatsapp_template, PIPELINE_TEMPLATES
from app.models import Lead


def test_case_1_greeting():
    """1. 'Hi' -> Normal greeting, NO hot-lead CRM notification, NO RAG."""
    msg = "Hi"
    plan = QueryPlanner.plan_query(msg)
    assert plan.query_type == "greeting"
    assert plan.primary_intent in ("GREETING", "SUPPORT.greeting")
    assert len(plan.atomic_queries) == 0
    assert not ConsultationHandler.is_buying_intent(msg)


def test_case_2_identity_may_i_know_who_is_this():
    """2. 'May i know who is this' -> query_type=identity, SUPPORT.company, NOT TECHNICAL.machine_learning."""
    msg = "May i know who is this"
    # Test with conversation context having current_program="machine_learning"
    conv_ctx = {"current_program": "machine_learning", "conversation_stage": "interest"}
    plan = QueryPlanner.plan_query(msg, conversation_context=conv_ctx)
    assert plan.query_type == "identity"
    assert plan.primary_intent == "SUPPORT.company"
    assert "machine_learning" not in plan.primary_intent
    assert len(plan.atomic_queries) == 0

    # Test HierarchicalIntentClassifier
    h_intent = HierarchicalIntentClassifier.classify(msg)
    assert h_intent.full_path in ("SUPPORT.company", "SUPPORT.identity")
    assert "TECHNICAL" not in h_intent.full_path

    # Test CustomerResponseValidator safe fallback
    fallback = CustomerResponseValidator.get_safe_fallback(intent_path=plan.primary_intent, user_question=msg)
    assert "Analytics Avenue" in fallback
    assert "machine learning uses historical data" not in fallback.lower()


def test_case_3_identity_who_are_you():
    """3. 'Who are you?' -> query_type=identity, SUPPORT.company."""
    msg = "Who are you?"
    plan = QueryPlanner.plan_query(msg)
    assert plan.query_type == "identity"
    assert plan.primary_intent == "SUPPORT.company"


def test_case_4_follow_up_reference_what_does_this_mean():
    """4. 'What does this mean?' with prior history -> query_type=follow_up, FOLLOW_UP_REFERENCE."""
    msg = "What does this mean?"
    conv_ctx = {
        "current_program": "machine_learning",
        "has_history": True,
        "previous_assistant_response": "We use gradient boosting algorithms like XGBoost for tabular data predictions."
    }
    plan = QueryPlanner.plan_query(msg, conversation_context=conv_ctx)
    assert plan.query_type == "follow_up"
    assert plan.primary_intent == "FOLLOW_UP_REFERENCE"
    assert "previous_assistant_message" in plan.unresolved_references


def test_case_5_follow_up_reference_what_is_this_means():
    """5. 'What is this means?' -> query_type=follow_up, FOLLOW_UP_REFERENCE."""
    msg = "What is this means?"
    conv_ctx = {
        "has_history": True,
        "previous_assistant_response": "Analytics Avenue provides 100% live practical learning with senior MNC mentors."
    }
    plan = QueryPlanner.plan_query(msg, conversation_context=conv_ctx)
    assert plan.query_type == "follow_up"
    assert plan.primary_intent == "FOLLOW_UP_REFERENCE"


def test_case_6_ml_in_manufacturing():
    """6. 'How is machine learning used in manufacturing?' -> TECHNICAL.ml_application, RAG required."""
    msg = "How is machine learning used in manufacturing?"
    plan = QueryPlanner.plan_query(msg)
    assert "machine_learning" in plan.topics or "ml_application" in plan.topics or "recommendation" in plan.topics
    assert plan.query_type != "identity"

    fallback = CustomerResponseValidator.get_safe_fallback(intent_path="TECHNICAL.ml_application", user_question=msg)
    assert "predictive maintenance" in fallback.lower() or "quality inspection" in fallback.lower() or "manufacturing" in fallback.lower()


def test_case_7_career_gap():
    """7. 'I have a career gap of 3-4 years. How can your course help?' -> COURSE.career_fit."""
    msg = "I have a career gap of 3-4 years. How can your course help?"
    plan = QueryPlanner.plan_query(msg)
    assert plan.primary_intent in ("COURSE.career_fit", "CAREER.transition", "CAREER.recommendation")

    fallback = CustomerResponseValidator.get_safe_fallback(intent_path="COURSE.career_fit", user_question=msg)
    assert "career gap" in fallback.lower() or "manufacturing" in fallback.lower() or "scratch" in fallback.lower()


def test_case_8_value_proposition():
    """8. 'How can your program help me grow in my career?' -> COURSE.value_proposition."""
    msg = "How can your program help me grow in my career?"
    plan = QueryPlanner.plan_query(msg)
    assert plan.primary_intent == "COURSE.value_proposition"

    fallback = CustomerResponseValidator.get_safe_fallback(intent_path="COURSE.value_proposition", user_question=msg)
    assert "live practical learning" in fallback.lower() or "mentors" in fallback.lower() or "projects" in fallback.lower()


def test_case_9_schedule_call_with_consultant():
    """9. 'Schedule a call with consultant' -> SUPPORT.consultation, sales intent, buying intent=True."""
    msg = "Schedule a call with consultant"
    plan = QueryPlanner.plan_query(msg)
    assert plan.primary_intent == "SUPPORT.consultation"
    assert ConsultationHandler.is_buying_intent(msg, plan.primary_intent)


def test_case_10_xgboost():
    """10. 'What is XGBoost?' -> TECHNICAL.machine_learning, RAG required."""
    msg = "What is XGBoost?"
    plan = QueryPlanner.plan_query(msg)
    assert "machine_learning" in plan.topics or "TECHNICAL.machine_learning" in plan.primary_intent


def test_case_11_explain_what_you_just_said():
    """11. 'Can you explain what you just said?' -> FOLLOW_UP_REFERENCE."""
    msg = "Can you explain what you just said?"
    conv_ctx = {"has_history": True, "previous_assistant_response": "ETL pipelines extract, transform, and load data."}
    plan = QueryPlanner.plan_query(msg, conversation_context=conv_ctx)
    assert plan.query_type == "follow_up"
    assert plan.primary_intent == "FOLLOW_UP_REFERENCE"


def test_case_12_what_is_this_standalone():
    """12. 'What is this?' without prior context -> query_type=identity, SUPPORT.company, NOT TECHNICAL.machine_learning."""
    msg = "What is this?"
    plan = QueryPlanner.plan_query(msg, conversation_context=None)
    assert plan.query_type == "identity"
    assert plan.primary_intent == "SUPPORT.company"
    assert "TECHNICAL" not in plan.primary_intent


def test_adversarial_identity_queries():
    """Adversarial queries: none should route to domain TECHNICAL.machine_learning."""
    queries = [
        "who is this",
        "who are you",
        "who am i talking to",
        "can you introduce yourself",
        "tell me about yourself",
        "what company is this",
        "what is your company",
        "what do you guys do",
        "what do you do"
    ]
    for q in queries:
        plan = QueryPlanner.plan_query(q, conversation_context={"current_program": "machine_learning"})
        assert plan.query_type == "identity", f"Failed for query '{q}', got query_type={plan.query_type}"
        assert plan.primary_intent == "SUPPORT.company", f"Failed for query '{q}', got intent={plan.primary_intent}"
        assert "machine_learning" not in plan.primary_intent


def test_evidence_registry_and_provenance_gate():
    """Test request-scoped EvidenceRegistry and strict citation validation."""
    registry = EvidenceRegistry(request_id="req_test_123")
    chunks = [
        {"chunk_id": "canonical_tech_sql", "text": "SQL is structured query language.", "metadata": {"source_type": "technical", "source_authority": 90}},
        {"chunk_id": "canonical_tech_python", "text": "Python is a programming language.", "metadata": {"source_type": "technical", "source_authority": 90}}
    ]
    items = registry.register_chunks(chunks)
    assert len(items) == 2
    assert items[0].evidence_id == "E1"
    assert items[1].evidence_id == "E2"

    prompt_block = registry.get_prompt_evidence_block()
    assert "ALLOWED EVIDENCE IDENTIFIERS: ['E1', 'E2']" in prompt_block
    assert "[E1]" in prompt_block
    assert "[E2]" in prompt_block

    # Valid citation
    is_valid, valid_ids, unknown_ids = registry.validate_citations(["E1", "E2"])
    assert is_valid is True
    assert len(unknown_ids) == 0

    # Invalid / invented citation
    is_valid, valid_ids, unknown_ids = registry.validate_citations(["E1", "ml_core_concepts", "E3"])
    assert is_valid is False
    assert "ml_core_concepts" in unknown_ids
    assert "E3" in unknown_ids


def test_answer_validator_identity_vs_ml_rejection():
    """AnswerValidator must reject machine-learning answers for identity questions."""
    q = "May i know who is this"
    bad_r = "Machine learning is a field of artificial intelligence where algorithms learn patterns from data using supervised learning and XGBoost."
    res = AnswerValidator.validate(user_question=q, ai_response=bad_r, intent="SUPPORT.company")
    assert res.answers_question is False
    assert "identity_query_answered_with_technical_content" in res.failed_checks


def test_meta_template_parameter_count_pre_validation():
    """Test Meta template parameter count validation rejects mismatches before dispatch."""
    lead = Lead(name="Test User", phone="919876543210")
    # fresh_lead_day_1 expects 1 variable: assignee_name
    params = extract_template_params_for_lead("fresh_lead_day_1", lead)
    assert len(params) == 1
    assert len(params) == len(PIPELINE_TEMPLATES["fresh_lead_day_1"]["variables"])

    # presentation_schedule_day_1 expects 4 variables
    params_pres = extract_template_params_for_lead("presentation_schedule_day_1", lead)
    assert len(params_pres) == 4
    assert len(params_pres) == len(PIPELINE_TEMPLATES["presentation_schedule_day_1"]["variables"])
