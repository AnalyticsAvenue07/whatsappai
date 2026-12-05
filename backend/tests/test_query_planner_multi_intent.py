"""
Test Suite for Multi-Intent Query Planner & Decomposition.
"""

import pytest
from app.knowledge.query_planner import QueryPlanner


def test_multi_intent_decomposition():
    query = "Who are your mentors and what projects will I build in data analytics?"
    plan = QueryPlanner.plan_query(query)

    assert plan.query_type in ("compound", "multi_intent")
    assert len(plan.atomic_queries) >= 2

    intents = [aq.intent for aq in plan.atomic_queries]
    assert "COURSE.mentors" in intents
    assert "PROJECT.list" in intents


def test_triple_multi_intent_decomposition():
    query = "Who are your mentors, what projects will I build, and what are the fees?"
    plan = QueryPlanner.plan_query(query)

    assert len(plan.atomic_queries) >= 3
    intents = [aq.intent for aq in plan.atomic_queries]
    assert "COURSE.mentors" in intents
    assert "PROJECT.list" in intents
    assert "ENROLLMENT.fees" in intents


def test_single_intent_query():
    query = "What is the fee for the course?"
    plan = QueryPlanner.plan_query(query)

    assert plan.query_type == "single_intent"
    assert plan.primary_intent == "ENROLLMENT.fees"
