import pytest
from app.services.claim_validator import ClaimValidator, ClaimVerificationStatus


def test_claim_validator_supported_facts():
    retrieved_context = (
        "Analytics Avenue is headquartered in Chennai, Tamil Nadu. "
        "The curriculum spans a 90 to 120-day job-ready journey covering Data Analytics, "
        "Machine Learning, and Generative AI with 1:1 mentorship from Senior MNC Data Scientists."
    )
    draft_response = (
        "Analytics Avenue is located in Chennai. Our program is a 90 to 120-day intensive journey "
        "covering Data Analytics, Machine Learning, and Generative AI with 1:1 mentorship from Senior MNC Data Scientists."
    )

    report = ClaimValidator.validate(
        response_text=draft_response,
        retrieved_context=retrieved_context,
        intent_path="COURSE.duration"
    )

    assert report.is_grounded is True
    assert report.safe_to_send is True
    assert report.grounding_score >= 0.70
    assert len(report.high_risk_failures) == 0


def test_claim_validator_blocks_false_placement_guarantee():
    retrieved_context = "Analytics Avenue provides 3-mode interview preparation and dedicated placement assistance."
    draft_response = (
        "We offer a 100% guaranteed job placement for all enrolled candidates with a minimum 10 LPA package!"
    )

    report = ClaimValidator.validate(
        response_text=draft_response,
        retrieved_context=retrieved_context,
        intent_path="CAREER.placement"
    )

    assert report.is_grounded is False
    assert report.safe_to_send is False
    assert any("guarantee" in f.lower() for f in report.high_risk_failures)


def test_claim_validator_blocks_unsupported_headquarters():
    retrieved_context = "Analytics Avenue is headquartered in Chennai, Tamil Nadu."
    draft_response = "Our main headquarters is in Bangalore and we operate from Koramangala."

    report = ClaimValidator.validate(
        response_text=draft_response,
        retrieved_context=retrieved_context,
        intent_path="SUPPORT.location"
    )

    assert report.is_grounded is False
    assert report.safe_to_send is False
    assert any("headquarters" in f.lower() or "location" in f.lower() for f in report.high_risk_failures)


def test_claim_validator_handles_conversational_questions():
    retrieved_context = "Analytics Avenue offers Python, SQL, Power BI, and Machine Learning."
    draft_response = (
        "In Phase 1, you will learn Excel, SQL, Power BI, and Python. "
        "Would you like me to walk you through Phase 2 — Machine Learning?"
    )

    report = ClaimValidator.validate(
        response_text=draft_response,
        retrieved_context=retrieved_context,
        intent_path="COURSE.curriculum_phase1"
    )

    assert report.is_grounded is True
    assert report.safe_to_send is True
