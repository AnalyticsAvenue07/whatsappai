"""
tests/test_purchase_templates.py

Tests for the 4-day Fee Pending / Purchase Email Follow-up Sequence and Templates.
"""

import pytest
from app.services.email_renderer import render_purchase_email, validate_email_output
from app.services.email_renderer import _PURCHASE_STAGE_SUBJECTS


def test_purchase_stage1_rendering():
    """Verify Purchase Stage 1 (Day 1) email rendering."""
    subject, plain_text, html = render_purchase_email(
        stage=1,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Purchase Follow-up 1"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "{{first_name}}" not in html
    assert "{{Name}}" not in html
    assert "{{Date}}" not in html
    assert "Personalized Data Prescription" in html
    assert "Meet Your Expert Mentors" in html
    assert "Subramani" in html
    assert "Nishanth" in html
    assert "aard@uco" in html
    assert "https://pages.razorpay.com/feelink" in html
    assert "DNOB8GbpdN-" in html

    # Plain text checks
    assert "Deepak" in plain_text
    assert "Personalized Data Prescription" in plain_text
    assert "aard@uco" in plain_text


def test_purchase_stage2_rendering():
    """Verify Purchase Stage 2 (Day 2) email rendering."""
    subject, plain_text, html = render_purchase_email(
        stage=2,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Purchase Follow-up 2"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "{{Name}}" not in html
    assert "Your Learning Journey" in html
    assert "Onboarding" in html
    assert "Certification" in html
    assert "aard@uco" in html
    assert "Success comes to those who consistently learn" in html


def test_purchase_stage3_rendering():
    """Verify Purchase Stage 3 (Day 3) email rendering."""
    subject, plain_text, html = render_purchase_email(
        stage=3,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Purchase Follow-up 3"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "{{Name}}" not in html
    assert "The greatest investment is the one you make in your own growth" in html
    assert "Initial Enrollment Amount" in html
    assert "5,000" in html
    assert "aard@uco" in html
    assert "https://pages.razorpay.com/feelink" in html


def test_purchase_stage4_rendering():
    """Verify Purchase Stage 4 (Day 4 / Final) email rendering."""
    subject, plain_text, html = render_purchase_email(
        stage=4,
        lead_name="Deepak Raj",
        send_date="24 August 2026",
    )

    assert subject == "Analytics Avenue - Purchase Follow-up 4"
    assert "Deepak" in html
    assert "{{First Name}}" not in html
    assert "{{Name}}" not in html
    assert "Opportunities multiply as they are seized" in html
    assert "final follow-up regarding your enrollment" in html
    assert "5,000" in html
    assert "aard@uco" in html
    assert "https://pages.razorpay.com/feelink" in html


def test_all_purchase_stages_pass_validation():
    """Verify all 4 purchase stages (1-4) pass validation checks with zero errors."""
    for stage in range(1, 5):
        subject, plain_text, html = render_purchase_email(
            stage=stage,
            lead_name="Vikram Seth",
            send_date="24 August 2026",
        )
        is_valid, errors = validate_email_output(html, plain_text, f"Purchase Stage {stage}")
        assert is_valid, f"Purchase Stage {stage} validation failed with errors: {errors}"
        assert "{{First Name}}" not in html
        assert "{{first_name}}" not in html
        assert "{{Name}}" not in html
        assert "{{Date}}" not in html
        assert "{{Insert Date}}" not in html
        assert "{{send_date}}" not in html
        assert "{{lead_name}}" not in html


def test_purchase_preview_api_endpoint():
    """Verify FastAPI /awareness/preview endpoint returns 200 and valid rendered purchase templates."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.awareness import router

    app = FastAPI()
    app.include_router(router)

    client = TestClient(app)
    expected_subjects = {
        1: "Analytics Avenue - Purchase Follow-up 1",
        2: "Analytics Avenue - Purchase Follow-up 2",
        3: "Analytics Avenue - Purchase Follow-up 3",
        4: "Analytics Avenue - Purchase Follow-up 4",
    }

    for stage, expected_subject in expected_subjects.items():
        resp = client.get(
            f"/awareness/preview?template_type=purchase&stage={stage}&lead_name=Kavita+Krishnan&send_date=24+August+2026"
        )
        assert resp.status_code == 200, f"Purchase Stage {stage} preview failed: {resp.text}"
        data = resp.json()
        assert data["subject"] == expected_subject
        assert "Kavita" in data["html"]
        assert "{{First Name}}" not in data["html"]
        assert "{{Name}}" not in data["html"]
        assert len(data["html"]) > 200
        assert len(data["plain_text"]) > 100
