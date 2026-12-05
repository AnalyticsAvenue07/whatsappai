import pytest
from app.services.customer_response_validator import CustomerResponseValidator


def test_customer_response_validator_blocks_evaluator_markers():
    bad_responses = [
        "[E1] [Source: FAQ 2026.pdf] The course duration is 90 days.",
        "[E2] We cover Python and SQL.",
        "User Question: What is the fee? Chatbot Answer Suggestion: The fee is flexible with EMI.",
        "Question: How long is the course?\nAnswer: It is 90-120 days.",
        "<think>Planning the response</think> Welcome to Analytics Avenue.",
        "Here is the golden dataset evaluation output:",
    ]

    for bad in bad_responses:
        result = CustomerResponseValidator.validate(bad)
        assert result.is_safe is False, f"Expected validator to reject: {bad!r}"


def test_customer_response_validator_accepts_clean_sales_replies():
    good_responses = [
        "In Phase 1 (Data Analytics), you will learn Excel, SQL, Power BI, and Python along with 6 hands-on business projects.\n\nWould you like me to walk you through Phase 2 — Machine Learning?",
        "Analytics Avenue is headquartered in Chennai (Awfis Rajkamal Pinnacle, Nungambakkam). We deliver live interactive weekend sessions nationwide across India.\n\nWould you like to know more about our upcoming batch schedules?",
        "Our course fees depend on the specific program track you choose. We also offer 0% interest EMI options.\n\nWould you like to schedule a 1:1 consultation to assess your profile and track options?",
    ]

    for good in good_responses:
        result = CustomerResponseValidator.validate(good)
        assert result.is_safe is True, f"Expected validator to accept: {good!r}"
