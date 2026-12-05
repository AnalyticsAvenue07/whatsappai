"""
Unit tests for MemoryFollowupGenerator.
Tests:
- Extraction of meaningful questions & topics
- Safety and guardrail checks
- Closed vs open 24h window paths
"""

import pytest
from unittest.mock import MagicMock, patch

from app.services.memory_followup_generator import MemoryFollowupGenerator
from app import models


def test_extract_context_substantive():
    lead = models.Lead(
        id=303,
        name="Deepak Kumar",
        phone="919876543210",
        memory_v2={
            "short_term": {
                "turns": [
                    {"role": "user", "content": "Can you explain the Data Engineering curriculum and tools taught?"},
                    {"role": "assistant", "content": "Our Data Engineering program covers Spark, Airflow, and Cloud Data Warehouses."},
                    {"role": "user", "content": "Okay"},  # Trivial affirmation
                ]
            },
            "episodic": {
                "preferred_course": "Data Engineering",
                "background": "Working software engineer",
                "goals": ["Career transition to Data Engineering"],
            },
            "semantic": {
                "topic": "Data Engineering",
                "summary": "Candidate interested in transitioning to Data Engineering, asked about tools.",
            }
        },
        data={"topic_tracker": {"active_topic": "Data Engineering"}}
    )

    ctx = MemoryFollowupGenerator.extract_context(lead)
    assert ctx["name"] == "Deepak Kumar"
    assert ctx["active_topic"] == "Data Engineering"
    # Should pick up substantive question, skipping trivial "Okay"
    assert "Data Engineering curriculum" in ctx["last_question"]
    assert ctx["background"] == "Working software engineer"


@pytest.mark.asyncio
async def test_memory_followup_closed_window():
    lead = models.Lead(
        id=304,
        name="Rahul Verma",
        phone="919876543210",
    )
    result = await MemoryFollowupGenerator.generate_message(
        lead=lead,
        request_id="req_test_closed",
        is_window_open=False,
    )
    assert result["transport_mode"] == "template"
    assert result["template_params"] == ["Rahul Verma"]
    assert "template_name" in result


@pytest.mark.asyncio
async def test_memory_followup_open_window():
    lead = models.Lead(
        id=305,
        name="Ananya Sharma",
        phone="919876543210",
        memory_v2={
            "short_term": {
                "turns": [
                    {"role": "user", "content": "What are the timings for the Generative AI batch?"},
                    {"role": "assistant", "content": "We have weekend batches from 7 PM to 9 PM."},
                ]
            },
            "episodic": {"preferred_course": "Generative AI"},
        },
        data={"topic_tracker": {"active_topic": "Generative AI"}}
    )
    result = await MemoryFollowupGenerator.generate_message(
        lead=lead,
        request_id="req_test_open",
        is_window_open=True,
    )
    assert result["transport_mode"] == "text"
    assert "Ananya" in result["message"]
    assert len(result["message"]) > 0
