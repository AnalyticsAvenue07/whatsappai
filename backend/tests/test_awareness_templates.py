"""
tests/test_awareness_templates.py

Tests for the 4-day Fresh Lead Awareness Email Follow-up Sequence and Templates.
"""

import pytest
from app.services.email_renderer import render_awareness_email, validate_email_output
from app.crud import _AWARENESS_STAGE_DAYS, _AWARENESS_TEMPLATE_NAMES
from app.services.awareness_email_scheduler import _STAGE_SUBJECTS


def test_awareness_stage_days_4day_schedule():
    """Verify 4-day follow-up schedule is configured for Days 1, 2, 3, 4."""
    assert _AWARENESS_STAGE_DAYS[0] == 0  # Immediate (Day 0)
    assert _AWARENESS_STAGE_DAYS[1] == 1  # Day 1 (Follow-up 1)
    assert _AWARENESS_STAGE_DAYS[2] == 2  # Day 2 (Follow-up 2)
    assert _AWARENESS_STAGE_DAYS[3] == 3  # Day 3 (Follow-up 3)
    assert _AWARENESS_STAGE_DAYS[4] == 4  # Day 4 (Follow-up 4 / Final)


def test_stage1_personal_followup_rendering():
    """Verify Stage 1 (Day 1) Personal Follow-up email rendering."""
    subject, plain_text, html = render_awareness_email(
        stage=1,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Personal Follow-up"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "{{Insert Date}}" not in html
    assert "24 August 2026" in html
    assert "Swami Vivekananda" in html
    assert "19to8llGgN-qYBxofbtOxp4KxVEFjHCE1" in html
    assert "Module 1" in html
    assert "Module 2" in html
    assert "Module 3" in html
    assert "1,000+ professionals" in html

    # Plain text check
    assert "Deepak" in plain_text
    assert "Swami Vivekananda" in plain_text
    assert "19to8llGgN-qYBxofbtOxp4KxVEFjHCE1" in plain_text


def test_stage2_followup_rendering():
    """Verify Stage 2 (Day 2) Follow-up email rendering."""
    subject, plain_text, html = render_awareness_email(
        stage=2,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Follow-up"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "{{Insert Date}}" not in html
    assert "Awaken your potential" in html
    assert "1,000+ working professionals" in html
    assert "DNOB8GbpdN-" in html
    assert "mentor allocation" in html


def test_stage3_awareness3_rendering():
    """Verify Stage 3 (Day 3) Awareness 3 email rendering."""
    subject, plain_text, html = render_awareness_email(
        stage=3,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Awareness 3"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "Success belongs to those who keep learning" in html
    assert "Data Engineering + GenAI Placement Program" in html
    assert "1,000+ candidates" in html
    assert "DNOB8GbpdN-" in html


def test_stage4_final_closure_rendering():
    """Verify Stage 4 (Day 4) Awareness Final Follow-up email rendering."""
    subject, plain_text, html = render_awareness_email(
        stage=4,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Awareness Final Follow-up"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "closing your profile for the current batch" in html
    assert "Key Learning Areas" in html
    assert "Program Benefits" in html
    assert "supportteam@analyticsavenue.in" in html


def test_all_stages_pass_validation():
    """Verify all 5 stages (0-4) pass validation checks with zero errors."""
    for stage in range(5):
        subject, plain_text, html = render_awareness_email(
            stage=stage,
            lead_name="Priya Patel",
            send_date="24 August 2026",
        )
        is_valid, errors = validate_email_output(html, plain_text, f"Stage {stage}")
        assert is_valid, f"Stage {stage} validation failed with errors: {errors}"
        assert "{{First Name}}" not in html
        assert "{{first_name}}" not in html
        assert "{{Insert Date}}" not in html
        assert "{{send_date}}" not in html
        assert "{{lead_name}}" not in html


def test_awareness_preview_api_endpoint():
    """Verify FastAPI /awareness/preview endpoint returns 200 and valid rendered templates."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.awareness import router

    app = FastAPI()
    app.include_router(router)

    client = TestClient(app)
    expected_subjects = {
        1: "Analytics Avenue - Personal Follow-up",
        2: "Analytics Avenue - Follow-up",
        3: "Analytics Avenue - Awareness 3",
        4: "Analytics Avenue - Awareness Final Follow-up",
    }

    for stage, expected_subject in expected_subjects.items():
        resp = client.get(
            f"/awareness/preview?template_type=awareness&stage={stage}&lead_name=Rahul+Verma&send_date=24+August+2026"
        )
        assert resp.status_code == 200, f"Stage {stage} preview failed: {resp.text}"
        data = resp.json()
        assert data["subject"] == expected_subject
        assert "Rahul" in data["html"]
        assert "{{First Name}}" not in data["html"]
        assert len(data["html"]) > 200
        assert len(data["plain_text"]) > 100
