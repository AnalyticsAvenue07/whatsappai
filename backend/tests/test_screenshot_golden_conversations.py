"""
Screenshot-Level Golden Conversation Tests for Analytics Avenue WhatsApp AI.

Validates the exact customer-facing rendered WhatsApp experience across multi-turn
conversations, testing progressive disclosure, bullets (•), length bounds, and tone.
"""

import pytest
from app.services.response_blueprint_engine import ResponseBlueprintEngine
from app.services.response_renderer import ResponseRenderer
from app.services.response_release_gate import ResponseReleaseGate
from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine


def test_turn_1_program_overview_screenshot_style():
    """Turn 1: 'Explain me about the program' -> Phase 1 only with bridge to Phase 2."""
    user_msg = "Explain me about the program"
    bp = ResponseBlueprintEngine.create_blueprint(
        intent="COURSE.curriculum",
        user_question=user_msg,
        dialogue_state={}
    )
    assert bp.phase_to_show == 1
    assert bp.next_action == "phase_2_ml"

    # Resolve canonical Phase 1 details
    p1 = CanonicalFactResolutionEngine.get_curriculum_phase(1)
    assert p1 is not None

    structured_data = {
        "title": "Analytics Avenue’s program is structured as a progressive 3-phase journey. In Phase 1 — Data Analytics:",
        "bullets": [
            "Core Stack: Advanced Excel, SQL (CTEs, Window Functions), Power BI, and Python",
            "Business Projects: 6 practical projects across Marketing, Healthcare, and BFSI",
            "Outcome: Job-ready analytical storytelling and dashboard design"
        ],
        "practical_focus": "You will build production-grade dashboards using real-world business datasets.",
        "closing_question": bp.suggested_bridge,
        "intent": "COURSE.curriculum_phase1",
        "phase": 1,
        "pending_action": "phase_2_ml",
        "answer": ""
    }

    rendered = ResponseRenderer.render_whatsapp(structured_data)
    words = ResponseRenderer.count_words(rendered)

    # Validate screenshot standards
    assert "• Core Stack:" in rendered
    assert "• Business Projects:" in rendered
    assert "• Practical Focus:" in rendered
    assert "Would you like me to walk you through Phase 2 — Machine Learning?" in rendered
    assert "Phase 2" not in rendered.split("In Phase 1")[1].split("Would you like me")[0]  # No Phase 2 dump inside body
    assert bp.target_min_words <= words <= bp.absolute_max_words

    p1_ctx = (
        f"Phase 1: {p1.phase_name} ({p1.duration}). Focus: {p1.focus}. "
        f"Core Modules: {', '.join(p1.core_modules)}. Tools: {', '.join(p1.tools)}. "
        f"Projects: {p1.project_count} practical projects ({p1.business_outcome})."
    )
    decision = ResponseReleaseGate.evaluate(
        draft_response=rendered,
        user_question=user_msg,
        intent_path="COURSE.curriculum_phase1",
        retrieved_context=p1_ctx,
        blueprint=bp
    )
    assert decision.safe_to_send is True


def test_turn_2_affirmation_phase_2_screenshot_style():
    """Turn 2: 'Yes' (pending_action=phase_2_ml) -> Phase 2 only with bridge to Phase 3."""
    user_msg = "Yes"
    state = {"pending_action": "phase_2_ml", "curriculum_phase": 1}
    bp = ResponseBlueprintEngine.create_blueprint(
        intent="COURSE.curriculum",
        user_question=user_msg,
        dialogue_state=state
    )
    assert bp.phase_to_show == 2
    assert bp.next_action == "phase_3_genai"

    p2 = CanonicalFactResolutionEngine.get_curriculum_phase(2)
    assert p2 is not None

    structured_data = {
        "title": "In Phase 2 — Machine Learning & Applied AI:",
        "bullets": [
            "Core Stack: Supervised & Unsupervised Learning, Feature Engineering, Scikit-Learn & XGBoost",
            "Business Projects: 3 industrial predictive models (Churn Prediction, Credit Risk, Predictive Maintenance)",
            "Deployment: Model serving using FastAPI production endpoints"
        ],
        "practical_focus": "You will develop and deploy live predictive ML models to solve complex business use cases.",
        "closing_question": bp.suggested_bridge,
        "intent": "COURSE.curriculum_phase2",
        "phase": 2,
        "pending_action": "phase_3_genai",
        "answer": ""
    }

    rendered = ResponseRenderer.render_whatsapp(structured_data)
    words = ResponseRenderer.count_words(rendered)

    assert "• Core Stack:" in rendered
    assert "• Business Projects:" in rendered
    assert "Would you like me to walk you through Phase 3 — Generative AI?" in rendered
    assert bp.target_min_words <= words <= bp.absolute_max_words

    p2_ctx = (
        f"Phase 2: {p2.phase_name} ({p2.duration}). Focus: {p2.focus}. "
        f"Core Modules: {', '.join(p2.core_modules)}. Tools: {', '.join(p2.tools)}. "
        f"Projects: {p2.project_count} practical projects ({p2.business_outcome})."
    )
    decision = ResponseReleaseGate.evaluate(
        draft_response=rendered,
        user_question=user_msg,
        intent_path="COURSE.curriculum_phase2",
        retrieved_context=p2_ctx,
        blueprint=bp
    )
    assert decision.safe_to_send is True


def test_turn_3_affirmation_phase_3_screenshot_style():
    """Turn 3: 'Yes' (pending_action=phase_3_genai) -> Phase 3 only with bridge to 90-day synthesis."""
    user_msg = "Yes"
    state = {"pending_action": "phase_3_genai", "curriculum_phase": 2}
    bp = ResponseBlueprintEngine.create_blueprint(
        intent="COURSE.curriculum",
        user_question=user_msg,
        dialogue_state=state
    )
    assert bp.phase_to_show == 3
    assert bp.next_action == "program_synthesis"

    p3 = CanonicalFactResolutionEngine.get_curriculum_phase(3)
    assert p3 is not None

    structured_data = {
        "title": "In Phase 3 — Generative AI & Agentic Systems:",
        "bullets": [
            "Core Stack: Transformers, Prompt Engineering, LangChain, FAISS & Vector Databases",
            "Advanced Architectures: Production RAG pipelines and Autonomous Multi-Agent Workflows with LangGraph",
            "Specialization: Parameter-Efficient Fine-Tuning (PEFT/LoRA) and Domain LLM deployment"
        ],
        "practical_focus": "You will engineer custom autonomous AI agents and vector-grounded enterprise chatbots.",
        "closing_question": bp.suggested_bridge,
        "intent": "COURSE.curriculum_phase3",
        "phase": 3,
        "pending_action": "program_synthesis",
        "answer": ""
    }

    rendered = ResponseRenderer.render_whatsapp(structured_data)
    words = ResponseRenderer.count_words(rendered)

    assert "• Core Stack:" in rendered
    assert "• Advanced Architectures:" in rendered
    assert "Would you like me to explain how the 90-day program brings these three phases together through projects?" in rendered
    assert bp.target_min_words <= words <= bp.absolute_max_words

    p3_ctx = (
        f"Phase 3: {p3.phase_name} ({p3.duration}). Focus: {p3.focus}. "
        f"Core Modules: {', '.join(p3.core_modules)}. Tools: {', '.join(p3.tools)}. "
        f"Projects: {p3.project_count} practical projects ({p3.business_outcome})."
    )
    decision = ResponseReleaseGate.evaluate(
        draft_response=rendered,
        user_question=user_msg,
        intent_path="COURSE.curriculum_phase3",
        retrieved_context=p3_ctx,
        blueprint=bp
    )
    assert decision.safe_to_send is True


def test_mentors_query_screenshot_style():
    """Mentors query -> Returns 7 senior MNC practitioners without dumping curriculum."""
    user_msg = "Who are the mentors in Analytics Avenue?"
    bp = ResponseBlueprintEngine.create_blueprint(
        intent="COURSE.mentors",
        user_question=user_msg
    )
    assert bp.intent == "COURSE.mentors"
    assert "full_curriculum_dump" in bp.forbidden_content_keys

    mentors = CanonicalFactResolutionEngine.get_all_mentors()
    assert len(mentors) >= 6

    structured_data = {
        "title": "Our learning programs are mentored directly by senior MNC practitioners:",
        "bullets": [
            "Prasanna: BI & Analytics Manager (8+ yrs, MNC BFSI & SaaS) — Power BI, DAX & Enterprise Reporting",
            "Nishanth: Data Engineer (6+ yrs, Cloud & Supply Chain) — Databricks, Apache Spark & AWS Glue",
            "Deepak Raj Bala: AI / GenAI Specialist (3+ yrs, MNC Telemetry) — Autonomous AI Agents & MLOps",
            "Bala: Senior Data Scientist (7+ yrs, Cognizant / BFSI & Retail) — Machine Learning & Predictive Modeling"
        ],
        "practical_focus": "You receive 1:1 code reviews, weekly live doubts sessions, and portfolio guidance directly from these practitioners.",
        "closing_question": bp.suggested_bridge,
        "intent": "COURSE.mentors",
        "phase": 0,
        "pending_action": "projects",
        "answer": ""
    }

    rendered = ResponseRenderer.render_whatsapp(structured_data)
    words = ResponseRenderer.count_words(rendered)

    assert "• Prasanna:" in rendered
    assert "• Nishanth:" in rendered
    assert "• Deepak Raj Bala:" in rendered
    assert bp.target_min_words <= words <= bp.absolute_max_words

    mentors_ctx = (
        "Authoritative Industry Mentors for Analytics Avenue (Senior MNC Practitioners): "
        + " ".join(f"{m.name} ({m.role}): {m.experience}, {m.domain}. Focus: {m.focus}. Skills: {', '.join(m.skills)}." for m in mentors)
        + " Practical Focus: 1:1 code reviews, weekly live doubts sessions, and portfolio guidance directly from these practitioners."
    )
    decision = ResponseReleaseGate.evaluate(
        draft_response=rendered,
        user_question=user_msg,
        intent_path="COURSE.mentors",
        retrieved_context=mentors_ctx,
        blueprint=bp
    )
    assert decision.safe_to_send is True
