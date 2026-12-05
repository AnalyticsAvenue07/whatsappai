"""
Unit tests for FollowupArbiter eligibility rules.
Tests all 9 decision gates.
"""

import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

from app.services.followup_arbiter import FollowupArbiter, ArbiterDecision
from app import models


def test_arbiter_lead_not_found():
    db = MagicMock()
    with patch("app.crud.get_lead", return_value=None):
        decision = FollowupArbiter.evaluate(db, lead_id=999, followup_type="INITIAL_30M")
        assert decision.allowed is False
        assert decision.status == "SUPPRESS"
        assert decision.reason == "lead_not_found"


def test_arbiter_opted_out():
    db = MagicMock()
    lead = models.Lead(id=1, phone="919876543210", marketing_opted_out=True)
    with patch("app.crud.get_lead", return_value=lead):
        decision = FollowupArbiter.evaluate(db, lead_id=1, followup_type="INITIAL_30M")
        assert decision.allowed is False
        assert decision.status == "CANCEL"
        assert decision.reason == "candidate_opted_out"


def test_arbiter_closed_status():
    db = MagicMock()
    lead = models.Lead(id=1, phone="919876543210", status="Enrolled")
    with patch("app.crud.get_lead", return_value=lead):
        decision = FollowupArbiter.evaluate(db, lead_id=1, followup_type="INITIAL_30M")
        assert decision.allowed is False
        assert decision.status == "CANCEL"
        assert "lead_status_closed" in decision.reason


def test_arbiter_handoff_active():
    db = MagicMock()
    lead = models.Lead(id=1, phone="919876543210", handoff_active=True, conversation_state="HANDOFF_ACTIVE")
    with patch("app.crud.get_lead", return_value=lead):
        decision = FollowupArbiter.evaluate(db, lead_id=1, followup_type="INITIAL_30M")
        assert decision.allowed is False
        assert decision.status == "CANCEL"
        assert decision.reason == "human_handoff_active"


def test_arbiter_welcome_greeting_not_sent():
    db = MagicMock()
    lead = models.Lead(
        id=1,
        phone="919876543210",
        conversation_state="WAITING_FOR_REPLY",
        status="Fresh Lead",
        welcome_whatsapp_sent=False,
        greeting_sent_at=None,
    )
    with patch("app.crud.get_lead", return_value=lead):
        decision = FollowupArbiter.evaluate(db, lead_id=1, followup_type="INITIAL_30M")
        assert decision.allowed is False
        assert decision.status == "CANCEL"
        assert decision.reason == "welcome_greeting_not_sent"


def test_arbiter_candidate_already_replied():
    db = MagicMock()
    now = datetime.now(timezone.utc)
    lead = models.Lead(
        id=1,
        phone="919876543210",
        conversation_state="ACTIVE_CONVERSATION",
        welcome_whatsapp_sent=True,
        greeting_sent_at=now - timedelta(hours=2),
        last_customer_message_at=now,
    )
    with patch("app.crud.get_lead", return_value=lead):
        decision = FollowupArbiter.evaluate(db, lead_id=1, followup_type="INITIAL_30M")
        assert decision.allowed is False
        assert decision.status == "CANCEL"
        assert "candidate_already_replied" in decision.reason


def test_arbiter_outside_business_hours():
    db = MagicMock()
    now = datetime.now(timezone.utc)
    lead = models.Lead(
        id=1,
        phone="919876543210",
        conversation_state="WAITING_FOR_REPLY",
        status="Fresh Lead",
        welcome_whatsapp_sent=True,
        greeting_sent_at=now - timedelta(hours=2),
    )
    with patch("app.crud.get_lead", return_value=lead), \
         patch("app.services.followup_arbiter.is_business_hours", return_value=False):
        decision = FollowupArbiter.evaluate(db, lead_id=1, followup_type="INITIAL_30M")
        assert decision.allowed is False
        assert decision.status == "DEFER"
        assert decision.reason == "outside_business_hours"
        assert decision.next_eligible_at is not None


def test_arbiter_proactive_cooldown():
    db = MagicMock()
    now = datetime.now(timezone.utc)
    lead = models.Lead(
        id=1,
        phone="919876543210",
        conversation_state="WAITING_FOR_REPLY",
        status="Fresh Lead",
        welcome_whatsapp_sent=True,
        greeting_sent_at=now - timedelta(hours=2),
        last_proactive_message_at=now - timedelta(minutes=10),  # Sent 10 min ago (< 30 min cooldown)
    )
    with patch("app.crud.get_lead", return_value=lead), \
         patch("app.services.followup_arbiter.is_business_hours", return_value=True):
        decision = FollowupArbiter.evaluate(db, lead_id=1, followup_type="INITIAL_1H", now_dt=now)
        assert decision.allowed is False
        assert decision.status == "DEFER"
        assert "proactive_cooldown_active" in decision.reason


def test_arbiter_all_checks_passed():
    db = MagicMock()
    now = datetime.now(timezone.utc)
    lead = models.Lead(
        id=1,
        phone="919876543210",
        conversation_state="WAITING_FOR_REPLY",
        status="Fresh Lead",
        welcome_whatsapp_sent=True,
        greeting_sent_at=now - timedelta(hours=2),
        last_proactive_message_at=now - timedelta(hours=2),
        last_customer_message_at=now - timedelta(hours=1),
    )
    with patch("app.crud.get_lead", return_value=lead), \
         patch("app.services.followup_arbiter.is_business_hours", return_value=True):
        decision = FollowupArbiter.evaluate(db, lead_id=1, followup_type="INITIAL_30M")
        assert decision.allowed is True
        assert decision.status == "ALLOW"
        assert decision.reason == "all_eligibility_checks_passed"
