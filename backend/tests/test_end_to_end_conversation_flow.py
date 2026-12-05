import pytest
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.response_blueprint_engine import ResponseBlueprintEngine
from app.services.response_renderer import ResponseRenderer


def test_greeting_blueprint():
    bp = ResponseBlueprintEngine.create_blueprint(
        intent='SUPPORT.greeting',
        user_question='Hello',
        dialogue_state={},
    )
    assert bp.intent == 'SUPPORT.greeting'
    assert 'warm_greeting' in bp.required_sections
    assert bp.requires_bridge_question is False


def test_broad_program_overview_blueprint():
    bp = ResponseBlueprintEngine.create_blueprint(
        intent='COURSE.program_overview',
        user_question='Explain me about the program',
        dialogue_state={},
    )
    assert bp.intent == 'COURSE.program_overview'
    assert bp.phase_to_show is None
    assert bp.next_action == 'phase_1_curriculum'
    assert 'three_phases_summary' in bp.required_sections
    assert 'curriculum_dump' in bp.forbidden_content_keys


def test_curriculum_phase_1_blueprint():
    bp = ResponseBlueprintEngine.create_blueprint(
        intent='COURSE.curriculum',
        user_question='Explain me about the curriculum',
        dialogue_state={},
    )
    assert bp.intent == 'COURSE.curriculum_phase1'
    assert bp.phase_to_show == 1
    assert bp.next_action == 'phase_2_ml'
    assert 'Would you like me to walk you through Phase 2' in (bp.suggested_bridge or '')


def test_affirmation_progression_phase_2():
    # User says 'Yes' when pending_action is phase_2_ml
    bp = ResponseBlueprintEngine.create_blueprint(
        intent='CONFIRMATION.yes',
        user_question='Yes',
        dialogue_state={'pending_action': 'phase_2_ml', 'curriculum_phase': 1},
    )
    assert bp.intent == 'COURSE.curriculum_phase2'
    assert bp.phase_to_show == 2
    assert bp.next_action == 'phase_3_genai'
    assert 'Would you like me to walk you through Phase 3' in (bp.suggested_bridge or '')


def test_affirmation_progression_phase_3():
    # User says 'Sure, go ahead' when pending_action is phase_3_genai
    bp = ResponseBlueprintEngine.create_blueprint(
        intent='CONFIRMATION.yes',
        user_question='Sure, go ahead',
        dialogue_state={'pending_action': 'phase_3_genai', 'curriculum_phase': 2},
    )
    assert bp.intent == 'COURSE.curriculum_phase3'
    assert bp.phase_to_show == 3
    assert bp.next_action == 'program_synthesis'
    assert '90-day program brings these three phases together' in (bp.suggested_bridge or '')


def test_affirmation_progression_synthesis():
    # User says 'Yes please' when pending_action is program_synthesis
    bp = ResponseBlueprintEngine.create_blueprint(
        intent='CONFIRMATION.yes',
        user_question='Yes please',
        dialogue_state={'pending_action': 'program_synthesis', 'curriculum_phase': 3},
    )
    assert bp.intent == 'COURSE.program_synthesis'
    assert bp.phase_to_show is None
    assert bp.next_action == 'consultation'
    assert '1:1 consultation' in (bp.suggested_bridge or '')


def test_response_renderer_strips_internal_artifacts():
    raw_structured = {
        'title': 'Phase 1 — Data Analytics Foundation [E1]',
        'bullets': [
            'Excel & Advanced SQL queries for data modeling [E2]',
            'Power BI dashboards & KPI tracking [chunk_1]',
        ],
        'practical_focus': '<think>Focus on ETL</think> Building enterprise sales dashboards [E3]',
        'closing_question': 'Would you like me to walk you through Phase 2 — Machine Learning?',
    }

    rendered = ResponseRenderer.render_whatsapp(raw_structured)
    assert '[E1]' not in rendered
    assert '[E2]' not in rendered
    assert '[E3]' not in rendered
    assert '[chunk_1]' not in rendered
    assert '<think>' not in rendered
    assert '</think>' not in rendered
    assert '• Excel & Advanced SQL' in rendered
    assert '• Power BI dashboards' in rendered
    assert '• Practical Focus:' in rendered
    assert 'Would you like me to walk you through Phase 2 — Machine Learning?' in rendered