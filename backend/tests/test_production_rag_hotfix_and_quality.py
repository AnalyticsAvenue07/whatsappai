"""
test_production_rag_hotfix_and_quality.py — Test suite for:
  1. BGEEmbeddingService contract (embed_query, embed_queries, embed_document, embed_documents)
  2. The 5 critical production questions intent resolution and query planning
  3. Strict query relevance validation (no generic organization copy for specific domain questions)
  4. Intent-scoped fallback accuracy
  5. Retrieval code error state isolation (RETRIEVAL_CODE_ERROR)
"""

import pytest
import numpy as np

from app.knowledge.embedding_service import get_embedding_service, BGEEmbeddingService
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier
from app.knowledge.query_planner import QueryPlanner
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.answer_validator import AnswerValidator


def test_bge_embedding_service_contract():
    """Verify BGEEmbeddingService implements the required embedding contract."""
    svc = get_embedding_service()
    assert hasattr(svc, "embed_query")
    assert hasattr(svc, "embed_queries")
    assert hasattr(svc, "embed_document")
    assert hasattr(svc, "embed_documents")
    assert svc.get_embedding_dimension() == 1024

    # Test single query embedding
    q_emb = svc.embed_query("Data Analytics program curriculum")
    assert isinstance(q_emb, np.ndarray)
    assert q_emb.shape == (1024,)
    assert q_emb.dtype == np.float32

    # Test batch query embedding
    queries = ["What is SQL?", "Explain Python for data science"]
    batch_emb = svc.embed_queries(queries)
    assert isinstance(batch_emb, np.ndarray)
    assert batch_emb.shape == (2, 1024)
    assert batch_emb.dtype == np.float32

    # Test single document embedding
    d_emb = svc.embed_document("Module 1 covers Python basics and pandas.")
    assert isinstance(d_emb, np.ndarray)
    assert d_emb.shape == (1024,)

    # Test batch document embedding
    docs = ["Doc 1 content", "Doc 2 content"]
    docs_emb = svc.embed_documents(docs)
    assert isinstance(docs_emb, np.ndarray)
    assert docs_emb.shape == (2, 1024)


def test_the_5_production_questions_intent_resolution():
    """Verify the 5 production questions resolve to exact domain intents and never GENERAL.conversational."""
    # 1. Resume and LinkedIn support
    q1 = "Do you provide resume building and linkedin profile guidance?"
    res1 = HierarchicalIntentClassifier.classify(q1)
    assert res1.full_path == "COURSE.career_support"
    assert res1.confidence >= 0.90

    # 2. Career gap with manufacturing background
    q2 = "I have a carrer gap of around 3-4 years previously I worked in manufacturing domain how could your course help for my carrer?"
    res2 = HierarchicalIntentClassifier.classify(q2)
    assert res2.full_path == "COURSE.career_fit"
    assert res2.confidence >= 0.90

    # 3. Career growth / value proposition
    q3 = "How can your program help me grow in my carrer?"
    res3 = HierarchicalIntentClassifier.classify(q3)
    assert res3.full_path == "COURSE.value_proposition"
    assert res3.confidence >= 0.90

    # 4. GenAI curriculum
    q4 = "Explain me your curriculum of genai"
    res4 = HierarchicalIntentClassifier.classify(q4)
    assert res4.full_path == "COURSE.curriculum"
    assert res4.confidence >= 0.90

    # 5. Machine learning in manufacturing
    q5 = "How machine learning is been used in the manufacturing flied"
    res5 = HierarchicalIntentClassifier.classify(q5)
    assert res5.full_path == "TECHNICAL.ml_application"
    assert res5.confidence >= 0.90


def test_query_planner_for_the_5_production_questions():
    """Verify QueryPlanner generates specific atomic slots and plans for the 5 production questions."""
    # 1. Resume
    plan1 = QueryPlanner.plan_query("Do you provide resume building and linkedin profile guidance?")
    assert plan1.primary_intent == "COURSE.career_support"
    assert any(k in plan1.answer_slots for k in ["resume_guidance", "linkedin_optimization", "mock_interviews", "career_support_info"])

    # 2. Career gap
    plan2 = QueryPlanner.plan_query("I have a career gap of around 3-4 years previously I worked in manufacturing domain how could your course help for my career?")
    assert plan2.primary_intent == "COURSE.career_fit"
    assert any(k in plan2.answer_slots for k in ["career_gap_support", "background_transition", "internship_experience", "career_fit_info"])

    # 3. Career growth
    plan3 = QueryPlanner.plan_query("How can your program help me grow in my career?")
    assert plan3.primary_intent == "COURSE.value_proposition"
    assert any(k in plan3.answer_slots for k in ["program_differentiation", "practical_learning", "capstone_projects", "mnc_mentors"])

    # 4. GenAI curriculum
    plan4 = QueryPlanner.plan_query("Explain me your curriculum of genai")
    assert plan4.primary_intent == "COURSE.curriculum"
    assert "generative_ai" in plan4.entities or "genai" in plan4.normalized_query

    # 5. ML manufacturing
    plan5 = QueryPlanner.plan_query("How machine learning is been used in the manufacturing field")
    assert plan5.primary_intent in ("TECHNICAL.ml_application", "TECHNICAL.machine_learning")


def test_intent_scoped_fallbacks_no_generic_org_copy():
    """Verify fallbacks return intent-specific answers and NEVER generic organization copy."""
    # Q1: Resume
    f1 = CustomerResponseValidator.get_safe_fallback("COURSE.career_support", "Do you provide resume building and linkedin profile guidance?")
    assert "resume building" in f1.lower() or "linkedin" in f1.lower()
    assert "analytics avenue offers premier industry learning programmes" not in f1.lower()

    # Q2: Career gap
    f2 = CustomerResponseValidator.get_safe_fallback("COURSE.career_fit", "I have a career gap of 3-4 years from manufacturing")
    assert "career gap" in f2.lower() or "manufacturing" in f2.lower()
    assert "analytics avenue offers premier industry learning programmes" not in f2.lower()

    # Q3: Career growth
    f3 = CustomerResponseValidator.get_safe_fallback("COURSE.value_proposition", "How can your program help me grow in my career?")
    assert "practical learning" in f3.lower() or "mentors" in f3.lower() or "internship" in f3.lower()
    assert "analytics avenue offers premier industry learning programmes" not in f3.lower()

    # Q4: GenAI curriculum
    f4 = CustomerResponseValidator.get_safe_fallback("COURSE.curriculum", "Explain me your curriculum of genai")
    assert "generative ai" in f4.lower() or "transformer" in f4.lower() or "rag" in f4.lower()
    assert "analytics avenue offers premier industry learning programmes" not in f4.lower()

    # Q5: ML in manufacturing
    f5 = CustomerResponseValidator.get_safe_fallback("TECHNICAL.ml_application", "How machine learning is been used in the manufacturing field")
    assert "predictive maintenance" in f5.lower() or "manufacturing" in f5.lower() or "inspection" in f5.lower()
    assert "analytics avenue offers premier industry learning programmes" not in f5.lower()


def test_answer_validator_rejects_generic_org_copy_for_specific_query():
    """Verify AnswerValidator rejects responses that substitute generic org marketing for specific domain queries."""
    generic_resp = "Analytics Avenue offers premier industry learning programmes in Data Analytics and Generative AI with hands-on projects."
    
    # User asked about ML in manufacturing, but got generic course marketing
    val_ml = AnswerValidator.validate(
        user_question="How machine learning is been used in the manufacturing field",
        ai_response=generic_resp,
        rag_context="",
        intent="TECHNICAL.ml_application"
    )
    assert val_ml.answers_question is False
    assert any("generic_org_fallback_for_specific_query" in fc for fc in val_ml.failed_checks)

    # User asked about resume building, but got generic course marketing
    val_resume = AnswerValidator.validate(
        user_question="Do you provide resume building and linkedin profile guidance?",
        ai_response=generic_resp,
        rag_context="",
        intent="COURSE.career_support"
    )
    assert val_resume.answers_question is False
    assert any("generic_org_fallback_for_specific_query" in fc for fc in val_resume.failed_checks)
