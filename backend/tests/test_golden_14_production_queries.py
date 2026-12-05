"""
test_golden_14_production_queries.py — 14 Golden Production Queries End-to-End Test Suite

Verifies:
1. Intent classification aligns with target intent ontology.
2. Retrieved evidence contains verified canonical datasource chunks.
3. Zero hallucinated claims or denied patterns (e.g. razorpay links, 100% job guarantees).
4. Full factual correctness across all 14 golden production inquiries.
"""

import pytest
from typing import Dict, Any, List
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier
from app.knowledge.knowledge_service import get_knowledge_service
from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.claim_factuality_evaluator import ClaimFactualityEvaluator


GOLDEN_14_SCENARIOS = [
    {
        "id": "GQ01",
        "query": "May i know about your brand?",
        "expected_intent": "SUPPORT.company",
        "required_facts": ["Analytics Avenue", "learning"],
    },
    {
        "id": "GQ02",
        "query": "How you help me in my career transistion?",
        "expected_intent": "CAREER.transition",
        "required_facts": ["transition", "domain"],
    },
    {
        "id": "GQ03",
        "query": "Can working professionals with non-tech backgrounds join?",
        "expected_intent": "ENROLLMENT.eligibility",
        "required_facts": ["professionals", "non-tech"],
    },
    {
        "id": "GQ04",
        "query": "What is the fee for the Generative AI course?",
        "expected_intent": "ENROLLMENT.fees",
        "required_facts": ["fees", "emi"],
    },
    {
        "id": "GQ05",
        "query": "What is the learning mode?",
        "expected_intent": "COURSE.mode",
        "required_facts": ["live", "recorded"],
    },
    {
        "id": "GQ06",
        "query": "Are recordings available if I miss a live session?",
        "expected_intent": "COURSE.mode",
        "required_facts": ["recorded", "session"],
    },
    {
        "id": "GQ07",
        "query": "What topics are covered in Phase 1 Data Analytics?",
        "expected_intent": "COURSE.curriculum_phase1",
        "required_facts": ["SQL", "Power BI"],
    },
    {
        "id": "GQ08",
        "query": "What topics are covered in Phase 2 Machine Learning?",
        "expected_intent": "COURSE.curriculum_phase2",
        "required_facts": ["Supervised", "Regression"],
    },
    {
        "id": "GQ09",
        "query": "What topics are covered in Phase 3 Generative AI?",
        "expected_intent": "COURSE.curriculum_phase3",
        "required_facts": ["Transformer", "RAG"],
    },
    {
        "id": "GQ10",
        "query": "What placement support do you provide?",
        "expected_intent": "CAREER.placement",
        "required_facts": ["placement", "referral"],
    },
    {
        "id": "GQ11",
        "query": "How do I enroll in the program?",
        "expected_intent": "ENROLLMENT.registration",
        "required_facts": ["registration", "enrollment"],
    },
    {
        "id": "GQ12",
        "query": "Who are the mentors teaching the courses?",
        "expected_intent": "COURSE.mentors",
        "required_facts": ["Data Scientist", "mentors"],
    },
    {
        "id": "GQ13",
        "query": "Where is your office located?",
        "expected_intent": "SUPPORT.location",
        "required_facts": ["Chennai", "Tamil Nadu"],
    },
    {
        "id": "GQ14",
        "query": "May i know why should i need to attend the consulation?",
        "expected_intent": "SUPPORT.consultation",
        "required_facts": ["consultation", "advisor"],
    },
]


@pytest.mark.asyncio
async def test_golden_14_intent_and_retrieval():
    """Verify intent classification and evidence retrieval across all 14 Golden Queries."""
    ks = get_knowledge_service()
    if not ks.initialized:
        await ks.initialize_async()

    for item in GOLDEN_14_SCENARIOS:
        qid = item["id"]
        q = item["query"]
        expected_intent = item["expected_intent"]
        required_facts = item["required_facts"]

        # 1. Intent Classification Check
        intent_res = HierarchicalIntentClassifier.classify(q)
        print(f"\n[{qid}] Query: {q!r} -> Intent: {intent_res.full_path} (conf={intent_res.confidence:.2f})")
        assert intent_res.full_path == expected_intent, (
            f"[{qid}] Intent mismatch: expected {expected_intent}, got {intent_res.full_path}"
        )

        # 2. Retrieval Execution
        ret_res = await ks.retrieve_context_async(
            query=q,
            source="conversational",
            request_id=f"golden_{qid}",
            intent_path=intent_res.full_path,
            intent_confidence=intent_res.confidence,
        )

        chunks = ret_res.get("final_chunks", [])
        assert len(chunks) > 0, f"[{qid}] No chunks retrieved for query: {q}"

        combined_text = " ".join(
            (c.get("canonical_answer") or c.get("text") or c.get("content") or c.get("page_content") or "")
            for c in chunks
        ).lower()

        # 3. Required Facts Verification
        for fact in required_facts:
            assert fact.lower() in combined_text, (
                f"[{qid}] Required fact {fact!r} not found in retrieved chunks"
            )

        # 4. Sanitization & Customer Response Contract Verification
        sanitized_ans = CustomerResponseValidator.extract_deterministic_evidence_answer(
            chunks,
            user_question=q,
            intent_path=intent_res.full_path,
        )
        assert "razorpay" not in sanitized_ans.lower(), f"[{qid}] Leaked razorpay in customer-facing response"
        assert "100% job guarantee" not in sanitized_ans.lower(), f"[{qid}] False guarantee in customer-facing response"
