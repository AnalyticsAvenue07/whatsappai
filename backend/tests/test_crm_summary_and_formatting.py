import pytest
from app.services.memory_manager import MultiLevelMemoryManager
from app.services.consultation_handler import ConsultationHandler
from app.services.crm_summary_validator import CRMSummaryValidator
import unittest.mock as mock


def test_memory_manager_summary_generation_no_filler():
    """Verify summary generation eliminates 'No additional details provided' and outputs rich bullets."""
    mem = MultiLevelMemoryManager()
    mem.episodic.background = "Mechanical Engineer with 3 years experience"
    mem.episodic.preferred_course = "Data Analytics Masterclass"
    mem.episodic.preferred_schedule = "Weekend Live Online"
    mem.short_term.add_turn("user", "Hi, I am a mechanical engineer looking to switch to data analytics. What is the curriculum and fee?")
    mem.short_term.add_turn("assistant", "Our Data Analytics program covers Python, SQL, and Power BI with weekend live sessions.")
    mem.short_term.add_turn("user", "Can I schedule a call with your counselor?")

    summary = mem.generate_summary_for_notification()
    assert "no additional details provided" not in summary.lower()
    assert "•" in summary
    assert len(summary.split("\n")) >= 2


def test_structured_crm_intelligence_generation():
    """Verify structured intelligence extraction from conversation history."""
    mem = MultiLevelMemoryManager()
    mem.episodic.background = "IT professional seeking GenAI upskilling"
    mem.episodic.preferred_course = "Generative AI Program"
    mem.short_term.add_turn("user", "I want to learn LangChain and RAG architectures.")
    mem.short_term.add_turn("assistant", "Our Generative AI track covers LLMs, Prompt Engineering, and RAG.")
    mem.short_term.add_turn("user", "Please arrange a callback.")

    intel = mem.generate_structured_crm_intelligence()
    assert "lead_profile" in intel
    assert "programs_discussed" in intel
    assert "Generative AI" in intel["programs_discussed"][0]
    assert "recommended_action" in intel
    assert "callback" in intel["latest_message"].lower() or "arrange" in intel["latest_message"].lower()


def test_consultation_handler_formatting_and_validator():
    """Verify formatted notification conforms to WhatsApp layout and passes validator."""
    class MockLead:
        id = 101
        name = "Deepak Raj"
        phone = "+919876543210"
        email = "deepak@example.com"
        memory_v2 = {
            "episodic": {
                "preferred_course": "Data Analytics",
                "background": "Mechanical Engineer, 3 yrs experience"
            }
        }

    lead = MockLead()
    summary = (
        "• Candidate evaluating career transition from mechanical to data analytics.\n"
        "• Discussed Python, SQL, and Power BI weekend classes.\n"
        "• Requested consultation to review syllabus and fee structure."
    )

    formatted = ConsultationHandler.format_notification(
        lead=lead,
        summary=summary,
        state="CONSULTATION",
        detected_intent="SUPPORT.consultation",
        latest_message="Schedule a call with your counselor",
        correlation_id="req_test_crm_123"
    )

    assert "HOT LEAD / CONSULTATION REQUEST" in formatted
    assert "Deepak Raj" in formatted
    assert "+919876543210" in formatted
    assert "req_test_crm_123" in formatted

    # Validate with CRMSummaryValidator
    val_res = CRMSummaryValidator.validate_notification_text(formatted)
    assert val_res.is_valid is True
    assert val_res.has_repetitive_filler is False
    assert val_res.has_lead_info is True
    assert val_res.has_recommended_action is True


def test_crm_summary_validator_rejects_filler():
    """Verify validator flags notifications containing repeated filler text."""
    bad_notification = """📌 *HOT LEAD / CONSULTATION REQUEST*
━━━━━━━━━━━━━━━━━━━━
👤 *Lead Name:* Test
📱 *Phone:* +919999999999
🧠 *Conversation Summary:*
No additional details provided.
No additional details provided.
💡 *Recommended Action:* Follow up.
"""
    val_res = CRMSummaryValidator.validate_notification_text(bad_notification)
    assert val_res.is_valid is False
    assert val_res.has_repetitive_filler is True
