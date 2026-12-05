"""
Test Suite for Response Blueprint Engine & Evidence Selection Guard.
"""

import pytest
from app.services.response_blueprint_engine import ResponseBlueprintEngine


def test_broad_curriculum_blueprint():
    bp = ResponseBlueprintEngine.create_blueprint(
        intent="COURSE.curriculum",
        user_question="Explain me about your curriculum",
        dialogue_state={}
    )
    assert bp.phase_to_show == 1
    assert bp.target_min_words == 60
    assert bp.target_max_words == 90
    assert bp.absolute_max_words == 110
    assert bp.requires_bridge_question is True
    assert bp.next_action == "phase_2_ml"
    assert "phase_2_deep_dive" in bp.forbidden_content_keys
    assert "phase_3_deep_dive" in bp.forbidden_content_keys
    assert bp.sales_objectives is not None


def test_phase_2_curriculum_blueprint():
    bp = ResponseBlueprintEngine.create_blueprint(
        intent="COURSE.curriculum",
        user_question="Yes",
        dialogue_state={"pending_action": "phase_2_ml", "curriculum_phase": 1}
    )
    assert bp.phase_to_show == 2
    assert bp.target_min_words == 60
    assert bp.target_max_words == 90
    assert bp.absolute_max_words == 110
    assert bp.requires_bridge_question is True
    assert bp.next_action == "phase_3_genai"
    assert "phase_1_recap" in bp.forbidden_content_keys


def test_phase_3_curriculum_blueprint():
    bp = ResponseBlueprintEngine.create_blueprint(
        intent="COURSE.curriculum",
        user_question="Yes",
        dialogue_state={"pending_action": "phase_3_genai", "curriculum_phase": 2}
    )
    assert bp.phase_to_show == 3
    assert bp.target_min_words == 60
    assert bp.target_max_words == 90
    assert bp.absolute_max_words == 110
    assert bp.requires_bridge_question is True
    assert bp.next_action == "program_synthesis"


def test_evidence_selection_guard():
    bp = ResponseBlueprintEngine.create_blueprint(
        intent="COURSE.curriculum",
        user_question="Explain me about your curriculum",
        dialogue_state={}
    )
    mock_evidence = [
        {"content": "Phase 1 Data Analytics modules: Excel, SQL, Power BI, Python", "type": "curriculum"},
        {"content": "Phase 2 Machine Learning: XGBoost, Scikit-Learn", "type": "curriculum"},
        {"content": "Phase 3 Generative AI: Transformers, LangGraph", "type": "curriculum"},
        {"content": "Tuition fee is INR 45,000 with 0% EMI", "type": "fees"}
    ]
    filtered = ResponseBlueprintEngine.filter_evidence_for_blueprint(bp, mock_evidence)
    # Evidence for Phase 1 must be kept; extraneous phases and fee table must be filtered out
    assert len(filtered) == 1
    assert "Phase 1" in filtered[0]["content"]
