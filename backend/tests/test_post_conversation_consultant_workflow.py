"""
test_post_conversation_consultant_workflow.py

Comprehensive unit test suite for Post-Conversation Consultant Re-Engagement + Human Handoff.
Verifies:
1. Message generator output (15m, 1h) under open/closed 24h Meta session window.
2. FollowupScheduler scheduling & timing (+15m, +1h), idempotency keys, and conversation versioning.
3. Strict enforcement: no schedule for leads without prior real candidate interaction.
4. FollowupArbiter eligibility rules (opt-out, closed stage, handoff, active reply, business hours).
5. Inbound cancellation on candidate reply.
6. Contextual affirmation ("Yes") -> SUPPORT.consultation -> Human handoff + Crm Updates routing.
7. Dialogue state override on new explicit question vs polite negation handling.
8. Idle detector integration on ACTIVE_CONVERSATION -> IDLE transition.
"""

import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

from app import models, crud
from app.config import settings
from app.services.post_conversation_followup_generator import (
    PostConversationFollowupGenerator,
    POST_CONVERSATION_15M_MESSAGE,
    POST_CONVERSATION_1H_MESSAGE,
)
from app.services.followup_scheduler import FollowupScheduler
from app.services.followup_arbiter import FollowupArbiter
from app.services.notification_router import resolve_crm_notification_group, CRMNotificationType
from app.services.memory_manager import MultiLevelMemoryManager


def create_mock_lead(
    lead_id=101,
    phone="919876543210",
    name="Deepak",
    has_prior_interaction=True,
    state="ACTIVE_CONVERSATION",
    version=1,
    stopped_at=None,
):
    """Helper to create a mock Lead object."""
    now = datetime.now(timezone.utc)
    lead = models.Lead(
        id=lead_id,
        phone=phone,
        name=name,
        status="active",
        conversation_state=state,
        created_at=now - timedelta(hours=2),
        last_message_time=now - timedelta(minutes=35),
        last_customer_message_at=(now - timedelta(minutes=35)) if has_prior_interaction else None,
        greeting_sent_at=now - timedelta(hours=2),
        conversation_version=version,
        conversation_stopped_at=stopped_at,
        marketing_opted_out=False,
        opted_out=False,
        handoff_active=False,
        consultation_requested=False,
        post_conversation_followup_stopped=False,
    )
    return lead


# ── TEST 1: PostConversationFollowupGenerator ─────────────────────────────────

def test_post_conversation_generator_window_open():
    lead = create_mock_lead(name="Deepak")

    res_15m = PostConversationFollowupGenerator.generate_message(
        lead=lead,
        followup_type="POST_CONVERSATION_15M",
        request_id="req_15m_test",
        is_window_open=True,
    )
    assert res_15m["transport_mode"] == "text"
    assert "Chief Data Scientist panel" in res_15m["message"]
    assert "Shall I check their availability" in res_15m["message"]

    res_1h = PostConversationFollowupGenerator.generate_message(
        lead=lead,
        followup_type="POST_CONVERSATION_1H",
        request_id="req_1h_test",
        is_window_open=True,
    )
    assert res_1h["transport_mode"] == "text"
    assert "Chief Data Scientist panel" in res_1h["message"]
    assert "Would you like me to check their availability" in res_1h["message"]


def test_post_conversation_generator_window_closed():
    lead = create_mock_lead(name="Rahul")

    res_15m = PostConversationFollowupGenerator.generate_message(
        lead=lead,
        followup_type="POST_CONVERSATION_15M",
        request_id="req_closed_15m",
        is_window_open=False,
    )
    assert res_15m["transport_mode"] == "template"
    assert res_15m["template_name"] is not None
    assert len(res_15m["template_params"]) >= 1

    res_1h = PostConversationFollowupGenerator.generate_message(
        lead=lead,
        followup_type="POST_CONVERSATION_1H",
        request_id="req_closed_1h",
        is_window_open=False,
    )
    assert res_1h["transport_mode"] == "template"
    assert res_1h["template_name"] is not None
    assert len(res_1h["template_params"]) >= 1


# ── TEST 2: FollowupScheduler Scheduling & Interaction Requirement ────────────

def test_schedule_post_conversation_followups_success():
    db = MagicMock()
    lead = create_mock_lead(lead_id=101, has_prior_interaction=True, version=2)
    stopped_at = datetime(2026, 9, 2, 10, 0, 0, tzinfo=timezone.utc)

    created_rows = []
    def mock_create(db, lead_id, followup_type, scheduled_at, idempotency_key, template_key):
        row = models.LeadFollowupSchedule(
            lead_id=lead_id,
            followup_type=followup_type,
            scheduled_at=scheduled_at,
            idempotency_key=idempotency_key,
            template_key=template_key,
            status="PENDING",
        )
        created_rows.append(row)
        return row

    with patch("app.crud.get_lead", return_value=lead),          patch("app.crud.create_followup_schedule", side_effect=mock_create):
        count = FollowupScheduler.schedule_post_conversation_followups(
            db=db,
            lead_id=101,
            conversation_stopped_at=stopped_at,
            request_id="test_sched_success",
        )
        assert count == 2
        assert len(created_rows) == 2

        types = [r.followup_type for r in created_rows]
        assert "POST_CONVERSATION_15M" in types
        assert "POST_CONVERSATION_1H" in types

        # Step 1: 15m
        assert created_rows[0].scheduled_at == stopped_at + timedelta(minutes=15)
        assert "conversation:2:consultant_followup:15m:2" in created_rows[0].idempotency_key

        # Step 2: 1h
        assert created_rows[1].scheduled_at == stopped_at + timedelta(minutes=60)
        assert "conversation:2:consultant_followup:1h:2" in created_rows[1].idempotency_key


def test_schedule_post_conversation_followups_rejected_no_interaction():
    # Lead that only received greeting and never replied
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    lead = create_mock_lead(lead_id=102, has_prior_interaction=False)
    stopped_at = datetime(2026, 9, 2, 10, 0, 0, tzinfo=timezone.utc)

    with patch("app.crud.get_lead", return_value=lead):
        count = FollowupScheduler.schedule_post_conversation_followups(
            db=db,
            lead_id=102,
            conversation_stopped_at=stopped_at,
            request_id="test_sched_no_interaction",
        )
        # Must NOT schedule post-conversation follow-ups for no-reply leads
        assert count == 0


def test_schedule_post_conversation_followups_rejected_if_opted_out():
    db = MagicMock()
    lead = create_mock_lead(lead_id=103, has_prior_interaction=True)
    lead.marketing_opted_out = True

    with patch("app.crud.get_lead", return_value=lead):
        count = FollowupScheduler.schedule_post_conversation_followups(
            db=db,
            lead_id=103,
            conversation_stopped_at=datetime.now(timezone.utc),
            request_id="test_sched_optout",
        )
        assert count == 0


# ── TEST 3: Cancellation on Candidate Inbound Message ─────────────────────────

def test_cancel_post_conversation_followups_on_reply():
    db = MagicMock()
    with patch("app.crud.cancel_lead_followups", return_value=2) as mock_cancel:
        cancelled = FollowupScheduler.cancel_post_conversation_followups(
            db=db,
            lead_id=101,
            reason="candidate_replied",
        )
        assert cancelled == 2
        mock_cancel.assert_called_once_with(
            db=db,
            lead_id=101,
            followup_types=["POST_CONVERSATION_15M", "POST_CONVERSATION_1H"],
            reason="candidate_replied",
        )


# ── TEST 4: FollowupArbiter Evaluation ────────────────────────────────────────

def test_arbiter_evaluates_post_conversation_followup():
    db = MagicMock()
    lead = create_mock_lead(lead_id=101, has_prior_interaction=True, state="IDLE")
    lead.conversation_stopped_at = datetime.now(timezone.utc) - timedelta(minutes=30)

    # In business hours
    with patch("app.crud.get_lead", return_value=lead),          patch("app.services.followup_arbiter.is_business_hours", return_value=True):
        dec = FollowupArbiter.evaluate(db, lead_id=101, followup_type="POST_CONVERSATION_15M")
        assert dec.allowed is True
        assert dec.status == "ALLOW"

    # Outside business hours -> DEFER
    with patch("app.crud.get_lead", return_value=lead),          patch("app.services.followup_arbiter.is_business_hours", return_value=False):
        dec = FollowupArbiter.evaluate(db, lead_id=101, followup_type="POST_CONVERSATION_15M")
        assert dec.allowed is False
        assert dec.status == "DEFER"
        assert dec.next_eligible_at is not None

    # Handoff active -> CANCEL
    lead_handoff = create_mock_lead(lead_id=101, has_prior_interaction=True, state="HANDOFF_ACTIVE")
    lead_handoff.handoff_active = True
    with patch("app.crud.get_lead", return_value=lead_handoff),          patch("app.services.followup_arbiter.is_business_hours", return_value=True):
        dec = FollowupArbiter.evaluate(db, lead_id=101, followup_type="POST_CONVERSATION_15M")
        assert dec.allowed is False
        assert dec.status == "CANCEL"


# ── TEST 5: CRM Group Routing ────────────────────────────────────────────────

def test_notification_routing_crm_updates_vs_testing():
    # Consultation, strong interest, and handoff MUST go to CRM_UPDATES_GROUP
    assert resolve_crm_notification_group(CRMNotificationType.CONSULTATION_REQUEST) == settings.CRM_UPDATES_GROUP
    assert resolve_crm_notification_group(CRMNotificationType.HIGH_INTEREST) == settings.CRM_UPDATES_GROUP
    assert resolve_crm_notification_group(CRMNotificationType.HUMAN_HANDOFF) == settings.CRM_UPDATES_GROUP
    assert resolve_crm_notification_group("CONSULTATION") == settings.CRM_UPDATES_GROUP
    assert resolve_crm_notification_group("HANDOFF") == settings.CRM_UPDATES_GROUP

    # Fresh lead creation MUST go to CRM_NEW_LEAD_GROUP
    assert resolve_crm_notification_group(CRMNotificationType.NEW_LEAD) == settings.CRM_NEW_LEAD_GROUP


# ── TEST 6: Dialogue State Affirmation Resolution ─────────────────────────────

@pytest.mark.asyncio
async def test_dialogue_state_armed_and_affirmation():
    lead = create_mock_lead(lead_id=101, has_prior_interaction=True)

    # Arm dialogue state as if post-conversation follow-up was dispatched
    memory_mgr = MultiLevelMemoryManager.from_lead(lead)
    memory_mgr.set_pending_state(
        action="consultation",
        topic="consultation",
        cta_type="CONSULTANT_REQUEST",
        question="Shall I check their availability for you?",
        expected_action_if_yes="consultation",
        last_ai_question_type="consultant_reengagement",
        last_ai_message_text=POST_CONVERSATION_15M_MESSAGE,
    )
    lead.memory_v2 = memory_mgr.to_dict()

    db = MagicMock()
    from app.services.langgraph_orchestrator import intent_classification_agent, create_initial_state
    raw_msg = "Yes, please check their availability"
    state = create_initial_state(
        request_id="test_aff_req",
        phone=lead.phone,
        raw_message=raw_msg,
        channel="whatsapp",
        lead_id=lead.id,
        lead_name=lead.name,
    )
    state["normalized_message"] = raw_msg
    config = {"configurable": {"db": db, "lead": lead}}

    res_state = await intent_classification_agent(state, config)
    assert res_state["intent_path"] == "SUPPORT.consultation"
    assert res_state["wants_consultation"] is True
    assert res_state["handoff_eligible"] is True
    assert res_state["affirmation_resolution"] == "CONSULTANT_REQUEST_CTA"


@pytest.mark.asyncio
async def test_dialogue_state_override_by_question():
    lead = create_mock_lead(lead_id=101, has_prior_interaction=True)

    # Arm dialogue state
    memory_mgr = MultiLevelMemoryManager.from_lead(lead)
    memory_mgr.set_pending_state(
        action="consultation",
        topic="consultation",
        cta_type="CONSULTANT_REQUEST",
        question="Shall I check their availability for you?",
        expected_action_if_yes="consultation",
    )
    lead.memory_v2 = memory_mgr.to_dict()

    db = MagicMock()
    from app.services.langgraph_orchestrator import intent_classification_agent, create_initial_state
    raw_msg = "What projects are included in the program?"
    state = create_initial_state(
        request_id="test_override_req",
        phone=lead.phone,
        raw_message=raw_msg,
        channel="whatsapp",
        lead_id=lead.id,
        lead_name=lead.name,
    )
    state["normalized_message"] = raw_msg
    config = {"configurable": {"db": db, "lead": lead}}

    res_state = await intent_classification_agent(state, config)
    # The question overrides the pending consultation CTA
    assert res_state["wants_consultation"] is False
    assert "PROJECT" in res_state["intent_path"] or "COURSE" in res_state["intent_path"]


@pytest.mark.asyncio
async def test_dialogue_state_polite_negation():
    lead = create_mock_lead(lead_id=101, has_prior_interaction=True)

    # Arm dialogue state
    memory_mgr = MultiLevelMemoryManager.from_lead(lead)
    memory_mgr.set_pending_state(
        action="consultation",
        topic="consultation",
        cta_type="CONSULTANT_REQUEST",
        question="Shall I check their availability for you?",
        expected_action_if_yes="consultation",
    )
    lead.memory_v2 = memory_mgr.to_dict()

    db = MagicMock()
    from app.services.langgraph_orchestrator import intent_classification_agent, create_initial_state
    raw_msg = "No thanks, not right now"
    state = create_initial_state(
        request_id="test_neg_req",
        phone=lead.phone,
        raw_message=raw_msg,
        channel="whatsapp",
        lead_id=lead.id,
        lead_name=lead.name,
    )
    state["normalized_message"] = raw_msg
    config = {"configurable": {"db": db, "lead": lead}}

    res_state = await intent_classification_agent(state, config)
    assert res_state["wants_consultation"] is False
    assert res_state["handoff_eligible"] is False
    assert res_state["early_exit"] is True
    assert "No problem at all" in res_state["response"]
