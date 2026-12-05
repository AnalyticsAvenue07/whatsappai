import pytest
from app.services.email_renderer import render_welcome_email_content, render_awareness_email, validate_email_output
from app.services.email_service import _build_welcome_email, EmailService

def test_welcome_email_rendering_qc_compliance():
    subject, plain_text, html_content = render_welcome_email_content(
        lead_name="Rahul Sharma",
        email="rahul.sharma@example.com",
        source="Website",
        created_date="22 July 2026",
    )

    # 1. Subject check
    assert subject == "Welcome to Analytics Avenue – Thank You for Connecting With Us"

    # 2. Header & Logo check (Gap 1)
    assert "Build Your AI Portfolio Like the Top 5% Data Experts" in html_content
    assert "Analytics Avenue" in html_content

    # 3. Greeting check (Gap 2)
    assert "Dear Rahul," in html_content or "Dear <strong>Rahul</strong>," in html_content
    assert "Dear Rahul," in plain_text
    assert "Hello Rahul Sharma," not in html_content

    # 4. Source line check (Gap 3)
    assert "source-line" not in html_content
    assert "You reached out through our website" not in html_content

    # 5. Body copy rewrite & Required Bolds/Stats (Gap 4)
    assert "Thank you for contacting" in html_content and "Analytics Avenue." in html_content
    assert "1,000+" in html_content
    assert "500+" not in html_content
    assert "500+" not in plain_text

    # 6. Steps section circle badges & new copy (Gap 6)
    assert "Profile Review" in html_content
    assert "Personal Consultation (Within One Business Day)" in html_content
    assert "Personalized Career Roadmap" in html_content
    assert "border-radius: 50%" in html_content or "border-radius:50%" in html_content or "border-radius: 50%" in html_content

    # 7. What You Will Gain Section (Gap A)
    assert "What You Will Gain" in html_content
    assert "What You'll Gain" not in html_content
    assert "✓" in html_content or "&#10003;" in html_content
    assert "Hands-on experience by rebuilding real-world industry projects" in html_content
    assert "One-month internship with practical exposure" in html_content
    assert "One-to-one mentorship from experienced industry professionals" in html_content
    assert "Career transition and placement support" in html_content
    assert "Training in Data Engineering and Generative AI" in html_content
    assert "Portfolio-ready real-time projects" in html_content

    # 8. Single Contact Information Card (Gap B)
    assert "Contact Information" in html_content
    assert "cta-box" not in html_content
    assert "Program brochure attached" not in html_content

    # 9. Closing Paragraph (Gap C)
    assert "We look forward to understanding your career aspirations" in html_content
    assert "We look forward to understanding your career aspirations" in plain_text

    # 10. Sign-Off (Gap D)
    assert "Best Regards," in html_content
    assert "Best Regards," in plain_text
    assert "Team Analytics Avenue" in html_content
    assert "Team Analytics Avenue" in plain_text
    assert "Warm Regards," not in html_content
    assert "Analytics Avenue Team" not in html_content

    # 11. Standalone Tagline (Gap E)
    assert "Transform Skills into Successful Careers." in html_content
    assert "Transform Skills into Successful Careers." in plain_text

    # 12. Simplified Footer (Gap F)
    assert "&copy; 2026 Analytics Avenue. All rights reserved." in html_content or "© 2026 Analytics Avenue. All rights reserved." in html_content
    assert "This message was sent to" not in html_content

    # 13. Gold hex removal check (Gap 8)
    assert "#ffd04d" not in html_content
    assert "#e8a020" not in html_content

    # 14. Internal Metadata Leak Check (Issue 12)
    assert "Source: TeleCRM" not in html_content
    assert "Source: TeleCRM" not in plain_text
    assert "telecrm" not in html_content.lower()

    # 15. Unresolved Placeholders Check (Issue 8)
    assert "{{" not in html_content
    assert "}}" not in html_content
    assert "{{" not in plain_text
    assert "}}" not in plain_text

    # 16. Validation output check
    is_valid, errors = validate_email_output(html_content, plain_text, "Welcome Test v3")
    assert is_valid, f"Email validation failed with errors: {errors}"


def test_awareness_email_rendering_qc_compliance():
    for stage in range(5):
        subject, plain_text, html_content = render_awareness_email(
            stage=stage,
            lead_name="Priya Mehta",
            send_date="22 July 2026"
        )
        assert subject is not None
        assert "Priya" in plain_text
        assert "Priya" in html_content
        assert "<!DOCTYPE html>" in html_content
        assert "Build Your AI Portfolio Like the Top 5% Data Experts" in html_content
        assert "Source: TeleCRM" not in html_content
        assert "Source: TeleCRM" not in plain_text
        assert "500+" not in plain_text


def test_mime_building_and_structure():
    service = EmailService()
    mime = service._build_mime(
        to_email="test@example.com",
        to_name="Test Lead",
        subject="Welcome Test",
        plain_text="Plain text body",
        html="<p>HTML body</p>"
    )
    assert mime["Subject"] == "Welcome Test"
    assert mime["To"] == "Test Lead <test@example.com>"
    assert mime.get_content_type() == "multipart/alternative"
    payload = mime.get_payload()
    assert len(payload) == 2
    assert payload[0].get_content_type() == "text/plain"
    assert payload[1].get_content_type() == "text/html"
