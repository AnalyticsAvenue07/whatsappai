"""
test_production_log_driven_remediations.py — Integration test suite verifying
P0-P2 Production Log-Driven Remediations:
  - Canonical Intent Single Source of Truth & COURSE.value_proposition / COURSE.mentors
  - Answer Validator Query-Specific Slots & No False SQL Mismatches
  - Hard Gate Failure on Unknown Evidence IDs
  - AI Reply Outbound Message Type Persistence (Never CAMPAIGN_DAY_1)
  - Token Budget Progressive Compression
  - Campaign Template Preflight Validation (No 404 spam)
"""

import pytest
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Dict, Any

from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier
from app.knowledge.query_planner import QueryPlanner
from app.services.answer_validator import AnswerValidator
from app.services.outbound_queue import OutboundQueue, QueuePriority
from app.services.token_budget import TokenBudgetManager, TPMTracker
from app.services.campaign_scheduler import CampaignScheduler
from app.database import SessionLocal
from app import crud, models, schemas


def test_canonical_intent_value_proposition_and_mentors():
    """Verify that domain questions resolve to explicit canonical domain intents, not GENERAL.conversational."""
    # Value proposition query
    q1 = "Why i need to join this program because there are lot of programs and courses outside why i need to join in your program"
    res1 = HierarchicalIntentClassifier.classify(q1)
    assert res1.full_path == "COURSE.value_proposition"
    assert res1.family == "COURSE"
    assert res1.sub_intent == "value_proposition"
    assert res1.confidence >= 0.90

    # Mentors query
    q2 = "Who are all the mentors are going to take the classes"
    res2 = HierarchicalIntentClassifier.classify(q2)
    assert res2.full_path == "COURSE.mentors"
    assert res2.family == "COURSE"
    assert res2.sub_intent == "mentors"
    assert res2.confidence >= 0.90

    # Pre-enrollment doubt query
    q3 = "I have a doubt about the program before enrolling"
    res3 = HierarchicalIntentClassifier.classify(q3)
    assert res3.full_path == "COURSE.pre_enrollment_doubt"


def test_query_planner_slots_and_compound_intents():
    """Verify QueryPlanner derives query-specific slots and handles compound doubts."""
    plan_val = QueryPlanner.plan_query("Why should I join Analytics Avenue instead of other institutes?")
    assert plan_val.primary_intent == "COURSE.value_proposition"
    assert "program_differentiation" in plan_val.answer_slots or "mnc_mentors" in plan_val.answer_slots

    plan_mentor = QueryPlanner.plan_query("Who is teaching the data engineering classes?")
    assert plan_mentor.primary_intent == "COURSE.mentors"
    assert "mentor_profiles" in plan_mentor.answer_slots

    plan_compound = QueryPlanner.plan_query("I have some doubts about the program and want to schedule a call with consultant")
    assert plan_compound.query_type == "compound" or "SUPPORT.consultation" in plan_compound.secondary_intents


def test_answer_validator_query_specific_slots_no_sql_mismatch():
    """Verify AnswerValidator does NOT trigger false SQL entity mismatch for value proposition questions."""
    user_q = "Why i need to join this program because there are lot of programs and courses outside why i need to join in your program"
    ai_resp = (
        "Analytics Avenue offers a unique industry-aligned learning model led by senior MNC Data Scientists and Engineers. "
        "Unlike standard recorded courses, you get 100% live practical sessions, hands-on portfolio projects, a guaranteed 1-month "
        "industry internship, and dedicated 1:1 placement assistance."
    )
    rag_ctx = "Analytics Avenue provides live interactive training with senior MNC mentors, portfolio projects, and internship."

    val_res = AnswerValidator.validate(
        user_question=user_q,
        ai_response=ai_resp,
        rag_context=rag_ctx,
        intent="COURSE.value_proposition",
        grounding_ratio=0.92,
        grounded_count=2,
        evidence_ids=["canonical_value_proposition"],
        retrieved_evidence=[{
            "chunk_id": "canonical_value_proposition",
            "content": rag_ctx
        }]
    )

    assert "entity_mismatch:sql" not in val_res.failed_checks
    assert "missing_curriculum_slots" not in val_res.failed_checks
    assert val_res.answers_question is True
    assert val_res.provenance_passed is True


def test_unknown_evidence_id_hard_gate_failure():
    """Verify that citing an unknown/unregistered evidence ID causes a hard QA failure."""
    user_q = "What is SQL?"
    ai_resp = "SQL (Structured Query Language) is the standard language for relational databases."
    rag_ctx = "SQL is used for storing and manipulating data in relational databases."

    # Citation contains an invented chunk_id not in retrieved_evidence
    val_res = AnswerValidator.validate(
        user_question=user_q,
        ai_response=ai_resp,
        rag_context=rag_ctx,
        intent="TECHNICAL.sql",
        grounding_ratio=0.95,
        grounded_count=1,
        evidence_ids=["invented_chunk_999"],
        retrieved_evidence=[{
            "chunk_id": "canonical_tech_sql",
            "content": rag_ctx
        }]
    )

    assert val_res.answers_question is False
    assert val_res.evidence_consistency_passed is False
    assert any("unregistered_evidence_id_cited" in fc for fc in val_res.failed_checks)


def test_outbound_queue_ai_reply_message_type_persistence():
    """Verify that AI replies are stored with message_type == 'AI_REPLY' and NEVER as 'CAMPAIGN_DAY_1'."""
    db = SessionLocal()
    try:
        # Create a test lead
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id="test_ai_lead_999",
                name="Test AI Reply Lead",
                phone="+919876543219",
                email="test_ai_reply@example.com",
                source="test"
            )
        )

        queue = OutboundQueue()
        payload = {
            "phone": lead.phone,
            "message": "Here is the information about our Data Analytics program.",
            "lead_id": lead.id,
            "message_type": "AI_REPLY",
        }

        req_id = f"test_ai_reply_{lead.id}"
        pushed = queue.push("whatsapp", payload, req_id, priority=QueuePriority.USER_REPLY)
        assert pushed is True

        # Query the persisted CommunicationEvent
        event = db.query(models.CommunicationEvent).filter(
            models.CommunicationEvent.lead_id == lead.id
        ).order_by(models.CommunicationEvent.id.desc()).first()

        assert event is not None
        assert event.message_type == "AI_REPLY"
        assert event.message_type != "CAMPAIGN_DAY_1"

        # Cleanup
        db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == lead.id).delete()
        db.query(models.Lead).filter(models.Lead.id == lead.id).delete()
        db.commit()
    finally:
        db.close()


def test_token_budget_progressive_compression():
    """Verify that token budget manager trims text cleanly for compact prompt pacing."""
    tbm = TokenBudgetManager()
    long_rag = "Analytics Avenue Data Analytics " * 200
    trimmed = tbm.trim_rag(long_rag)
    assert len(trimmed) < len(long_rag)
    assert "[...truncated" in trimmed or len(trimmed) <= int(350 * 3.8)


def test_campaign_template_preflight_validation():
    """Verify that campaign scheduler refuses to queue unapproved templates preventing 404 spam."""
    scheduler = CampaignScheduler()
    lead = models.Lead(
        id=99999,
        lead_id="lead_camp_test_99",
        name="Campaign Test Lead",
        phone="+919876543218",
        campaign_day_sent=1,
        campaign_started_at=datetime.now(tz=timezone.utc) - timedelta(days=2),
        last_message_time=None,
        conversation_stage="lead",
        historical_import=False
    )

    # Day 2 template is aa_freshlead_day2_v1 which is not in APPROVED_CAMPAIGN_TEMPLATES
    res = asyncio.run(scheduler._process_lead(lead))
    # Must return False without queueing
    assert res is False
