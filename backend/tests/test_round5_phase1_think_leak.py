"""
test_round5_phase1_think_leak.py — Regression Test Suite for Think-Leak Recovery (Phase 1)

Verifies that THINK_LEAK_STRIPPED_AND_RECOVERED fires when think leaks occur
(closed tags, unclosed tags, preambles, and reasoning markers) and returns safe candidate text.
"""

import pytest
from app.services.customer_response_validator import CustomerResponseValidator


def test_think_leak_closed_tag_recovers():
    raw_llm = "<think>\nThe user is asking about the curriculum. We should cover Python and SQL.\n</think>\nOur curriculum covers Python, SQL, modern ETL pipelines, and Generative AI."
    res = CustomerResponseValidator.validate(raw_llm, intent="curriculum", request_id="req-test-1")
    assert res.is_safe is True
    assert res.stripped_response is not None
    assert "Our curriculum covers Python, SQL" in res.stripped_response
    assert "<think>" not in res.stripped_response


def test_think_leak_unclosed_tag_recovers():
    raw_llm = "<think>\nThe user is asking where we are located.\n\nAnalytics Avenue is based in Chennai, Tamil Nadu."
    res = CustomerResponseValidator.validate(raw_llm, intent="support.location", request_id="req-test-2")
    assert res.is_safe is True
    assert res.stripped_response is not None
    assert "Analytics Avenue is based in Chennai" in res.stripped_response
    assert "<think>" not in res.stripped_response


def test_think_leak_preamble_recovers():
    raw_llm = "<thought>\nAnalyzing query about course fees.\n</thought>\nResponse:\nOur course fees vary based on the specific programme and scholarship options."
    res = CustomerResponseValidator.validate(raw_llm, intent="fees", request_id="req-test-3")
    assert res.is_safe is True
    assert res.stripped_response is not None
    assert "Our course fees vary based on" in res.stripped_response
    assert "Response:" not in res.stripped_response


def test_pure_thinking_fails_contract():
    raw_llm = "<think>\nThe user is asking about fees. I should check the context.\n</think>"
    res = CustomerResponseValidator.validate(raw_llm, intent="fees", request_id="req-test-4")
    assert res.is_safe is False
    assert res.should_regenerate is True
