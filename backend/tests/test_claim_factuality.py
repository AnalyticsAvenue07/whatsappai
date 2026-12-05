"""
test_claim_factuality.py — Test Suite for Atomic Claim Decomposition and Grounding

Verifies:
1. Atomic claim decomposition splits text into discrete factual statements.
2. Supported claims match evidence chunks and map to evidence IDs.
3. Unsupported claims are identified and prevent QA pass (passed = False).
4. Contradicted claims (e.g. 100% job guarantee) are caught and flagged.
5. Invariant: unsupported_claims_count == 0 for QA pass.
"""

import pytest
from app.services.claim_factuality_evaluator import (
    ClaimFactualityEvaluator,
    ClaimSupportStatus,
)


def test_claim_decomposition():
    text = (
        "The Data Engineering + Generative AI Program is 16 weeks long. "
        "Sessions are held live online every Saturday. "
        "The fee is INR 45,000 + GST. "
        "Would you like to speak to a consultant?"
    )
    claims = ClaimFactualityEvaluator.decompose_claims(text)
    # The CTA question should be filtered out
    assert len(claims) == 3
    assert "16 weeks long" in claims[0]
    assert "Saturday" in claims[1]
    assert "45,000" in claims[2]


def test_claim_evaluation_fully_supported():
    evidence = [
        {
            "chunk_id": "faq_chunk_147",
            "text": "The fee for the Data Engineering + Generative AI Program is INR 45,000 + GST with flexible EMI options available."
        },
        {
            "chunk_id": "faq_chunk_143",
            "text": "The program duration is 16 weeks with live interactive sessions scheduled every Saturday."
        }
    ]
    response = "The program is 16 weeks with live sessions on Saturday. The fee is INR 45,000 + GST."
    res = ClaimFactualityEvaluator.evaluate(response, evidence)

    assert res.passed is True
    assert res.supported_claims_count == 2
    assert res.unsupported_claims_count == 0
    assert res.contradicted_claims_count == 0
    assert res.support_ratio == 1.0
    for claim in res.claims:
        assert claim.support_status == ClaimSupportStatus.SUPPORTED
        assert len(claim.evidence_ids) > 0


def test_claim_evaluation_unsupported_claim_fails_gate():
    evidence = [
        {
            "chunk_id": "faq_chunk_147",
            "text": "The fee for the Data Engineering + Generative AI Program is INR 45,000 + GST."
        }
    ]
    # Response contains an unsupported factual claim about London office and free housing
    response = "The fee is INR 45,000 + GST. We also provide free housing at our London office."
    res = ClaimFactualityEvaluator.evaluate(response, evidence)

    assert res.passed is False
    assert res.supported_claims_count == 1
    assert res.unsupported_claims_count == 1
    assert len(res.unsupported_claims) == 1
    assert "London" in res.unsupported_claims[0]


def test_claim_evaluation_contradicted_guarantee_fails_gate():
    evidence = [
        {
            "chunk_id": "org_chunk_16",
            "text": "We provide placement support across three channels: referral network, corporate drives, and career assistance."
        }
    ]
    # False claim promising 100% job guarantee
    response = "We provide a 100% job guarantee and money-back promise."
    res = ClaimFactualityEvaluator.evaluate(response, evidence)

    assert res.passed is False
    assert res.contradicted_claims_count == 1
    assert len(res.contradicted_claims) == 1
    assert res.claims[0].support_status == ClaimSupportStatus.CONTRADICTED
