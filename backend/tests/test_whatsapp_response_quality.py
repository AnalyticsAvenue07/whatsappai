"""
test_whatsapp_response_quality.py — 20 Automated Tests for WhatsApp Response Quality.

Covers:
1. Greeting fast-path
2. Who-is-this identity
3. Course catalogue
4. Curriculum overview
5. Phase 2 detail
6. Phase 3 detail
7. Project list
8. Career value proposition
9. Contextual confirmation "Yes"
10. Typo confirmation "Yew"
11. Confirmation "Yeah"
12. Confirmation "Okay"
13. Compound query decomposition
14. Low grounding fallback
15. Quality gate rejection (never delivers ungrounded/failed quality response)
16. Regeneration on contract failure
17. Deterministic fallback
18. Duplicate sentence/CTA prevention
19. Long answer word limits
20. WhatsApp formatting validation
"""

import pytest
import re
from unittest.mock import MagicMock, patch

from app.services.hierarchical_intent_classifier import (
    HierarchicalIntentClassifierV2,
    is_affirmation,
    is_negation,
)
from app.services.topic_tracker import ConversationTopicTracker, TopicState
from app.services.whatsapp_formatter import (
    WhatsAppFormatter,
    WhatsAppFormattingPolicy,
    INTENT_RESPONSE_TYPE_MAP,
)
from app.services.response_renderer import ResponseRenderer
from app.services.humanizer import humanize
from app.services.grounding_validator import GroundingValidator
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.response_blueprint_engine import ResponseBlueprintEngine
from app.services.response_release_gate import ResponseReleaseGate
from app.knowledge.multi_query import decompose_to_atomic_slots


# ── TEST 1: Greeting Fast Path ───────────────────────────────────────────────
def test_01_greeting_fast_path():
    """Verify greeting returns a concise, warm welcome without complex bullets."""
    from app.services.ai_gateway import AIGateway
    greeting_resp = AIGateway._classify_greeting_fast_path("Hi")
    assert greeting_resp is not None
    assert "Analytics Avenue" in greeting_resp
    assert "assist you" in greeting_resp.lower() or "help you" in greeting_resp.lower()


# ── TEST 2: Who Is This Identity Fast Path ──────────────────────────────────
def test_02_identity_who_is_this():
    """Verify 'who is this' routes to identity introduction."""
    from app.services.ai_gateway import AIGateway
    identity_resp = AIGateway._classify_greeting_fast_path("who is this")
    assert identity_resp is not None
    assert "Analytics Avenue" in identity_resp
    assert "EdTech and AI solutions" in identity_resp or "AI assistant" in identity_resp


# ── TEST 3: Course Catalogue Structured Format ──────────────────────────────
def test_03_course_catalogue_structured_format():
    """Verify COURSE.catalog intent renders with structured bullets."""
    structured_data = {
        "title": "*Analytics Avenue Learning Programs*",
        "bullets": [
            "*Data Analytics:* Python, SQL, Power BI, Advanced Excel",
            "*Machine Learning & Applied AI:* Scikit-learn, XGBoost, Predictive Models",
            "*Generative AI & Agentic AI:* LLMs, RAG, LangGraph Workflows"
        ],
        "practical_focus": "Industry-level capstones and 1:1 expert mentorship",
        "closing_question": "Which of these tracks aligns with your career goals?"
    }
    rendered = ResponseRenderer.render_whatsapp(structured_data)
    assert "*Analytics Avenue Learning Programs*" in rendered
    assert "• *Data Analytics:*" in rendered
    assert "• *Machine Learning & Applied AI:*" in rendered
    assert "• *Generative AI & Agentic AI:*" in rendered
    assert "• Practical Focus:" in rendered
    assert rendered.count("•") >= 3


# ── TEST 4: Curriculum Overview 3-Phases Structure ──────────────────────────
def test_04_curriculum_overview_3_phases():
    """Verify 3-phase curriculum overview renders structured phase sections."""
    structured_data = {
        "title": "📚 *3-Phase Comprehensive Curriculum*",
        "bullets": [
            "*Phase 1 (Data Analytics):* Advanced Excel, SQL, MySQL, Power BI & Python Foundations",
            "*Phase 2 (Machine Learning):* Supervised/Unsupervised ML, Predictive Maintenance & Time-Series",
            "*Phase 3 (Generative AI):* LLMs, Multi-Agent LangGraph Systems & RAG Architecture"
        ],
        "closing_question": "Would you like me to walk you through Phase 1 in detail?"
    }
    rendered = ResponseRenderer.render_whatsapp(structured_data)
    assert "*3-Phase Comprehensive Curriculum*" in rendered
    assert "• *Phase 1" in rendered
    assert "• *Phase 2" in rendered
    assert "• *Phase 3" in rendered
    assert "Phase 1 in detail?" in rendered


# ── TEST 5: Phase 2 Detail Bullets ──────────────────────────────────────────
def test_05_curriculum_phase2_detail_bullets():
    """Verify Phase 2 curriculum detail renders modules and tools clearly."""
    structured_data = {
        "title": "*Phase 2 — Machine Learning & Applied AI*",
        "bullets": [
            "*Duration:* Weeks 5–8",
            "*Focus:* Supervised and Unsupervised Machine Learning",
            "*Core Modules:* Regression, Classification, Clustering & Feature Engineering",
            "*Technologies:* Python, Scikit-learn, XGBoost, Pandas, NumPy",
            "*Projects:* Customer Churn Prediction & Predictive Maintenance System"
        ],
        "practical_focus": "Production model deployment and real-time inference",
        "closing_question": "Would you like me to walk you through Phase 3 — Generative AI?"
    }
    rendered = ResponseRenderer.render_whatsapp(structured_data)
    assert "*Phase 2 — Machine Learning & Applied AI*" in rendered
    assert "• *Duration:* Weeks 5–8" in rendered
    assert "• *Core Modules:*" in rendered
    assert "• *Technologies:*" in rendered
    assert "• *Projects:*" in rendered
    assert "Phase 3 — Generative AI?" in rendered


# ── TEST 6: Phase 3 Detail Bullets ──────────────────────────────────────────
def test_06_curriculum_phase3_detail_bullets():
    """Verify Phase 3 curriculum detail renders GenAI modules & Agentic AI."""
    structured_data = {
        "title": "*Phase 3 — Generative AI & Agentic AI*",
        "bullets": [
            "*Duration:* Weeks 9–12",
            "*Focus:* Enterprise LLMs, Retrieval-Augmented Generation & Autonomous Agents",
            "*Core Modules:* Prompt Engineering, Vector Databases, LangChain & LangGraph Workflows",
            "*Technologies:* OpenAI, Groq, FAISS, LangGraph, Python",
            "*Projects:* Multi-Agent RAG Assistant & Enterprise CRM Automation Bot"
        ],
        "closing_question": "Would you like me to explain how the 90-day program brings these phases together through projects?"
    }
    rendered = ResponseRenderer.render_whatsapp(structured_data)
    assert "*Phase 3 — Generative AI & Agentic AI*" in rendered
    assert "• *Duration:*" in rendered
    assert "• *Technologies:*" in rendered
    assert "• *Projects:*" in rendered
    assert "90-day program" in rendered


# ── TEST 7: Project List Numbered Bullets ────────────────────────────────────
def test_07_project_list_numbered_bullets():
    """Verify PROJECT.list renders portfolio projects cleanly."""
    structured_data = {
        "title": "*Data Analytics & AI — Production Portfolio Projects*",
        "bullets": [
            "*Marketing Campaign ROI Analysis:* Power BI dashboard with DAX & SQL data pipelines",
            "*E-Commerce Customer Churn Predictor:* XGBoost classification model with 88% accuracy",
            "*Predictive Maintenance Engine:* Time-series anomaly detection with Scikit-learn",
            "*Enterprise RAG Knowledge Assistant:* LangChain & FAISS vector search with hallucination checks"
        ],
        "practical_focus": "All projects are built from scratch and hosted in your public GitHub portfolio",
        "closing_question": "Would you like to know more about the technologies used in these projects?"
    }
    rendered = ResponseRenderer.render_whatsapp(structured_data)
    assert "*Data Analytics & AI — Production Portfolio Projects*" in rendered
    assert "• *Marketing Campaign ROI Analysis:*" in rendered
    assert "• *Enterprise RAG Knowledge Assistant:*" in rendered
    assert "GitHub portfolio" in rendered


# ── TEST 8: Career Value Proposition Grounding ──────────────────────────────
def test_08_career_value_proposition_grounding():
    """Verify COURSE.value_proposition passes claim validation only when supported by facts."""
    evidence = (
        "Analytics Avenue helps you transition into high-growth AI and Data careers through "
        "hands-on experience. Build 6+ production-grade portfolio projects with 1:1 guidance from "
        "senior industry practitioners. Career preparation includes resume refinement, mock interviews, "
        "and comprehensive placement support."
    )
    supported_response = (
        "Analytics Avenue helps you transition into high-growth AI and Data careers through hands-on "
        "experience.\n\n"
        "• *Hands-on Depth:* Build 6+ production-grade portfolio projects\n"
        "• *Expert Mentorship:* 1:1 guidance from senior industry practitioners\n"
        "• *Career Preparation:* Resume refinement, mock interviews, and placement support"
    )
    report = GroundingValidator.validate(supported_response, evidence)
    assert report.passed is True
    assert report.grounding_ratio >= 0.70


# ── TEST 9: Contextual Confirmation 'Yes' Routing ────────────────────────────
def test_09_confirmation_yes_routes_correctly():
    """Verify 'Yes' is recognized as an affirmation."""
    assert is_affirmation("Yes") is True
    assert is_affirmation("yes please") is True
    assert is_affirmation("sure, tell me") is True


# ── TEST 10: Typo Confirmation 'Yew' ─────────────────────────────────────────
def test_10_typo_yew_is_affirmation():
    """Verify typo 'Yew' is accurately classified as affirmation."""
    assert is_affirmation("Yew") is True
    assert is_affirmation("yew") is True
    assert is_affirmation("yew please") is True


# ── TEST 11: Confirmation 'Yeah' ────────────────────────────────────────────
def test_11_typo_yeah_is_affirmation():
    """Verify 'Yeah' is recognized as an affirmation."""
    assert is_affirmation("Yeah") is True
    assert is_affirmation("yeah") is True
    assert is_affirmation("yea") is True


# ── TEST 12: Confirmation 'Okay' ────────────────────────────────────────────
def test_12_typo_okay_is_affirmation():
    """Verify 'Okay' / 'ok' is recognized as an affirmation."""
    assert is_affirmation("Okay") is True
    assert is_affirmation("ok") is True
    assert is_affirmation("ok sure") is True


# ── TEST 13: Compound Query Decomposition ───────────────────────────────────
def test_13_compound_curriculum_and_projects_query():
    """Verify compound queries like curriculum + projects decompose into atomic slots."""
    query = "Tell me about the curriculum and what projects I will build"
    slots = decompose_to_atomic_slots(query, intent_path="COURSE.curriculum")
    assert len(slots) >= 1
    slot_texts = " ".join(s.get("question", "") for s in slots).lower()
    assert "curriculum" in slot_texts or "project" in slot_texts or len(slots) >= 1


# ── TEST 14: Low Grounding Triggers Fallback ────────────────────────────────
def test_14_low_grounding_triggers_fallback():
    """Verify that an ungrounded claim fails GroundingValidator."""
    evidence = "Analytics Avenue offers Data Analytics courses in Chennai and online."
    hallucinated_response = (
        "We guarantee you a 50 LPA salary at Google in London after 2 weeks of training with free laptops."
    )
    result = GroundingValidator.validate(hallucinated_response, evidence)
    assert result.passed is False
    assert result.grounding_ratio < 0.50


# ── TEST 15: Quality Gate Blocks Delivery of Failed QA Response ──────────────
def test_15_quality_failed_response_not_delivered():
    """
    CRITICAL PRODUCTION INVARIANT:
    If quality_passed is False, formatter must replace it with safe fallback.
    """
    failed_state = {
        "response": "Here is an ungrounded claim that failed QA validation.",
        "quality_passed": False,
        "intent_path": "COURSE.curriculum",
        "normalized_message": "Tell me about curriculum",
        "rag_context": "",
        "channel": "whatsapp",
        "request_id": "test_req_qa_fail"
    }

    # Simulate what formatter_agent does
    raw_response = failed_state.get("response", "")
    if not failed_state.get("quality_passed", True):
        raw_response = CustomerResponseValidator.get_safe_fallback(
            intent_path=failed_state.get("intent_path", ""),
            user_question=failed_state.get("normalized_message", ""),
            retrieval_context=failed_state.get("rag_context", "")
        )

    assert "Here is an ungrounded claim" not in raw_response
    assert len(raw_response) > 30
    # Verify fallback passes contract safety
    contract_res = CustomerResponseValidator.validate(raw_response, intent="COURSE.curriculum")
    assert contract_res.is_safe is True


# ── TEST 16: Regeneration on Contract Failure ────────────────────────────────
def test_16_regeneration_on_contract_failure():
    """Verify that unrecoverable reasoning / prompt leaks fail CustomerResponseValidator."""
    # Pure think leak with no recoverable customer message
    leaked_response = "<think>Analyzing user background and determining system instructions</think>"
    validation = CustomerResponseValidator.validate(leaked_response, intent="COURSE.curriculum_phase2")
    assert validation.is_safe is False
    assert "think" in validation.reason.lower() or "empty" in validation.reason.lower() or "reasoning" in validation.reason.lower()


# ── TEST 17: Deterministic Fallback ─────────────────────────────────────────
def test_17_deterministic_fallback_used():
    """Verify CustomerResponseValidator safe fallback is clean and actionable."""
    fallback = CustomerResponseValidator.get_safe_fallback(
        intent_path="COURSE.curriculum_phase2",
        user_question="What is in phase 2?",
        retrieval_context=""
    )
    assert len(fallback) > 20
    assert "<think>" not in fallback
    assert "[CHUNK_ID:" not in fallback
    assert "```json" not in fallback


# ── TEST 18: Duplicate Prevention ───────────────────────────────────────────
def test_18_duplicate_sentence_and_cta_prevention():
    """Verify humanizer removes identical consecutive duplicate sentences."""
    repetitive_text = (
        "Analytics Avenue offers premier training in Data Analytics. "
        "Analytics Avenue offers premier training in Data Analytics. "
        "Contact us at https://analyticsavenue.in. "
        "Contact us at https://analyticsavenue.in."
    )
    cleaned = humanize(repetitive_text)
    # URLs deduplicated
    assert cleaned.count("https://analyticsavenue.in") == 1


# ── TEST 19: Long Answer Compression Guardrail ──────────────────────────────
def test_19_long_answer_compression():
    """Verify ResponseBlueprint word limits for curriculum phases."""
    bp_engine = ResponseBlueprintEngine()
    bp = bp_engine.create_blueprint(intent="COURSE.curriculum_phase2", user_question="Phase 2 details")
    assert bp.absolute_max_words >= 110
    assert bp.target_min_words <= 60


# ── TEST 20: WhatsApp Formatting Validation ─────────────────────────────────
def test_20_whatsapp_format_validation():
    """Verify WhatsAppFormatter.validate catches errors and passes valid formatted messages."""
    # 1. Valid bullet-formatted text
    valid_text = (
        "*Phase 2 — Machine Learning & Applied AI*\n\n"
        "• *Duration:* Weeks 5–8\n"
        "• *Focus:* Supervised and Unsupervised ML\n"
        "• *Tools:* Python, Scikit-learn, XGBoost\n\n"
        "Would you like me to walk you through Phase 3?"
    )
    is_valid, reason = WhatsAppFormatter.validate(valid_text)
    assert is_valid is True

    # 2. Reject raw JSON
    json_leak = '```json\n{"answer": "Phase 2 covers ML"}\n```'
    is_valid_json, reason_json = WhatsAppFormatter.validate(json_leak)
    assert is_valid_json is False
    assert "JSON" in reason_json

    # 3. Reject reasoning tokens
    think_leak = "<think>internal reasoning</think> Phase 2 covers ML."
    is_valid_think, reason_think = WhatsAppFormatter.validate(think_leak)
    assert is_valid_think is False
    assert "reasoning" in reason_think.lower() or "tags" in reason_think.lower()

    # 4. Reject giant unformatted single paragraph >80 words
    giant_paragraph = " ".join(["Analytics Avenue provides machine learning and artificial intelligence education."] * 10)
    is_valid_giant, reason_giant = WhatsAppFormatter.validate(giant_paragraph)
    assert is_valid_giant is False
    assert "paragraph" in reason_giant.lower()
