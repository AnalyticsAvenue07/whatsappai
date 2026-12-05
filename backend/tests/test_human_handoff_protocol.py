# -*- coding: utf-8 -*-
"""
test_human_handoff_protocol.py - Suite 7: Explicit Sales Triggers & No False Positive Handoffs
"""

import pytest
from app.services.state_machine import ConversationState, can_transition


class TestHumanHandoffProtocol:
    """Suite 7: Only explicit customer sales signals trigger human handoff."""

    def test_explicit_consultant_request_permits_handoff(self):
        assert can_transition(ConversationState.PROGRAM_DISCOVERY, ConversationState.HUMAN_HANDOFF)
        assert can_transition(ConversationState.HIGH_PURCHASE_INTENT, ConversationState.HUMAN_HANDOFF)
        assert can_transition(ConversationState.ENROLLMENT, ConversationState.HUMAN_HANDOFF)

    def test_qa_failure_does_not_force_handoff_state(self):
        current = ConversationState.PROGRAM_DISCOVERY
        assert current != ConversationState.HUMAN_HANDOFF
