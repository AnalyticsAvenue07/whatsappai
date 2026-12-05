import pytest
from app.services.awareness_email_scheduler import _load_template_text, _build_awareness_html
from app.services.email_formatter import format_email_response

def test_stage0_slogan_resolution():
    # Stage 0 template has slogans block.
    # Check if _load_template_text parses it and returns a single clean slogan in quotes
    lead_name = "Rahul Sharma"
    send_date = "11 July 2026"
    
    text = _load_template_text(0, lead_name, send_date)
    
    # Assertions
    assert "slogans [" not in text
    assert "]" not in text
    # Should have a slogan in quotes
    assert '"' in text
    assert "Thank you for connecting with Analytics Avenue." in text
    assert lead_name in text
    assert send_date in text

def test_stage1_slogan_resolution():
    lead_name = "Priya Mehta"
    send_date = "11 July 2026"
    text = _load_template_text(1, lead_name, send_date)
    
    # Stage 1 quote
    assert "Arise, awake" in text or "Swami Vivekananda" in text
    assert "Analytics Avenue" in text

def test_html_builder_features():
    plain_text = (
        "Dear Rahul,\n\n"
        "Dated on: 11 July 2026\n\n"
        '"Arise, learn, and build the career you deserve."\n\n'
        "We noticed your inquiry.\n\n"
        "Call to Action:\n"
        "To proceed further, write about your profile:\n\n"
        "Name:\n"
        "Qualification:\n"
        "Age:\n"
        "Contact number:\n"
        "Whatsapp Number:\n"
        "Status: Fresher / Experienced / Unemployed\n"
        "Time and Date:\n"
        "Detailed Note:\n"
        "*Note: Write in detail.*\n\n"
        "Resources Shared for Your Reference\n"
        "• Kindly find the attached Program Brochure\n"
        "• LinkedIn Profile of Data Scientist – Subramani\n"
        "• Website  Analytics Avenue\n\n"
        "Warm regards,\n"
        "Analytics Avenue Team"
    )
    
    html = _build_awareness_html(plain_text, "Rahul")
    
    # Check layout wrappers
    assert "<!DOCTYPE html>" in html
    assert "Analytics Avenue" in html
    assert "Build Your AI Portfolio Like the Top 5% Data Experts" in html
    
    # Check that Dated on is stripped
    assert "Dated on: 11 July 2026" not in html
    
    # Check quote styling
    assert 'class="quote-box"' in html or 'border-left: 3px solid #132f5e' in html or 'border-left: 4px solid' in html or 'border-left:' in html
    assert "Arise, learn, and build the career you deserve." in html
    
    # Check CTA Profile Form styling
    assert 'class="profile-field-table"' in html or 'profile-field-table' in html
    assert "Qualification:" in html
    assert "Whatsapp Number:" in html
    
    # Check Resources rendering as links
    assert "https://www.linkedin.com/in/subramani-datascientist/" in html
    assert "Analytics Avenue" in html
    
    # Check Source is not present
    assert "Source:" not in html
    assert "TeleCRM" not in html

def test_email_formatter_output():
    ai_response = "We would be glad to help you transition into Data Science. Please let us know your availability."
    plain, html = format_email_response(ai_response, "Priya", include_greeting=True)
    
    assert "Dear Priya," in plain
    assert "Dear <strong>Priya</strong>," in html
    assert "We would be glad to help you transition" in html
    assert "<!DOCTYPE html>" in html
    assert "table" in html
    assert "width=" in html
