# -*- coding: utf-8 -*-
"""
test_multi_turn_regression.py - Suite 4: 3-Phase Interactive Curriculum Disclosure Flow
"""

import pytest
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier, is_affirmation
from app.services.state_machine import ConversationState, can_transition
from app.services.memory_manager import DialogueState


class TestMultiTurnCurriculumFlow:
    """Suite 4: End-to-end multi-turn regression simulating Phase 1 -> Phase 2 -> Phase 3 -> Synthesis -> Consultation."""

    def test_complete_4_step_curriculum_conversation_progression(self):
        dialogue = DialogueState()
        current_state = ConversationState.PROGRAM_DISCOVERY

        # Step 1: Candidate asks "What courses do you offer?"
        intent1 = HierarchicalIntentClassifier.classify("What courses do you offer?")
        assert intent1.legacy_intent == "Courses"
        
        # System delivers Phase 1 and arms Phase 2 bridge
        current_state = ConversationState.CURRICULUM_PHASE_1
        dialogue.set_pending_state(
            action="phase_2_ml",
            topic="curriculum_phase_2",
            cta_type="PHASE_PROGRESSION",
            question="Would you like me to walk you through Phase 2 - Machine Learning?",
            expected_action_if_yes="phase_2_ml",
            current_curriculum_phase=1,
            last_ai_question_type="phase_2_bridge"
        )
        assert dialogue.awaiting_confirmation is True

        # Step 2: Candidate replies "Yes, please tell me"
        msg2 = "Yes, please tell me"
        assert is_affirmation(msg2) is True
        assert dialogue.expected_action_if_yes == "phase_2_ml"

        # System transitions to Phase 2 and arms Phase 3 bridge
        assert can_transition(current_state, ConversationState.CURRICULUM_PHASE_2)
        current_state = ConversationState.CURRICULUM_PHASE_2
        dialogue.set_pending_state(
            action="phase_3_genai",
            topic="curriculum_phase_3",
            cta_type="PHASE_PROGRESSION",
            question="Would you like me to take you through Phase 3 - Generative AI?",
            expected_action_if_yes="phase_3_genai",
            current_curriculum_phase=2,
            last_ai_question_type="phase_3_bridge"
        )

        # Step 3: Candidate replies "Sure, go ahead"
        msg3 = "Sure, go ahead"
        assert is_affirmation(msg3) is True
        assert dialogue.expected_action_if_yes == "phase_3_genai"

        # System transitions to Phase 3 and arms Synthesis bridge
        assert can_transition(current_state, ConversationState.CURRICULUM_PHASE_3)
        current_state = ConversationState.CURRICULUM_PHASE_3
        dialogue.set_pending_state(
            action="program_synthesis",
            topic="program_synthesis",
            cta_type="PHASE_PROGRESSION",
            question="Would you like me to explain how the 90-day program brings these phases together through projects?",
            expected_action_if_yes="program_synthesis",
            current_curriculum_phase=3,
            last_ai_question_type="synthesis_bridge"
        )

        # Step 4: Candidate replies "Yes"
        msg4 = "Yes"
        assert is_affirmation(msg4) is True
        assert dialogue.expected_action_if_yes == "program_synthesis"

        # System transitions to Program Synthesis and arms Consultation CTA
        assert can_transition(current_state, ConversationState.PROGRAM_SYNTHESIS)
        current_state = ConversationState.PROGRAM_SYNTHESIS
        dialogue.set_pending_state(
            action="consultation",
            topic="consultation",
            cta_type="CONSULTANT_REQUEST",
            question="Would you like to schedule a 1:1 consultation with our senior data scientists to evaluate your profile?",
            expected_action_if_yes="consultation",
            current_curriculum_phase=4,
            last_ai_question_type="consultation_bridge"
        )

        # Step 5: Candidate confirms consultation "I would like that, yes"
        msg5 = "I would like that, yes"
        assert is_affirmation(msg5) is True
        assert dialogue.pending_cta_type == "CONSULTANT_REQUEST"
        assert can_transition(current_state, ConversationState.HIGH_PURCHASE_INTENT)
