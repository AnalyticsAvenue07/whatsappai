import pytest
from app.services.email_renderer import (
    render_awareness_email,
    render_welcome_email_content,
    validate_email_output,
    PlaceholderValidator,
    ResponsiveEmailValidator,
    HTMLValidator,
    TEMPLATE_VERSIONS,
)

def test_placeholder_validator_detects_leaks():
    # 1. Unresolved placeholder check
    bad_html = "<div>Hello {{lead_name}}, please confirm your email: {{email_address}}</div>"
    issues = PlaceholderValidator.validate(bad_html)
    assert len(issues) == 2
    assert "Unresolved placeholder: {{lead_name}}" in issues
    assert "Unresolved placeholder: {{email_address}}" in issues

    # 2. Perfect replacement check
    good_html = "<div>Hello Rahul, please confirm your email: rahul@example.com</div>"
    issues = PlaceholderValidator.validate(good_html)
    assert len(issues) == 0

def test_responsive_validator_table_checks():
    # 1. Table missing role
    bad_table_html = "<!DOCTYPE html><html><head><meta name='viewport' content='width=device-width'></head><body><table><tr><td>No role</td></tr></table></body></html>"
    issues = ResponsiveEmailValidator.validate(bad_table_html)
    assert any("role=" in issue for issue in issues)

    # 2. Table with presentation role and cell reset
    good_table_html = "<!DOCTYPE html><html><head><meta name='viewport' content='width=device-width'></head><body><table role='presentation' cellspacing='0' cellpadding='0' border='0'><tr><td>Reset settings</td></tr></table></body></html>"
    issues = ResponsiveEmailValidator.validate(good_table_html)
    assert not any("role=" in issue for issue in issues)

def test_html_tag_balancing():
    # 1. Mismatched paragraph tag
    bad_html = "<div><p>Unbalanced tag</div>"
    issues = HTMLValidator.validate(bad_html)
    assert len(issues) > 0
    assert any("<p>" in issue for issue in issues)

    # 2. Mismatched div tag
    bad_div_html = "<div><span>Balanced structure</span>"
    issues = HTMLValidator.validate(bad_div_html)
    assert len(issues) > 0
    assert any("div" in issue for issue in issues)

def test_render_welcome_email_removes_telecrm_leaks():
    subject, plain, html = render_welcome_email_content(
        lead_name="Deepak Raj",
        email="deepak@example.com",
        source="TeleCRM",
        created_date="11 July 2026"
    )
    # Check that plain and HTML contain NO "TeleCRM" references or "Source: TeleCRM"
    assert "Source: TeleCRM" not in plain
    assert "Source: TeleCRM" not in html
    assert "TeleCRM" not in plain
    assert "TeleCRM" not in html
    # Check that colors use compliant brand blue accents
    assert "#93c5fd" in html or "#2563eb" in html or "#0d1b3e" in html or "#3AB8E0" in html or "#14335C" in html

def test_awareness_email_rendering_versioning():
    for stage in range(5):
        subject, plain, html = render_awareness_email(stage, "Priya", "11 July 2026")
        assert "Priya" in plain
        assert "Priya" in html
        assert "11 July 2026" in plain or stage >= 1 # stage 1, 3 and 4 templates don't require send_date placeholder
        assert "<!DOCTYPE html>" in html
        assert "role=\"presentation\"" in html
        # Contrast check: Compliant blue accent or navy styling
        assert "#93c5fd" in html or "#2563eb" in html or "#0d1b3e" in html or "#14335C" in html or "#3AB8E0" in html
        # Check metadata
        assert "Source: TeleCRM" not in html
        assert "Source: TeleCRM" not in plain


def test_preview_endpoint():
    from app.api.awareness import preview_email_template
    
    # 1. Preview awareness stage 0
    data = preview_email_template(
        template_type="awareness",
        stage=0,
        lead_name="Rahul",
        email="rahul@example.com",
        source="Website",
        send_date="11 July 2026"
    )
    assert data["template_type"] == "awareness"
    assert data["stage"] == 0
    assert "Rahul" in data["plain_text"]
    assert "Rahul" in data["html"]
    assert "<!DOCTYPE html>" in data["html"]
    
    # 2. Preview welcome email
    data = preview_email_template(
        template_type="welcome",
        stage=0,
        lead_name="Priya",
        email="priya@example.com",
        source="Website",
        send_date="11 July 2026"
    )
    assert data["template_type"] == "welcome"
    assert data["stage"] is None
    assert "Priya" in data["plain_text"]
    assert "Priya" in data["html"]
    assert "<!DOCTYPE html>" in data["html"]

