"""
Test Suite for ResponseRenderer & Anti-Robot WhatsApp Cleansing.
"""

import pytest
from app.services.response_renderer import ResponseRenderer


def test_structured_whatsapp_rendering():
    structured_payload = {
        "title": "Analytics Avenue’s program is designed as a progressive 3-phase journey. In Phase 1 — Data Analytics:",
        "bullets": [
            "Core Stack: Advanced Excel, SQL (CTEs, Window Functions), Power BI, and Python",
            "Business Projects: 6 hands-on industry projects across Marketing, BFSI, and Healthcare",
            "Outcome: Job-ready analytical storytelling and dashboard design"
        ],
        "practical_focus": "You will build production-grade dashboards using real-world enterprise datasets.",
        "closing_question": "Would you like me to walk you through Phase 2 — Machine Learning?",
        "answer": "Fallback text"
    }

    rendered = ResponseRenderer.render_whatsapp(structured_payload)
    
    assert "• Core Stack:" in rendered
    assert "• Business Projects:" in rendered
    assert "• Practical Focus:" in rendered
    assert "Would you like me to walk you through Phase 2 — Machine Learning?" in rendered
    assert "###" not in rendered
    assert "[E1]" not in rendered
    assert "<think>" not in rendered

    word_count = ResponseRenderer.count_words(rendered)
    assert 40 <= word_count <= 95


def test_anti_robot_preamble_filter():
    robotic_text = (
        "Authoritative Analytics Avenue 3-Phase Curriculum:\n"
        "Phase 1 covers SQL and Power BI.\n\n"
        "Would you like to know more?"
    )
    cleaned = ResponseRenderer.sanitize_human_text(robotic_text)
    assert "Authoritative Analytics Avenue 3-Phase Curriculum" not in cleaned
    assert "Analytics Avenue's program is structured" in cleaned or "SQL and Power BI" in cleaned


def test_citation_artifact_removal():
    messy_text = "Phase 1 covers SQL [E1] and Power BI [chunk_102]. <think>reasoning</think> Would you like to proceed?"
    cleaned = ResponseRenderer.sanitize_human_text(messy_text)
    assert "[E1]" not in cleaned
    assert "[chunk_102]" not in cleaned
    assert "<think>" not in cleaned
    assert "Phase 1 covers SQL and Power BI." in cleaned
    assert "Would you like to proceed?" in cleaned
    assert "[chunk_102]" not in cleaned
    assert "<think>" not in cleaned
    assert "Phase 1 covers SQL and Power BI." in cleaned
