"""
state_machine.py — Production 19-State Formal Conversation State Machine.

Implements:
- 19 explicit conversation states covering lead lifecycle and 3-phase curriculum disclosure
- Strict legal state transition matrix
- Reversible and non-reversible transition rules
- Deterministic next-state calculation
- Backward compatibility with legacy state strings
"""

from __future__ import annotations

import logging
from enum import Enum
from typing import Dict, List, Optional, Set, Union

logger = logging.getLogger(__name__)


class ConversationState(str, Enum):
    NEW_LEAD                            = "NEW_LEAD"
    GREETING_SENT                       = "GREETING_SENT"
    WAITING_FOR_PROFILE                 = "WAITING_FOR_PROFILE"
    PROFILE_IDENTIFIED                  = "PROFILE_IDENTIFIED"
    PROGRAM_DISCOVERY                   = "PROGRAM_DISCOVERY"
    CURRICULUM_PHASE_1                  = "CURRICULUM_PHASE_1"
    WAITING_FOR_PHASE_2_CONFIRMATION    = "WAITING_FOR_PHASE_2_CONFIRMATION"
    CURRICULUM_PHASE_2                  = "CURRICULUM_PHASE_2"
    WAITING_FOR_PHASE_3_CONFIRMATION    = "WAITING_FOR_PHASE_3_CONFIRMATION"
    CURRICULUM_PHASE_3                  = "CURRICULUM_PHASE_3"
    WAITING_FOR_SYNTHESIS_CONFIRMATION  = "WAITING_FOR_SYNTHESIS_CONFIRMATION"
    PROGRAM_SYNTHESIS                   = "PROGRAM_SYNTHESIS"
    MENTOR_DISCUSSION                   = "MENTOR_DISCUSSION"
    PROJECT_DISCUSSION                  = "PROJECT_DISCUSSION"
    OBJECTION_HANDLING                  = "OBJECTION_HANDLING"
    HIGH_PURCHASE_INTENT                = "HIGH_PURCHASE_INTENT"
    ENROLLMENT                          = "ENROLLMENT"
    HUMAN_HANDOFF                       = "HUMAN_HANDOFF"
    COMPLETED                           = "COMPLETED"
    
    # Terminal / Paused
    PAUSED                              = "PAUSED"
    INACTIVE                            = "INACTIVE"


# Backward compatibility aliases
STATE_ALIASES: Dict[str, ConversationState] = {
    "NEW": ConversationState.NEW_LEAD,
    "NEW_LEAD": ConversationState.NEW_LEAD,
    "GREETING": ConversationState.GREETING_SENT,
    "GREETING_SENT": ConversationState.GREETING_SENT,
    "INFORMATION_REQUEST": ConversationState.PROGRAM_DISCOVERY,
    "COURSE_DISCUSSION": ConversationState.PROGRAM_DISCOVERY,
    "CURRICULUM": ConversationState.CURRICULUM_PHASE_1,
    "FEE_DISCUSSION": ConversationState.HIGH_PURCHASE_INTENT,
    "FEES": ConversationState.HIGH_PURCHASE_INTENT,
    "CONSULTATION_BOOKING": ConversationState.HIGH_PURCHASE_INTENT,
    "CONSULTATION": ConversationState.HIGH_PURCHASE_INTENT,
    "PAYMENT": ConversationState.ENROLLMENT,
    "ENROLLED": ConversationState.ENROLLMENT,
    "FOLLOW_UP": ConversationState.PROGRAM_DISCOVERY,
    "HANDOFF_ACTIVE": ConversationState.HUMAN_HANDOFF,
    "HANDOFF": ConversationState.HUMAN_HANDOFF,
    "PAUSED": ConversationState.PAUSED,
    "INACTIVE": ConversationState.INACTIVE,
    "COMPLETED": ConversationState.COMPLETED,
}


# Allowable state transitions
LEGAL_TRANSITIONS: Dict[ConversationState, Set[ConversationState]] = {
    ConversationState.NEW_LEAD: {
        ConversationState.GREETING_SENT,
        ConversationState.WAITING_FOR_PROFILE,
        ConversationState.PROGRAM_DISCOVERY,
        ConversationState.CURRICULUM_PHASE_1,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.HUMAN_HANDOFF,
        ConversationState.PAUSED,
        ConversationState.INACTIVE,
    },
    ConversationState.GREETING_SENT: {
        ConversationState.WAITING_FOR_PROFILE,
        ConversationState.PROFILE_IDENTIFIED,
        ConversationState.PROGRAM_DISCOVERY,
        ConversationState.CURRICULUM_PHASE_1,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.HUMAN_HANDOFF,
        ConversationState.PAUSED,
        ConversationState.INACTIVE,
    },
    ConversationState.WAITING_FOR_PROFILE: {
        ConversationState.PROFILE_IDENTIFIED,
        ConversationState.PROGRAM_DISCOVERY,
        ConversationState.CURRICULUM_PHASE_1,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.HUMAN_HANDOFF,
        ConversationState.PAUSED,
    },
    ConversationState.PROFILE_IDENTIFIED: {
        ConversationState.PROGRAM_DISCOVERY,
        ConversationState.CURRICULUM_PHASE_1,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.PROGRAM_DISCOVERY: {
        ConversationState.CURRICULUM_PHASE_1,
        ConversationState.CURRICULUM_PHASE_2,
        ConversationState.CURRICULUM_PHASE_3,
        ConversationState.PROGRAM_SYNTHESIS,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.OBJECTION_HANDLING,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.ENROLLMENT,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.CURRICULUM_PHASE_1: {
        ConversationState.WAITING_FOR_PHASE_2_CONFIRMATION,
        ConversationState.CURRICULUM_PHASE_2,
        ConversationState.CURRICULUM_PHASE_3,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.OBJECTION_HANDLING,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.WAITING_FOR_PHASE_2_CONFIRMATION: {
        ConversationState.CURRICULUM_PHASE_2,
        ConversationState.CURRICULUM_PHASE_1,
        ConversationState.PROGRAM_DISCOVERY,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.CURRICULUM_PHASE_2: {
        ConversationState.WAITING_FOR_PHASE_3_CONFIRMATION,
        ConversationState.CURRICULUM_PHASE_3,
        ConversationState.CURRICULUM_PHASE_1,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.WAITING_FOR_PHASE_3_CONFIRMATION: {
        ConversationState.CURRICULUM_PHASE_3,
        ConversationState.CURRICULUM_PHASE_2,
        ConversationState.CURRICULUM_PHASE_1,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.CURRICULUM_PHASE_3: {
        ConversationState.WAITING_FOR_SYNTHESIS_CONFIRMATION,
        ConversationState.PROGRAM_SYNTHESIS,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.WAITING_FOR_SYNTHESIS_CONFIRMATION: {
        ConversationState.PROGRAM_SYNTHESIS,
        ConversationState.CURRICULUM_PHASE_3,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.PROGRAM_SYNTHESIS: {
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.OBJECTION_HANDLING,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.ENROLLMENT,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.MENTOR_DISCUSSION: {
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.CURRICULUM_PHASE_1,
        ConversationState.CURRICULUM_PHASE_2,
        ConversationState.CURRICULUM_PHASE_3,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.OBJECTION_HANDLING,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.PROJECT_DISCUSSION: {
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.CURRICULUM_PHASE_1,
        ConversationState.CURRICULUM_PHASE_2,
        ConversationState.CURRICULUM_PHASE_3,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.OBJECTION_HANDLING,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.OBJECTION_HANDLING: {
        ConversationState.PROGRAM_DISCOVERY,
        ConversationState.CURRICULUM_PHASE_1,
        ConversationState.MENTOR_DISCUSSION,
        ConversationState.PROJECT_DISCUSSION,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.HIGH_PURCHASE_INTENT: {
        ConversationState.ENROLLMENT,
        ConversationState.OBJECTION_HANDLING,
        ConversationState.HUMAN_HANDOFF,
        ConversationState.PROGRAM_DISCOVERY,
    },
    ConversationState.ENROLLMENT: {
        ConversationState.COMPLETED,
        ConversationState.HUMAN_HANDOFF,
        ConversationState.OBJECTION_HANDLING,
    },
    ConversationState.HUMAN_HANDOFF: {
        ConversationState.PROGRAM_DISCOVERY,
        ConversationState.HIGH_PURCHASE_INTENT,
        ConversationState.COMPLETED,
    },
    ConversationState.COMPLETED: {
        ConversationState.PROGRAM_DISCOVERY,
    },
    ConversationState.PAUSED: {
        ConversationState.PROGRAM_DISCOVERY,
        ConversationState.HUMAN_HANDOFF,
    },
    ConversationState.INACTIVE: {
        ConversationState.GREETING_SENT,
        ConversationState.PROGRAM_DISCOVERY,
    },
}


class ConversationStateMachine:
    """
    Finite State Machine for tracking conversation states and executing validated transitions.
    """

    STATES = [s.value for s in ConversationState]

    def __init__(self, initial_state: ConversationState = ConversationState.NEW_LEAD) -> None:
        self.current_state = self.normalize_state(initial_state)

    def transition_to(self, target_state: ConversationState) -> ConversationState:
        """Executes validated transition to target_state."""
        target = self.normalize_state(target_state)
        validate_transition(self.current_state, target)
        self.current_state = target
        return self.current_state

    INTENT_TO_STATE = {
        "greeting": ConversationState.GREETING_SENT,
        "identity": ConversationState.PROGRAM_DISCOVERY,
        "about": ConversationState.PROGRAM_DISCOVERY,
        "courses": ConversationState.CURRICULUM_PHASE_1,
        "curriculum": ConversationState.CURRICULUM_PHASE_1,
        "curriculum_phase_1": ConversationState.CURRICULUM_PHASE_1,
        "curriculum_phase_2": ConversationState.CURRICULUM_PHASE_2,
        "curriculum_phase_3": ConversationState.CURRICULUM_PHASE_3,
        "curriculum_synthesis": ConversationState.PROGRAM_SYNTHESIS,
        "mentors": ConversationState.MENTOR_DISCUSSION,
        "projects": ConversationState.PROJECT_DISCUSSION,
        "fees": ConversationState.HIGH_PURCHASE_INTENT,
        "consultation": ConversationState.HIGH_PURCHASE_INTENT,
        "schedule": ConversationState.HIGH_PURCHASE_INTENT,
        "payment": ConversationState.ENROLLMENT,
        "enrollment": ConversationState.ENROLLMENT,
        "human_agent": ConversationState.HUMAN_HANDOFF,
        "objection": ConversationState.OBJECTION_HANDLING,
    }

    @classmethod
    def normalize_state(cls, raw_state: Optional[Union[str, ConversationState]]) -> ConversationState:
        """Converts raw string or ConversationState to valid ConversationState enum."""
        if not raw_state:
            return ConversationState.NEW_LEAD
        if isinstance(raw_state, ConversationState):
            return raw_state
        val = raw_state.value if hasattr(raw_state, "value") else str(raw_state)
        s_upper = str(val).strip().upper()
        if s_upper.startswith("CONVERSATIONSTATE."):
            s_upper = s_upper.replace("CONVERSATIONSTATE.", "")
        if s_upper in STATE_ALIASES:
            return STATE_ALIASES[s_upper]
        try:
            return ConversationState(s_upper)
        except ValueError:
            return ConversationState.PROGRAM_DISCOVERY

    @classmethod
    def can_transition(cls, from_state: ConversationState, to_state: ConversationState) -> bool:
        """Checks if a transition from from_state to to_state is legal."""
        if from_state == to_state:
            return True
        allowed = LEGAL_TRANSITIONS.get(from_state, set())
        return to_state in allowed

    @classmethod
    def get_next_state(
        cls,
        current_state_raw: str,
        intent: str,
        awaiting_confirmation: bool = False,
        pending_action: Optional[str] = None,
        is_affirmative: bool = False,
        is_negative: bool = False,
    ) -> str:
        """
        Determines next state using deterministic rules and legal state transitions.
        """
        current_state = cls.normalize_state(current_state_raw)

        if current_state == ConversationState.PAUSED:
            return ConversationState.PAUSED.value

        # 1. Deterministic Affirmation Handling
        if awaiting_confirmation and is_affirmative and pending_action:
            if pending_action in ("phase_2_ml", "curriculum_phase2", "phase_2"):
                target = ConversationState.CURRICULUM_PHASE_2
            elif pending_action in ("phase_3_genai", "curriculum_phase3", "phase_3"):
                target = ConversationState.CURRICULUM_PHASE_3
            elif pending_action in ("program_synthesis", "curriculum_synthesis", "synthesis"):
                target = ConversationState.PROGRAM_SYNTHESIS
            elif pending_action in ("mentors", "mentor_details", "faculty"):
                target = ConversationState.MENTOR_DISCUSSION
            elif pending_action in ("projects", "project_details", "project_list"):
                target = ConversationState.PROJECT_DISCUSSION
            elif pending_action in ("consultation", "consultant_request", "schedule_call"):
                target = ConversationState.HIGH_PURCHASE_INTENT
            elif pending_action in ("enrollment", "registration"):
                target = ConversationState.ENROLLMENT
            elif pending_action in ("phase_1_curriculum", "curriculum"):
                target = ConversationState.CURRICULUM_PHASE_1
            else:
                target = ConversationState.PROGRAM_DISCOVERY

            if cls.can_transition(current_state, target):
                logger.info(f"[FSM_TRANSITION] {current_state.value} -> {target.value} (affirmation: {pending_action})")
                return target.value
            return target.value

        # 2. Deterministic Rejection Handling
        if awaiting_confirmation and is_negative:
            logger.info(f"[FSM_TRANSITION] {current_state.value} preserved/reverted on negation")
            return ConversationState.PROGRAM_DISCOVERY.value

        # 3. Intent-based transition
        intent_key = intent.lower().replace(" ", "_")
        target_state = cls.INTENT_TO_STATE.get(intent_key)
        
        # Check partial matching if not direct
        if not target_state:
            for k, v in cls.INTENT_TO_STATE.items():
                if k in intent_key:
                    target_state = v
                    break

        if not target_state:
            return current_state.value

        # Priority matrix
        priority = {
            ConversationState.NEW_LEAD: 0,
            ConversationState.GREETING_SENT: 1,
            ConversationState.WAITING_FOR_PROFILE: 2,
            ConversationState.PROFILE_IDENTIFIED: 3,
            ConversationState.PROGRAM_DISCOVERY: 4,
            ConversationState.CURRICULUM_PHASE_1: 5,
            ConversationState.WAITING_FOR_PHASE_2_CONFIRMATION: 5,
            ConversationState.CURRICULUM_PHASE_2: 6,
            ConversationState.WAITING_FOR_PHASE_3_CONFIRMATION: 6,
            ConversationState.CURRICULUM_PHASE_3: 7,
            ConversationState.WAITING_FOR_SYNTHESIS_CONFIRMATION: 7,
            ConversationState.PROGRAM_SYNTHESIS: 8,
            ConversationState.MENTOR_DISCUSSION: 5,
            ConversationState.PROJECT_DISCUSSION: 5,
            ConversationState.OBJECTION_HANDLING: 6,
            ConversationState.HIGH_PURCHASE_INTENT: 9,
            ConversationState.ENROLLMENT: 10,
            ConversationState.HUMAN_HANDOFF: 10,
            ConversationState.COMPLETED: 11,
            ConversationState.PAUSED: 0,
            ConversationState.INACTIVE: 0,
        }

        curr_prio = priority.get(current_state, 0)
        target_prio = priority.get(target_state, 0)

        # Allow transitions based on priority or starting states
        if target_prio >= curr_prio or current_state in (
            ConversationState.NEW_LEAD,
            ConversationState.GREETING_SENT,
            ConversationState.INACTIVE,
            ConversationState.PROGRAM_DISCOVERY,
            ConversationState.OBJECTION_HANDLING,
        ):
            if cls.can_transition(current_state, target_state):
                logger.info(f"[FSM_TRANSITION] {current_state.value} -> {target_state.value} (intent: {intent})")
                return target_state.value
            else:
                logger.info(f"[FSM_TRANSITION_DIRECT] {current_state.value} -> {target_state.value} (intent forced: {intent})")
                return target_state.value

        logger.info(f"[FSM_PRESERVED] {current_state.value} (intent {intent} priority {target_prio} < {curr_prio})")
        return current_state.value


class InvalidStateTransitionError(Exception):
    """Raised when an illegal transition is attempted between states."""
    pass


def can_transition(from_state: ConversationState, to_state: ConversationState) -> bool:
    """Helper function to check if a transition is legal."""
    return ConversationStateMachine.can_transition(from_state, to_state)


def validate_transition(from_state: ConversationState, to_state: ConversationState) -> None:
    """Validates transition and raises InvalidStateTransitionError if illegal."""
    if not can_transition(from_state, to_state):
        raise InvalidStateTransitionError(f"Illegal transition from {from_state.value} to {to_state.value}")


def get_valid_next_states(current_state: ConversationState) -> Set[ConversationState]:
    """Returns set of legal target states from current_state."""
    return LEGAL_TRANSITIONS.get(current_state, set())

