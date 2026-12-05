import pytest
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier, is_affirmation, is_negation
from app.services.memory_manager import DialogueState


def test_affirmation_resolution_for_phase2():
    dialogue_state = DialogueState(
        awaiting_confirmation=True,
        pending_action="phase_2_ml",
        expected_action_if_yes="phase_2_ml"
    )

    for affirmative_text in ["Yes", "yes please", "sure", "ok", "continue", "yep", "tell me"]:
        intent = HierarchicalIntentClassifier.classify(affirmative_text, dialogue_state=dialogue_state)
        assert intent.full_path == "COURSE.curriculum_phase2", f"Failed on '{affirmative_text}'"


def test_affirmation_resolution_for_phase3():
    dialogue_state = DialogueState(
        awaiting_confirmation=True,
        pending_action="phase_3_genai",
        expected_action_if_yes="phase_3_genai"
    )

    for affirmative_text in ["Yes", "Sure go ahead", "yes please", "ok"]:
        intent = HierarchicalIntentClassifier.classify(affirmative_text, dialogue_state=dialogue_state)
        assert intent.full_path == "COURSE.curriculum_phase3", f"Failed on '{affirmative_text}'"


def test_affirmation_resolution_for_program_synthesis():
    dialogue_state = DialogueState(
        awaiting_confirmation=True,
        pending_action="program_synthesis",
        expected_action_if_yes="program_synthesis"
    )

    intent = HierarchicalIntentClassifier.classify("Yes, explain", dialogue_state=dialogue_state)
    assert intent.full_path == "COURSE.curriculum_synthesis"


def test_affirmation_resolution_for_mentors():
    dialogue_state = DialogueState(
        awaiting_confirmation=True,
        pending_action="mentors",
        expected_action_if_yes="mentors"
    )

    intent = HierarchicalIntentClassifier.classify("Yes", dialogue_state=dialogue_state)
    assert intent.full_path == "SUPPORT.mentors"


def test_negation_resolution_graceful():
    dialogue_state = DialogueState(
        awaiting_confirmation=True,
        pending_action="phase_2_ml",
        expected_action_if_yes="phase_2_ml"
    )

    for negation_text in ["No", "not now", "no thanks", "nope"]:
        intent = HierarchicalIntentClassifier.classify(negation_text, dialogue_state=dialogue_state)
        assert intent.full_path == "SUPPORT.acknowledgement", f"Failed on '{negation_text}'"
