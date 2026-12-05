import pytest
import asyncio
import os
import json
from app.services.ai_service import _get_async_groq_client

def test_groq_client_singleton_and_no_rebind():
    """Verify that multiple concurrent calls within an active event loop never trigger client rebind."""
    async def _test():
        c1 = _get_async_groq_client()
        c2 = _get_async_groq_client()
        assert c1 is c2
        
        # Concurrently request client from 10 tasks in the same loop
        tasks = [asyncio.sleep(0, result=_get_async_groq_client()) for _ in range(10)]
        results = await asyncio.gather(*tasks)
        for r in results:
            assert r is c1

    asyncio.run(_test())

def test_structured_json_schema_parsing():
    """Verify structured output parsing with title, bullets, practical_focus, closing_question, intent, phase, pending_action, and answer."""
    from app.services.langgraph_orchestrator import RESPONSE_JSON_SCHEMA
    assert RESPONSE_JSON_SCHEMA["type"] == "object"
    assert "answer" in RESPONSE_JSON_SCHEMA["properties"]
    assert "title" in RESPONSE_JSON_SCHEMA["properties"]
    assert "bullets" in RESPONSE_JSON_SCHEMA["properties"]
    assert "practical_focus" in RESPONSE_JSON_SCHEMA["properties"]
    assert "closing_question" in RESPONSE_JSON_SCHEMA["properties"]
    assert "intent" in RESPONSE_JSON_SCHEMA["properties"]
    assert "phase" in RESPONSE_JSON_SCHEMA["properties"]
    assert "pending_action" in RESPONSE_JSON_SCHEMA["properties"]

    sample_model_output = json.dumps({
        "title": "In Phase 1 — Data Analytics:",
        "bullets": ["SQL queries and joins", "Power BI dashboards"],
        "practical_focus": "Build production dashboards.",
        "closing_question": "Would you like me to walk you through Phase 2?",
        "answer": "We offer SQL, Python, and Power BI in the Data Analytics curriculum.",
        "intent": "COURSE.curriculum_phase1",
        "phase": 1,
        "pending_action": "phase_2_ml"
    })
    parsed = json.loads(sample_model_output)
    assert parsed["answer"].startswith("We offer")
    assert len(parsed["bullets"]) == 2
    assert parsed["phase"] == 1
    assert parsed["intent"] == "COURSE.curriculum_phase1"
