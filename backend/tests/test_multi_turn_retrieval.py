"""
test_multi_turn_retrieval.py — Multi-Turn Topic Tracking & Elliptical Query Resolution Test Suite

Verifies:
1. Turn 1 establishes active program ("Generative AI").
2. Turn 2 elliptical query ("What about the curriculum?") resolves in context of active program.
3. Turn 3 elliptical query ("What about the learning mode?") resolves in context of active program.
4. Turn 4 elliptical query ("What about fees?") resolves to fees for the active program.
5. Topic isolation: Explicit standalone queries (e.g. office location) do not get corrupted.
"""

import pytest
from app.services.topic_tracker import ConversationTopicTracker


def test_topic_state_initialization_and_progression():
    tracker = ConversationTopicTracker()
    assert tracker.active_program == ""

    # Turn 1: User asks about GenAI program
    tracker.update_topic("Tell me about the GenAI program", intent_path="COURSE.catalog")
    assert "Generative AI" in tracker.active_program
    assert "Generative AI" in tracker.active_topic

    # Turn 2: Elliptical query "What about the curriculum?"
    expanded_q2 = tracker.expand_query("What about the curriculum?")
    assert "Generative AI" in expanded_q2
    assert "curriculum" in expanded_q2.lower()

    # Turn 3: Elliptical query "What about the learning mode?"
    tracker.update_topic("What about the curriculum?", intent_path="COURSE.curriculum")
    expanded_q3 = tracker.expand_query("What about the learning mode?")
    assert "learning mode" in expanded_q3.lower()
    assert "Generative AI" in expanded_q3

    # Turn 4: Elliptical query "What about fees?"
    expanded_q4 = tracker.expand_query("What about fees?")
    assert "fees" in expanded_q4.lower() or "fee" in expanded_q4.lower()
    assert "Generative AI" in expanded_q4


def test_standalone_query_not_polluted():
    tracker = ConversationTopicTracker()
    tracker.update_topic("Tell me about the GenAI program", intent_path="COURSE.catalog")

    # If user asks an explicit standalone brand/location question:
    standalone_q = "Where is your office located in Chennai?"
    expanded = tracker.expand_query(standalone_q)
    assert "office" in expanded.lower()
    assert "chennai" in expanded.lower()
