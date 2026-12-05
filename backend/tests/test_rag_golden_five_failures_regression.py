"""
test_rag_golden_five_failures_regression.py — Hard Release Gate Suite for Golden 5 Failures

Verifies 100% satisfaction of the Golden Answer Contract:
- Q1 (Org Overview): Two connected areas (Data & AI learning + Business solutions).
- Q2 (Business Model): Both learning ecosystem + IT/business solutions company.
- Q3 (Differentiator): Practical business application (e.g. demand forecasting in supply chain).
- Q4 (DA Business App): Business decisions, customer churn risk, behavioural patterns.
- Q5 (Practical Problem): Demand forecasting for inventory + Customer analytics for churn/retention.

Hard Invariants Tested:
1. Exact Intent Classification
2. 100% Required Facts Present
3. 0 Forbidden Facts Present
4. 0 Generic Course Catalog Bleed
5. Exact Provenance & Non-Empty Evidence ID
"""

import sys
import os
import pytest
import asyncio
from typing import Dict, Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

# Ensure backend root is on sys.path
sys.path.insert(0, r"c:\Users\Deepak Raj\Deep Learning\crm-whatsapp-integration\backend")

from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.answer_validator import AnswerValidator


GOLDEN_CASES = [
    {
        "id": "Q1",
        "query": "What does Analytics Avenue do?",
        "expected_intent": "ORGANIZATION.overview",
        "expected_faq_id": "AA_Q1_ORG_OVERVIEW",
        "required_facts": [
            "two connected areas",
            "data & ai learning",
            "business solutions",
        ],
        "forbidden_facts": [
            "duration of the course",
            "installment options",
            "4 months full-time",
            "12-16 weeks live",
        ],
    },
    {
        "id": "Q2",
        "query": "So, is Analytics Avenue a training institute or an IT company?",
        "expected_intent": "ORGANIZATION.business_model",
        "expected_faq_id": "AA_Q2_BUSINESS_MODEL",
        "required_facts": [
            "both",
            "learning ecosystem",
            "business solutions",
        ],
        "forbidden_facts": [
            "installment options",
            "fees are 25,000",
            "sql, power bi, python only",
        ],
    },
    {
        "id": "Q3",
        "query": "What makes Analytics Avenue different from a regular EdTech company?",
        "expected_intent": "ORGANIZATION.differentiator",
        "expected_faq_id": "AA_Q3_DIFFERENTIATOR",
        "required_facts": [
            "practical business application",
            "demand forecasting",
            "supply-chain",
        ],
        "forbidden_facts": [
            "1. industry practitioners & senior mnc mentors",
            "guaranteed 1-month industry internship",
            "comprehensive capstone portfolio",
        ],
    },
    {
        "id": "Q4",
        "query": "I’m learning Data Analytics, but how is it actually used inside a company?",
        "expected_intent": "EDUCATION.data_analytics_application",
        "expected_faq_id": "AA_Q5_DA_BUSINESS_APPLICATION",
        "required_facts": [
            "better decisions",
            "churn",
            "behavioural patterns",
        ],
        "forbidden_facts": [
            "installing python and sql",
            "4 months course syllabus",
        ],
    },
    {
        "id": "Q5",
        "query": "Can you give me an example of a practical problem I could actually work on?",
        "expected_intent": "PROJECT.practical_examples",
        "expected_faq_id": "AA_Q6_PRACTICAL_PROBLEM_EXAMPLES",
        "required_facts": [
            "demand forecasting",
            "inventory",
            "customer analytics",
            "churn",
        ],
        "forbidden_facts": [
            "1. python basics",
            "2. sql joins",
        ],
    },
]


def test_golden_intent_classification():
    """Verify 100% accurate intent classification for Q1-Q5."""
    for case in GOLDEN_CASES:
        intent = HierarchicalIntentClassifierV2.classify(case["query"])
        assert intent.full_path == case["expected_intent"], (
            f"Intent mismatch for {case['id']}: expected {case['expected_intent']}, got {intent.full_path}"
        )
        assert intent.confidence >= 0.95, f"Low confidence for {case['id']}: {intent.confidence}"


def test_golden_canonical_faq_match():
    """Verify exact canonical FAQ match and provenance ID for Q1-Q5."""
    for case in GOLDEN_CASES:
        match = CanonicalFactResolutionEngine.match_canonical_faq(case["query"], intent_path=case["expected_intent"])
        assert match is not None, f"Canonical FAQ match failed for {case['id']}: {case['query']}"
        faq_entity, score = match
        assert faq_entity.faq_id == case["expected_faq_id"], (
            f"FAQ ID mismatch for {case['id']}: expected {case['expected_faq_id']}, got {faq_entity.faq_id}"
        )
        assert score >= 0.70, f"Match score too low for {case['id']}: {score}"


def test_golden_fallback_agent_contract():
    """Verify fallback agent delivers canonical answers for Q1-Q5 without catalog bleed."""
    for case in GOLDEN_CASES:
        response = CustomerResponseValidator.get_safe_fallback(
            intent_path=case["expected_intent"],
            user_question=case["query"]
        )
        resp_lower = response.lower()

        # Check required facts
        for req in case["required_facts"]:
            assert req.lower() in resp_lower, (
                f"Missing required fact '{req}' in response for {case['id']}:\n{response}"
            )

        # Check forbidden facts
        for forb in case["forbidden_facts"]:
            assert forb.lower() not in resp_lower, (
                f"Forbidden fact '{forb}' found in response for {case['id']}:\n{response}"
            )

        # Check NO catalog dump (Program 1: Data Analytics, Program 2: Data Engineering)
        assert "program 1:" not in resp_lower, f"Catalog bleed in {case['id']}:\n{response}"
        assert "🎓 program" not in resp_lower, f"Catalog bleed in {case['id']}:\n{response}"


def test_golden_qa_validation_pass():
    """Verify AnswerValidator passes all 6 gates with 100% quality on golden answers."""
    for case in GOLDEN_CASES:
        match = CanonicalFactResolutionEngine.match_canonical_faq(case["query"], intent_path=case["expected_intent"])
        assert match is not None
        faq_entity, _ = match

        validation = AnswerValidator.validate(
            user_question=case["query"],
            ai_response=faq_entity.answer,
            rag_context=faq_entity.answer,
            intent=case["expected_intent"],
            grounding_passed=True,
            grounding_ratio=1.0,
            grounded_count=len(faq_entity.required_facts),
            evidence_ids=[faq_entity.faq_id],
            retrieved_evidence=[{
                "chunk_id": faq_entity.faq_id,
                "content": faq_entity.answer,
                "source_authority": 100
            }]
        )
        assert validation.answers_question, (
            f"QA validation failed for {case['id']}: failed_checks={validation.failed_checks}, reason={validation.reason}"
        )
        assert len(validation.failed_checks) == 0, f"QA failed checks for {case['id']}: {validation.failed_checks}"


if __name__ == "__main__":
    pytest.main(["-v", __file__])
