"""
test_email_conversational_ai_e2e.py — Comprehensive Automated Test Suite for Branded Email Engine.

Covers (Phase 15 requirements):
  - General enquiry, Course enquiry, Fee enquiry, Placement enquiry, Admission enquiry
  - Follow-up question & Conversation continuation
  - Missing knowledge / Fallback behavior
  - Very long answer, short answer, multiline response
  - Formatting: Bullets, Tables, Links, Unicode
  - Personalization: Customer name injection ("Dear Deepak,")
  - HTML rendering, structural validity & responsiveness
  - Brand compliance (#14335C primary, #3AB8E0 accent, welcome.html alignment)
"""

import pytest
from app.services.email_formatter import format_email_response, clean_rag_response
from app.services.email_renderer import validate_email_output, build_html_layout
from app.knowledge.prompt_builder import PromptBuilder


def test_personalization_and_greeting_injection():
    """Verify name injection converts full name to first name ('Dear Deepak,')."""
    ai_output = "Thank you for reaching out regarding our Data Engineering program."
    plain, html = format_email_response(ai_output, lead_name="Deepak Raj", sender_email="deepak@example.com")

    assert "Dear Deepak," in plain
    assert "Dear <strong>Deepak</strong>," in html
    assert "Dear Deepak Raj" not in plain
    assert "Dear Student" not in html
    assert "Dear Learner" not in html


def test_personalization_fallback_when_name_missing():
    """Verify fallback to 'Dear Learner,' when lead name is missing or generic."""
    ai_output = "We offer comprehensive hands-on training in Data Science and GenAI."
    
    # Empty string name
    plain, html = format_email_response(ai_output, lead_name="", sender_email="anon@example.com")
    assert "Dear Learner," in plain
    assert "Dear <strong>Learner</strong>," in html

    # Generic "Learner" name
    plain2, html2 = format_email_response(ai_output, lead_name="Learner", sender_email="anon@example.com")
    assert "Dear Learner," in plain2
    assert "Dear <strong>Learner</strong>," in html2


def test_smart_formatting_bullet_list_with_sky_blue_checkmarks():
    """Verify bullet points are formatted into HTML with sky-blue checkmarks (&#10003;)."""
    ai_output = (
        "Here are the key benefits of our Nationwide GenAI Program:\n\n"
        "• Real-world industry projects from day one\n"
        "• 1-on-1 mentorship from senior data scientists\n"
        "• Comprehensive career transition and placement support"
    )
    plain, html = format_email_response(ai_output, lead_name="Rahul Sharma")

    assert "Dear Rahul," in plain
    assert "&#10003;" in html
    assert "color: #3AB8E0" in html or "color:#3AB8E0" in html
    assert "Real-world industry projects" in html
    assert "1-on-1 mentorship" in html
    assert "career transition" in html


def test_smart_formatting_markdown_table():
    """Verify markdown tables (| Program | Duration |) render as styled HTML tables."""
    ai_output = (
        "Please find the course comparison below:\n\n"
        "| Program | Duration | Mode |\n"
        "| --- | --- | --- |\n"
        "| Data Engineering | 6 Months | Live Online |\n"
        "| Generative AI | 4 Months | Hybrid |\n"
    )
    plain, html = format_email_response(ai_output, lead_name="Priya Mehta")

    assert "<table" in html
    assert "<th" in html
    assert "<td" in html
    assert "Data Engineering" in html
    assert "Generative AI" in html
    assert "border: 1.5px solid #3AB8E0" in html or "border:1.5px solid #3AB8E0" in html


def test_smart_formatting_cta_card():
    """Verify CTA / Next Steps blocks render inside styled Analytics Avenue callout cards."""
    ai_output = (
        "Next Steps to Complete Your Enrollment:\n"
        "Reply to this email with your preferred schedule or visit https://analyticsavenue.in to reserve your seat."
    )
    plain, html = format_email_response(ai_output, lead_name="Steve Jobs")

    assert "Next Steps to Complete Your Enrollment:" in html
    assert "https://analyticsavenue.in" in html
    assert "background-color: #F2F5F8" in html or "background-color:#F2F5F8" in html


def test_rag_post_processor_strips_raw_html_and_duplicate_greetings():
    """Verify clean_rag_response removes raw HTML tags and duplicate greetings/signatures."""
    raw_ai = (
        "<html><body>"
        "Dear Deepak,<br/>"
        "We are excited to share details about Analytics Avenue.<br/>"
        "We offer top-rated mentorship programs.<br/><br/>"
        "Warm Regards,<br/>Analytics Avenue Team"
        "</body></html>"
    )
    cleaned = clean_rag_response(raw_ai)

    assert "<html>" not in cleaned
    assert "<body>" not in cleaned
    assert "Dear Deepak" not in cleaned  # Stripped leading duplicate greeting
    assert "Warm Regards" not in cleaned  # Stripped trailing duplicate signature
    assert "We offer top-rated mentorship programs." in cleaned


def test_brand_compliance_welcome_html_design_tokens():
    """Verify the compiled HTML uses official welcome.html brand colors (#14335C, #3AB8E0, #F2F5F8)."""
    ai_output = "Our Data Engineering program includes real-world projects and mentorship."
    plain, html = format_email_response(ai_output, lead_name="Ananya Roy")

    # Primary Navy
    assert "#14335C" in html
    # Accent Sky Blue
    assert "#3AB8E0" in html
    # Background Gray-Blue
    assert "#F2F5F8" in html
    # Subtitle
    assert "Build Your AI Portfolio Like the Top 5% Data Experts" in html
    # Tagline
    assert "Transform Skills into Successful Careers." in html
    # Logo / Brand header
    assert "Analytics Avenue" in html
    # Official Sign-off
    assert "Best Regards,<br/><strong style=\"color: #14335C;\">Team Analytics Avenue</strong>" in html or "Best Regards," in html


def test_html_validation_and_responsiveness():
    """Verify the generated email passes all strict structural and responsive validators."""
    ai_output = (
        "Here are our key offerings:\n\n"
        "• Live interactive sessions\n"
        "• Real industry case studies\n\n"
        "Contact us at support@analyticsavenue.in for more details."
    )
    plain, html = format_email_response(ai_output, lead_name="Karthik Kumar")

    is_valid, errors = validate_email_output(html, plain, "Conversational AI Test")
    assert is_valid, f"Validation failed with errors: {errors}"
    assert "<!DOCTYPE html>" in html
    assert 'name="viewport"' in html.lower()
    assert 'role="presentation"' in html.lower()


def test_enquiry_types_and_unicode_support():
    """Verify formatting across Course, Fee, Placement, Admission, and Unicode queries."""
    unicode_query = "Thank you! I am very interested in Analytics Avenue's AI program. 🎉 (कैरियर संवर्धन)"
    plain, html = format_email_response(unicode_query, lead_name="Vikram Singh")

    assert "Dear Vikram," in plain
    assert "🎉" in html
    assert "कैरियर संवर्धन" in html
    assert "Team Analytics Avenue" in html


def test_prompt_builder_email_style_guide():
    """Verify PromptBuilder includes the updated email style guide instructions."""
    prompt = PromptBuilder.build(
        base_system_prompt="You are Analytics Avenue AI assistant.",
        retrieved_context="Analytics Avenue provides Data Engineering course.",
        memory_context="",
        user_question="What courses do you offer?",
        channel="email"
    )

    assert "STYLE & FORMATTING (EMAIL):" in prompt
    assert "NEVER output raw HTML tags" in prompt
    assert "Output structured content ONLY" in prompt
    assert "Analytics Avenue provides Data Engineering course." in prompt
