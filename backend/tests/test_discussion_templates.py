"""
tests/test_discussion_templates.py

Tests for the 4-day Presentation Done / Discussion Email Follow-up Sequence and Templates.
"""

import pytest
from app.services.email_renderer import render_discussion_email, validate_email_output
from app.services.email_renderer import _DISCUSSION_STAGE_SUBJECTS


def test_discussion_stage1_rendering():
    """Verify Discussion Stage 1 (Day 1) email rendering."""
    subject, plain_text, html = render_discussion_email(
        stage=1,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Discussion Follow-up 1"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "{{first_name}}" not in html
    assert "{{Name}}" not in html
    assert "{{Insert Date}}" not in html
    assert "24 August 2026" in html
    assert "Awaken your potential, strengthen your knowledge" in html
    assert "Thank you for attending the presentation session" in html
    assert "Senior Data Scientist team" in html
    assert "nk6Lx6vqApk" in html
    assert "support@analyticsavenue.in" in html

    # Plain text checks
    assert "Deepak" in plain_text
    assert "Awaken your potential" in plain_text
    assert "nk6Lx6vqApk" in plain_text


def test_discussion_stage2_rendering():
    """Verify Discussion Stage 2 (Day 2) email rendering."""
    subject, plain_text, html = render_discussion_email(
        stage=2,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Discussion Follow-up 2"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "{{Name}}" not in html
    assert "The greatest investment is the one you make in your own growth" in html
    assert "profile is still under consideration" in html
    assert "nk6Lx6vqApk" in html
    assert "Google Meet consultation session" in html


def test_discussion_stage3_rendering():
    """Verify Discussion Stage 3 (Day 3) email rendering."""
    subject, plain_text, html = render_discussion_email(
        stage=3,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Discussion Follow-up 3"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "{{Name}}" not in html
    assert "Action is the foundational key to all success" in html
    assert "consultation slots for the upcoming batch are filling up" in html
    assert "Tailored Data Engineering" in html
    assert "nk6Lx6vqApk" in html


def test_discussion_stage4_rendering():
    """Verify Discussion Stage 4 (Day 4 / Final) email rendering."""
    subject, plain_text, html = render_discussion_email(
        stage=4,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Discussion Follow-up 4"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "{{Name}}" not in html
    assert "final follow-up regarding your 1-on-1 consultation session" in html
    assert "Key Discussion Takeaways" in html
    assert "nk6Lx6vqApk" in html
    assert "finalize your Google Meet consultation session" in html


def test_all_discussion_stages_pass_validation():
    """Verify all 4 discussion stages (1-4) pass validation checks with zero errors."""
    for stage in range(1, 5):
        subject, plain_text, html = render_discussion_email(
            stage=stage,
            lead_name="Ananya Iyer",
            send_date="24 August 2026",
        )
        is_valid, errors = validate_email_output(html, plain_text, f"Discussion Stage {stage}")
        assert is_valid, f"Discussion Stage {stage} validation failed with errors: {errors}"
        assert "{{First Name}}" not in html
        assert "{{first_name}}" not in html
        assert "{{Name}}" not in html
        assert "{{Insert Date}}" not in html
        assert "{{send_date}}" not in html
        assert "{{lead_name}}" not in html


def test_discussion_preview_api_endpoint():
    """Verify FastAPI /awareness/preview endpoint returns 200 and valid rendered discussion templates."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.awareness import router

    app = FastAPI()
    app.include_router(router)

    client = TestClient(app)
    expected_subjects = {
        1: "Analytics Avenue - Discussion Follow-up 1",
        2: "Analytics Avenue - Discussion Follow-up 2",
        3: "Analytics Avenue - Discussion Follow-up 3",
        4: "Analytics Avenue - Discussion Follow-up 4",
    }

    for stage, expected_subject in expected_subjects.items():
        resp = client.get(
            f"/awareness/preview?template_type=discussion&stage={stage}&lead_name=Siddharth+Menon&send_date=24+August+2026"
        )
        assert resp.status_code == 200, f"Discussion Stage {stage} preview failed: {resp.text}"
        data = resp.json()
        assert data["subject"] == expected_subject
        assert "Siddharth" in data["html"]
        assert "{{First Name}}" not in data["html"]
        assert "{{Name}}" not in data["html"]
        assert len(data["html"]) > 200
        assert len(data["plain_text"]) > 100
