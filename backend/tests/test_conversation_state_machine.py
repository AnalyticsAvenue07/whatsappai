"""
test_conversation_state_machine.py — Comprehensive Test Suite for Formal 19-State FSM
"""

import pytest
from app.services.state_machine import (
    ConversationState,
    ConversationStateMachine,
    can_transition,
    validate_transition,
    get_valid_next_states,
    InvalidStateTransitionError,
    LEGAL_TRANSITIONS,
)


class TestConversationStateMachine:
    """Suite 1: Formal 19-State Machine and Legal Transitions."""

    def test_all_19_states_present(self):
        expected_states = [
            "NEW_LEAD",
            "GREETING_SENT",
            "WAITING_FOR_PROFILE",
            "PROFILE_IDENTIFIED",
            "PROGRAM_DISCOVERY",
            "CURRICULUM_PHASE_1",
            "WAITING_FOR_PHASE_2_CONFIRMATION",
            "CURRICULUM_PHASE_2",
            "WAITING_FOR_PHASE_3_CONFIRMATION",
            "CURRICULUM_PHASE_3",
            "WAITING_FOR_SYNTHESIS_CONFIRMATION",
            "PROGRAM_SYNTHESIS",
            "MENTOR_DISCUSSION",
            "PROJECT_DISCUSSION",
            "OBJECTION_HANDLING",
            "HIGH_PURCHASE_INTENT",
            "ENROLLMENT",
            "HUMAN_HANDOFF",
            "COMPLETED",
        ]
        actual_states = [s.name for s in ConversationState]
        for s in expected_states:
            assert s in actual_states, f"State {s} missing from ConversationState"
        assert len(ConversationState) >= 19

    def test_curriculum_phase_linear_transitions(self):
        assert can_transition(ConversationState.NEW_LEAD, ConversationState.GREETING_SENT)
        assert can_transition(ConversationState.GREETING_SENT, ConversationState.PROGRAM_DISCOVERY)
        assert can_transition(ConversationState.PROGRAM_DISCOVERY, ConversationState.CURRICULUM_PHASE_1)
        assert can_transition(ConversationState.CURRICULUM_PHASE_1, ConversationState.WAITING_FOR_PHASE_2_CONFIRMATION)
        assert can_transition(ConversationState.WAITING_FOR_PHASE_2_CONFIRMATION, ConversationState.CURRICULUM_PHASE_2)
        assert can_transition(ConversationState.CURRICULUM_PHASE_2, ConversationState.WAITING_FOR_PHASE_3_CONFIRMATION)
        assert can_transition(ConversationState.WAITING_FOR_PHASE_3_CONFIRMATION, ConversationState.CURRICULUM_PHASE_3)
        assert can_transition(ConversationState.CURRICULUM_PHASE_3, ConversationState.WAITING_FOR_SYNTHESIS_CONFIRMATION)
        assert can_transition(ConversationState.WAITING_FOR_SYNTHESIS_CONFIRMATION, ConversationState.PROGRAM_SYNTHESIS)

    def test_direct_phase_requests_permitted(self):
        assert can_transition(ConversationState.PROGRAM_DISCOVERY, ConversationState.CURRICULUM_PHASE_2)
        assert can_transition(ConversationState.PROGRAM_DISCOVERY, ConversationState.CURRICULUM_PHASE_3)
        assert can_transition(ConversationState.PROGRAM_DISCOVERY, ConversationState.PROGRAM_SYNTHESIS)

    def test_illegal_transitions_blocked(self):
        assert not can_transition(ConversationState.COMPLETED, ConversationState.NEW_LEAD)
        with pytest.raises(InvalidStateTransitionError):
            validate_transition(ConversationState.COMPLETED, ConversationState.NEW_LEAD)
        assert not can_transition(ConversationState.WAITING_FOR_PROFILE, ConversationState.COMPLETED)

    def test_human_handoff_accessible_from_active_states(self):
        active_states = [
            ConversationState.PROGRAM_DISCOVERY,
            ConversationState.CURRICULUM_PHASE_1,
            ConversationState.CURRICULUM_PHASE_2,
            ConversationState.CURRICULUM_PHASE_3,
            ConversationState.PROGRAM_SYNTHESIS,
            ConversationState.MENTOR_DISCUSSION,
            ConversationState.PROJECT_DISCUSSION,
            ConversationState.OBJECTION_HANDLING,
            ConversationState.HIGH_PURCHASE_INTENT,
            ConversationState.ENROLLMENT,
        ]
        for st in active_states:
            assert can_transition(st, ConversationState.HUMAN_HANDOFF), f"State {st} must be able to transition to HUMAN_HANDOFF"

    def test_fsm_class_transition_execution(self):
        fsm = ConversationStateMachine(initial_state=ConversationState.NEW_LEAD)
        assert fsm.current_state == ConversationState.NEW_LEAD
        fsm.transition_to(ConversationState.GREETING_SENT)
        assert fsm.current_state == ConversationState.GREETING_SENT
        fsm.transition_to(ConversationState.PROGRAM_DISCOVERY)
        assert fsm.current_state == ConversationState.PROGRAM_DISCOVERY
        fsm.transition_to(ConversationState.CURRICULUM_PHASE_1)
        assert fsm.current_state == ConversationState.CURRICULUM_PHASE_1
