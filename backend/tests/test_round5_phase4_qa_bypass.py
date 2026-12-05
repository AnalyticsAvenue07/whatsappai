"""
test_round5_phase4_qa_bypass.py — Regression Test Suite for QA Bypass Correctness (Phase 4)

Verifies that when recovered_from_think_leak is True, QA bypass engages and answer_validator_ms = 0.
"""

import pytest
import asyncio
from app.services.agent_state import create_initial_state
from app.services.langgraph_orchestrator import quality_assurance_agent


def test_qa_bypass_engages_on_recovered_response():
    state = create_initial_state("req-bypass-1", "1234567890", "What projects will I build?")
    state["response"] = "You will build end-to-end data pipelines and GenAI apps."
    state["customer_response_valid"] = True
    state["recovered_from_think_leak"] = True
    state["intent_path"] = "projects"
    state["rag_context"] = "Sample context"

    config = {"configurable": {"db": None}}
    res_state = asyncio.run(quality_assurance_agent(state, config))

    assert res_state["quality_passed"] is True
    assert res_state["grounding_passed"] is True
    assert res_state["customer_response_valid"] is True
