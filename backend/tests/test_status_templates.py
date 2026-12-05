"""
tests/test_status_templates.py

Tests for CRM status email templates: Won, Call Not Picked / Not Interested Closure, and Payment Received.
"""

import pytest
from app.services.email_renderer import render_status_email, validate_email_output
from app.services.status_automation_engine import normalize_status_key, STATUS_AUTOMATION_RULES


def test_status_won_rendering():
    """Verify Won (Welcome Aboard) email rendering."""
    subject, plain_text, html = render_status_email(
        status_key="won",
        lead_name="Deepak Raj",
    )

    assert subject == "Analytics Avenue - Welcome Aboard"
    assert "Deepak" in html
    assert "Congratulations, and welcome aboard!" in html
    assert "What’s Next?" in html or "What&#8217;s Next?" in html or "What&rsquo;s Next?" in html or "What's Next" in html
    assert "Your Learning Journey Includes" in html
    assert "Every expert was once a beginner" in html
    assert "supportteam@analyticsavenue.in" in html or "Analytics Avenue" in html
    assert "Transform Skills into Successful Careers." in html

    # Plain text checks
    assert "Deepak" in plain_text
    assert "Analytics Avenue" in plain_text


def test_status_call_not_picked_rendering():
    """Verify Call Not Picked / Not Interested Closure email rendering."""
    subject, plain_text, html = render_status_email(
        status_key="call not picked",
        lead_name="Deepak Raj",
    )

    assert subject == "Analytics Avenue - Not Interested Closure" or "Thanks" in subject
    assert "Deepak" in html
    assert "Thank you for taking the time to speak with us" in html
    assert "Our Learning Areas" in html
    assert "Why Analytics Avenue?" in html
    assert "Useful Resources" in html
    assert "supportteam@analyticsavenue.in" in html
    assert "Transform Skills into Successful Careers." in html


def test_status_payment_received_rendering():
    """Verify Payment Received (Enrollment Confirmed) email rendering."""
    subject, plain_text, html = render_status_email(
        status_key="payment received",
        lead_name="Deepak Raj",
    )

    assert subject == "Analytics Avenue - Enrollment Confirmed"
    assert "Deepak" in html
    assert "Thank you for sharing your payment confirmation" in html
    assert "payment has been successfully received" in html
    assert "Batch Allocation" in html
    assert "Mentor Assignment" in html
    assert "Your journey toward becoming an industry-ready Data Professional starts today" in html
    assert "Transform Skills into Successful Careers." in html


def test_all_status_templates_pass_validation():
    """Verify won, call not picked, and payment received pass validation checks."""
    for key in ("won", "call not picked", "not interested", "payment received"):
        subject, plain_text, html = render_status_email(
            status_key=key,
            lead_name="Meera Nambiar",
        )
        is_valid, errors = validate_email_output(html, plain_text, f"Status Email ({key})")
        assert is_valid, f"Status template {key} validation failed: {errors}"
        assert "{{First Name}}" not in html
        assert "{{first_name}}" not in html
        assert "{{candidate_name}}" not in html
        assert "{{lead_name}}" not in html


def test_status_preview_api_endpoint():
    """Verify FastAPI /awareness/preview endpoint returns 200 for status templates."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.awareness import router

    app = FastAPI()
    app.include_router(router)

    client = TestClient(app)

    for status_type in ("won", "call_not_picked", "payment_received"):
        resp = client.get(
            f"/awareness/preview?template_type={status_type}&lead_name=Priyanka+Chopra"
        )
        assert resp.status_code == 200, f"Status {status_type} preview failed: {resp.text}"
        data = resp.json()
        assert "Priyanka" in data["html"]
        assert len(data["html"]) > 200
        assert len(data["plain_text"]) > 50
