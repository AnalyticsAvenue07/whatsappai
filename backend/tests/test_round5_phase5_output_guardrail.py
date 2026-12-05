"""
test_round5_phase5_output_guardrail.py — Regression Test Suite for Outbound Output Guardrail (Phase 5)

Verifies that OutputGuardrail blocks and sanitizes leaks, [Source:] brackets, and unclosed think blocks.
"""

import pytest
from app.services.output_guardrail import OutputGuardrail


def test_guardrail_blocks_source_brackets():
    raw_msg = "[Source: doc.pdf | Collection: org | Relevance: 0.90]\nAnalytics Avenue is located in Chennai."
    res = OutputGuardrail.sanitize(raw_msg, intent_path="support.location", user_question="where are you?", request_id="guard-1")
    assert res.is_clean is True
    assert res.was_modified is True
    assert "[Source:" not in res.text
    assert "Analytics Avenue is located in Chennai" in res.text or "Chennai" in res.text


def test_guardrail_blocks_think_leak():
    raw_msg = "<think>\nThe user is asking for curriculum.\n</think>\nOur curriculum covers Python and SQL."
    res = OutputGuardrail.sanitize(raw_msg, intent_path="curriculum", user_question="tell me about curriculum", request_id="guard-2")
    assert res.is_clean is True
    assert res.was_modified is True
    assert "<think>" not in res.text
    assert "Our curriculum covers Python and SQL" in res.text


def test_guardrail_passes_clean_response():
    raw_msg = "Our course fees vary based on scholarship options. Flexible 0% EMI plans are available."
    res = OutputGuardrail.sanitize(raw_msg, intent_path="fees", user_question="how much?", request_id="guard-3")
    assert res.is_clean is True
    assert res.was_modified is False
    assert res.text == raw_msg
