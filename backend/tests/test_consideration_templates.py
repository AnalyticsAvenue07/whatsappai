"""
tests/test_consideration_templates.py

Tests for the 4-day Presentation Schedule / Consideration Email Follow-up Sequence and Templates.
"""

import pytest
from app.services.email_renderer import render_consideration_email, validate_email_output
from app.services.email_renderer import _CONSIDERATION_STAGE_SUBJECTS


def test_consideration_stage1_rendering():
    """Verify Consideration Stage 1 (Day 1) email rendering."""
    subject, plain_text, html = render_consideration_email(
        stage=1,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Consideration Follow-up 1"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "{{first_name}}" not in html
    assert "Success belongs to those who keep learning" in html
    assert "Thank you for connecting with us earlier" in html
    assert "In This Session, We Will Cover" in html
    assert "1yTtMc7qW4NZCVh2CRdBogejQrr1w2nvT" in html
    assert "Kindly reply with your availability" in html

    # Plain text checks
    assert "Deepak" in plain_text
    assert "Success belongs to those who keep learning" in plain_text
    assert "1yTtMc7qW4NZCVh2CRdBogejQrr1w2nvT" in plain_text


def test_consideration_stage2_rendering():
    """Verify Consideration Stage 2 (Day 2) email rendering."""
    subject, plain_text, html = render_consideration_email(
        stage=2,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Consideration Follow-up 2"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "Knowledge gives direction" in html
    assert "We tried reaching you regarding your enquiry" in html
    assert "1yTtMc7qW4NZCVh2CRdBogejQrr1w2nvT" in html
    assert "Kindly reply with your availability" in html


def test_consideration_stage3_rendering():
    """Verify Consideration Stage 3 (Day 3) email rendering."""
    subject, plain_text, html = render_consideration_email(
        stage=3,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Consideration Follow-up 3"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "Great achievements begin with the courage to learn" in html
    assert "upcoming PPT session for the" in html
    assert "DNOB8GbpdN-" in html
    assert "convenient timing" in html


def test_consideration_stage4_rendering():
    """Verify Consideration Stage 4 (Day 4 / Final) email rendering."""
    subject, plain_text, html = render_consideration_email(
        stage=4,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Consideration Follow-up 4"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "final invitation to explore" in html
    assert "Our Upcoming PPT Session Will Provide Complete Clarity On" in html
    assert "DNOB8GbpdN-" in html
    assert "Kindly reply with your availability" in html


def test_all_consideration_stages_pass_validation():
    """Verify all 4 consideration stages (1-4) pass validation checks with zero errors."""
    for stage in range(1, 5):
        subject, plain_text, html = render_consideration_email(
            stage=stage,
            lead_name="Aarav Sharma",
            send_date="24 August 2026",
        )
        is_valid, errors = validate_email_output(html, plain_text, f"Consideration Stage {stage}")
        assert is_valid, f"Consideration Stage {stage} validation failed with errors: {errors}"
        assert "{{First Name}}" not in html
        assert "{{first_name}}" not in html
        assert "{{Insert Date}}" not in html
        assert "{{send_date}}" not in html
        assert "{{lead_name}}" not in html


def test_consideration_preview_api_endpoint():
    """Verify FastAPI /awareness/preview endpoint returns 200 and valid rendered consideration templates."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.awareness import router

    app = FastAPI()
    app.include_router(router)

    client = TestClient(app)
    expected_subjects = {
        1: "Analytics Avenue - Consideration Follow-up 1",
        2: "Analytics Avenue - Consideration Follow-up 2",
        3: "Analytics Avenue - Consideration Follow-up 3",
        4: "Analytics Avenue - Consideration Follow-up 4",
    }

    for stage, expected_subject in expected_subjects.items():
        resp = client.get(
            f"/awareness/preview?template_type=consideration&stage={stage}&lead_name=Pooja+Hegde&send_date=24+August+2026"
        )
        assert resp.status_code == 200, f"Consideration Stage {stage} preview failed: {resp.text}"
        data = resp.json()
        assert data["subject"] == expected_subject
        assert "Pooja" in data["html"]
        assert "{{First Name}}" not in data["html"]
        assert len(data["html"]) > 200
        assert len(data["plain_text"]) > 100
