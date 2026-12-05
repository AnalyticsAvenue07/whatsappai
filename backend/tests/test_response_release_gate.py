import pytest
from app.services.response_release_gate import ResponseReleaseGate, ReleaseGateDecision


def test_response_release_gate_passes_clean_grounded_response():
    draft = (
        "Analytics Avenue is headquartered in Chennai, Tamil Nadu. "
        "Our programmes are delivered via live interactive online weekend sessions nationwide across India, "
        "with monthly offline meetups in Chennai.\n\n"
        "Would you like to know more about our live online batch schedules or course tracks?"
    )
    user_q = "Where is Analytics Avenue located?"
    intent_path = "SUPPORT.location"
    retrieved_context = (
        "Analytics Avenue is headquartered in Chennai, Tamil Nadu, India. "
        "Operational delivery mode: nationwide live online + Chennai monthly offline meetups."
    )

    decision = ResponseReleaseGate.evaluate(
        draft_response=draft,
        user_question=user_q,
        intent_path=intent_path,
        retrieved_context=retrieved_context
    )

    assert decision.safe_to_send is True
    assert decision.action_required == "SEND"
    assert decision.no_internal_artifacts is True
    assert decision.grounded is True
    assert len(decision.blocked_reasons) == 0


def test_response_release_gate_blocks_internal_artifacts():
    draft = (
        "[E1] [Source: FAQ 2026.pdf]\n"
        "Question: Where is the office located?\n"
        "Answer: The office is at Awfis Pinnacle, Chennai."
    )
    user_q = "Where is your office?"
    intent_path = "SUPPORT.location"
    retrieved_context = "The office is at Awfis Pinnacle, Chennai."

    decision = ResponseReleaseGate.evaluate(
        draft_response=draft,
        user_question=user_q,
        intent_path=intent_path,
        retrieved_context=retrieved_context,
        attempt=1
    )

    assert decision.safe_to_send is False
    assert decision.no_internal_artifacts is False
    assert decision.action_required in ("SAFE_FALLBACK", "REGENERATE")
    assert any("artifact" in r.lower() for r in decision.blocked_reasons)


def test_response_release_gate_blocks_think_tag_leaks():
    draft = (
        "<think>The user wants to know about SQL module.</think>\n"
        "In Phase 1, you will learn SQL queries, joins, window functions, and database indexing."
    )
    user_q = "Tell me about SQL in the course"
    intent_path = "TECHNICAL.sql"
    retrieved_context = "SQL covers queries, joins, window functions, and indexing."

    decision = ResponseReleaseGate.evaluate(
        draft_response=draft,
        user_question=user_q,
        intent_path=intent_path,
        retrieved_context=retrieved_context,
        attempt=1
    )

    assert decision.safe_to_send is False
    assert decision.no_internal_artifacts is False
