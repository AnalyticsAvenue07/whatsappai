import pytest
from app.services.answer_planner import AnswerPlanner
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier
from app.services.memory_manager import DialogueState


def test_broad_curriculum_plans_phase1_first():
    plan = AnswerPlanner.create_plan(
        intent_path="COURSE.curriculum_phase1",
        user_question="Explain the course curriculum",
        retrieved_chunks=[{
            "text": "Phase 1 covers Excel, SQL, Power BI, and Python with 6 real-world business projects."
        }],
        pending_action=""
    )

    assert plan.is_satisfiable is True
    assert "phase_name" in plan.mandatory_slots
    assert "core_modules" in plan.mandatory_slots
    assert plan.suggested_bridge == "Would you like me to walk you through Phase 2 — Machine Learning?"


def test_affirmation_advances_phase1_to_phase2():
    dialogue_state = DialogueState(
        awaiting_confirmation=True,
        pending_action="phase_2_ml",
        expected_action_if_yes="phase_2_ml"
    )

    intent = HierarchicalIntentClassifier.classify("Yes, please tell me", dialogue_state=dialogue_state)
    assert intent.full_path == "COURSE.curriculum_phase2"

    plan = AnswerPlanner.create_plan(
        intent_path=intent.full_path,
        user_question="Yes, please tell me",
        retrieved_chunks=[{
            "text": "Phase 2 covers Supervised Machine Learning, Feature Engineering, Scikit-learn, XGBoost, and 3 business projects."
        }],
        pending_action="phase_2_ml"
    )

    assert plan.is_satisfiable is True
    assert plan.suggested_bridge == "Would you like me to walk you through Phase 3 — Generative AI?"


def test_affirmation_advances_phase2_to_phase3():
    dialogue_state = DialogueState(
        awaiting_confirmation=True,
        pending_action="phase_3_genai",
        expected_action_if_yes="phase_3_genai"
    )

    intent = HierarchicalIntentClassifier.classify("Sure, go ahead", dialogue_state=dialogue_state)
    assert intent.full_path == "COURSE.curriculum_phase3"

    plan = AnswerPlanner.create_plan(
        intent_path=intent.full_path,
        user_question="Sure, go ahead",
        retrieved_chunks=[{
            "text": "Phase 3 covers Transformers, Prompt Engineering, RAG with FAISS/Vector DBs, Agentic AI with LangGraph, and Fine-Tuning with PEFT/LoRA."
        }],
        pending_action="phase_3_genai"
    )

    assert plan.is_satisfiable is True
    assert plan.suggested_bridge == "Would you like me to explain how the 90-day program brings these three phases together through projects?"
