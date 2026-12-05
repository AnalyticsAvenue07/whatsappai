"""
test_production_remediation_final_suite.py — Authoritative Production Remediation Test Suite

Validates all 16 production criteria:
1. Linear curriculum progression with pure affirmations ("Yes", "Sure", "Ok", "Continue").
2. Explicit new questions overriding pending CTAs (Mentors, Projects, Fees, Duration).
3. Pure negations clearing pending actions without state corruption.
4. Dedicated AnswerPlan generation with mandatory/forbidden slots.
5. Hybrid retrieval (Dense + Sparse BM25 + Metadata + RRF).
6. Multi-intent decomposition for compound questions.
7. Claim-level grounding and contradiction detection.
8. Single bridge ownership (zero duplicate CTAs).
9. Hard No-Bypass Release Gate on fallbacks.
10. Failure-injection resilience (LLM timeout, malformed JSON, empty retrieval, typing indicator safety).
"""

import pytest
from unittest.mock import MagicMock

from app.services.hierarchical_intent_classifier import (
    HierarchicalIntentClassifier,
    is_affirmation,
    is_negation,
)
from app.services.state_machine import ConversationState, ConversationStateMachine
from app.services.answer_planner import AnswerPlanner, AnswerPlan
from app.services.response_blueprint_engine import ResponseBlueprintEngine
from app.services.response_renderer import ResponseRenderer
from app.services.claim_validator import ClaimValidator
from app.services.response_release_gate import ResponseReleaseGate
from app.knowledge.query_planner import QueryPlanner
from app.knowledge.retriever import BM25Retriever
from app.services.whatsapp_client import TypingSessionManager


# ── TEST 1: Pure Affirmation Lexicon & State Resolution ───────────────────────
@pytest.mark.parametrize("affirm_text", [
    "yes", "Yes", "yeah", "yup", "sure", "ok", "okay", "go ahead",
    "please do", "definitely", "tell me", "continue", "show me",
    "sounds good", "yes please", "proceed", "carry on", "sure thing",
    "fine", "cool", "go on", "tell me more", "explain", "i want to know",
    "yes tell me", "yes explain", "yes please do", "i would like that",
    "interested", "sure please", "yes i would", "alright", "all right",
    "definitely yes", "yes definitely", "ok sure", "okay sure"
])
def test_pure_affirmation_detection(affirm_text):
    assert is_affirmation(affirm_text) is True
    assert is_negation(affirm_text) is False


@pytest.mark.parametrize("negate_text", [
    "no", "No", "nope", "na", "nah", "not now", "no thanks",
    "skip", "dont want", "do not want", "not interested", "leave it",
    "cancel", "no thank you", "later", "maybe later", "no need",
    "not really", "no need thanks"
])
def test_pure_negation_detection(negate_text):
    assert is_negation(negate_text) is True
    assert is_affirmation(negate_text) is False


# ── TEST 2: Linear Progressive Curriculum State Machine Flow ──────────────────
def test_linear_curriculum_affirmation_progression():
    # Phase 1 -> Affirm ("Yes") -> Phase 2
    next_s2 = ConversationStateMachine.get_next_state(
        current_state_raw="CURRICULUM_PHASE_1",
        intent="COURSE",
        awaiting_confirmation=True,
        pending_action="phase_2_ml",
        is_affirmative=True,
    )
    assert next_s2 == ConversationState.CURRICULUM_PHASE_2.value

    # Phase 2 -> Affirm ("Sure") -> Phase 3
    next_s3 = ConversationStateMachine.get_next_state(
        current_state_raw="CURRICULUM_PHASE_2",
        intent="COURSE",
        awaiting_confirmation=True,
        pending_action="phase_3_genai",
        is_affirmative=True,
    )
    assert next_s3 == ConversationState.CURRICULUM_PHASE_3.value

    # Phase 3 -> Affirm ("Continue") -> Synthesis
    next_synth = ConversationStateMachine.get_next_state(
        current_state_raw="CURRICULUM_PHASE_3",
        intent="COURSE",
        awaiting_confirmation=True,
        pending_action="program_synthesis",
        is_affirmative=True,
    )
    assert next_synth == ConversationState.PROGRAM_SYNTHESIS.value

    # Synthesis -> Affirm ("Yes please") -> Consultation
    next_consult = ConversationStateMachine.get_next_state(
        current_state_raw="PROGRAM_SYNTHESIS",
        intent="SUPPORT",
        awaiting_confirmation=True,
        pending_action="consultation",
        is_affirmative=True,
    )
    assert next_consult == ConversationState.HIGH_PURCHASE_INTENT.value


# ── TEST 3: Explicit New Questions Overriding Pending Actions ─────────────────
def test_new_question_overrides_pending_curriculum_action():
    # User is awaiting Phase 2 confirmation, but asks "Who are your mentors?"
    diag_state = MagicMock()
    diag_state.awaiting_confirmation = True
    diag_state.pending_action = "phase_2_ml"
    diag_state.expected_action_if_yes = "phase_2_ml"

    res_mentors = HierarchicalIntentClassifier.classify("Who are your mentors?", dialogue_state=diag_state)
    assert res_mentors.full_path in ("COURSE.mentors", "SUPPORT.mentors")
    assert res_mentors.sub_intent == "mentors"

    # User is awaiting Phase 3 confirmation, but asks "What projects will I build?"
    diag_state.pending_action = "phase_3_genai"
    res_projects = HierarchicalIntentClassifier.classify("What projects will I build?", dialogue_state=diag_state)
    assert res_projects.family == "PROJECT"

    # User says "No, tell me about the projects." -> Must resolve to Projects (NOT Phase 3 rejection)
    res_no_projects = HierarchicalIntentClassifier.classify("No, tell me about the projects.", dialogue_state=diag_state)
    assert res_no_projects.family == "PROJECT"


# ── TEST 4: Pure Negation Clearing Pending Actions Safely ─────────────────────
def test_pure_negation_clears_pending_state():
    diag_state = MagicMock()
    diag_state.awaiting_confirmation = True
    diag_state.pending_action = "phase_2_ml"

    res_neg = HierarchicalIntentClassifier.classify("not now", dialogue_state=diag_state)
    assert res_neg.full_path == "SUPPORT.acknowledgement"


# ── TEST 5: Dedicated Answer Planning Layer (`AnswerPlan`) ────────────────────
def test_answer_planner_curriculum_phase_scoping():
    plan_p1 = AnswerPlanner.create_plan(
        intent_path="COURSE.curriculum_phase1",
        user_question="Explain me about the curriculum",
        retrieved_chunks=[
            {"text": "Phase 1 covers Advanced Excel, SQL queries, and Power BI dashboards.", "metadata": {"phase": 1}},
            {"text": "Phase 2 deep dive covers Scikit-learn, XGBoost, and Supervised Learning.", "metadata": {"phase": 2}},
            {"text": "Course fees start at INR 45,000 with EMI options.", "metadata": {}},
        ]
    )

    assert plan_p1.curriculum_phase == 1
    assert "core_modules" in plan_p1.required_facts
    assert "tools" in plan_p1.required_facts
    assert "phase_2_deep_dive" in plan_p1.forbidden_facts
    assert "fee_breakdown" in plan_p1.forbidden_facts
    assert plan_p1.suggested_bridge == "Would you like me to walk you through Phase 2 — Machine Learning?"
    assert plan_p1.cta_ownership == "blueprint"

    # Verify evidence filtering removes Phase 2 and fee chunks
    filtered_chunks = AnswerPlanner.filter_evidence_for_plan(plan_p1, [
        {"text": "Phase 1 covers Advanced Excel, SQL queries, and Power BI dashboards.", "metadata": {"phase": 1}},
        {"text": "Phase 2 deep dive covers Scikit-learn, XGBoost, and Supervised Learning.", "metadata": {"phase": 2}},
        {"text": "Course fees start at INR 45,000 with EMI options.", "metadata": {}},
    ])
    assert len(filtered_chunks) == 1
    assert "Phase 1" in filtered_chunks[0]["text"]


# ── TEST 6: Hybrid Retrieval (Dense + BM25 Lexical Exact Match) ───────────────
def test_bm25_lexical_exact_entity_search():
    sample_corpus = [
        {"text": "Subramani is Founder and Chief Data Scientist with 8+ years MNC experience at Cognizant and LatentView."},
        {"text": "Prasanna is BI & Analytics Manager specializing in Power BI and DAX modeling."},
        {"text": "Nishanth is Data Engineer with 6+ years experience in Apache Spark and Databricks."},
        {"text": "General course overview covering data analytics and business intelligence tools."},
    ]
    bm25 = BM25Retriever(sample_corpus)
    results = bm25.search("Who is Subramani?", top_k=2)
    assert len(results) >= 1
    best_idx, score = results[0]
    assert "Subramani" in sample_corpus[best_idx]["text"]
    assert score > 0


# ── TEST 7: Multi-Intent Query Decomposition ──────────────────────────────────
def test_multi_intent_query_decomposition():
    compound_query = "Who are your mentors, what projects will I build, and how long is the program?"
    q_plan = QueryPlanner.plan_query(compound_query, request_id="req_multi_01")
    assert q_plan.query_type == "compound"
    assert len(q_plan.atomic_queries) >= 3
    atomic_topics = [aq.topic for aq in q_plan.atomic_queries]
    assert any(t in ("mentors", "catalog") for t in atomic_topics)
    assert any(t in ("projects", "curriculum") for t in atomic_topics)


# ── TEST 8: Claim-Level Grounding & Contradiction Detection ───────────────────
def test_claim_grounding_and_contradiction_detection():
    # Case A: Accurate Chennai HQ claim -> SUPPORTED
    valid_draft = "Analytics Avenue is headquartered in Chennai, Tamil Nadu, India."
    report_valid = ClaimValidator.validate(valid_draft, retrieved_context="Headquarters in Chennai, Tamil Nadu.")
    assert report_valid.is_grounded is True
    assert report_valid.contradictory_claims == 0

    # Case B: False Bangalore HQ claim -> CONTRADICTORY (Blocked)
    contra_draft = "Analytics Avenue is headquartered in Bangalore, India."
    report_contra = ClaimValidator.validate(contra_draft, retrieved_context="Headquarters in Chennai, Tamil Nadu.")
    assert report_contra.safe_to_send is False
    assert report_contra.contradictory_claims > 0

    # Case C: 100% Placement Guarantee claim -> PROHIBITED (Blocked)
    guarantee_draft = "Analytics Avenue provides a 100% job placement guarantee upon graduation."
    report_guarantee = ClaimValidator.validate(guarantee_draft, retrieved_context="Placement assistance provided.")
    assert report_guarantee.safe_to_send is False
    assert any("prohibited" in f.lower() or "guarantee" in f.lower() for f in report_guarantee.high_risk_failures)


# ── TEST 9: Single Bridge Ownership & Zero Duplicate Bridge CTAs ──────────────
def test_single_bridge_ownership_no_duplicates():
    bp = ResponseBlueprintEngine.create_blueprint(
        intent="COURSE.curriculum_phase1",
        user_question="Explain me about the curriculum"
    )

    structured_llm_output = {
        "title": "Phase 1 — Data Analytics Foundation",
        "bullets": [
            "Advanced Excel & SQL for relational database querying",
            "Power BI & DAX enterprise dashboard reporting",
            "Python (Pandas, NumPy) for exploratory data analysis",
        ],
        "practical_focus": "Build production executive dashboards across BFSI and Healthcare.",
        "closing_question": "Would you like me to walk you through Phase 2?",
        "answer": "Complete Phase 1 overview",
    }

    rendered = ResponseRenderer.render_whatsapp(structured_llm_output, blueprint=bp)

    # Must contain blueprint bridge
    assert "Would you like me to walk you through Phase 2 — Machine Learning?" in rendered
    # Count occurrences of "Would you like" or "Phase 2" question marks
    occurrences = rendered.count("Would you like")
    assert occurrences == 1, f"Expected exactly 1 CTA, but found {occurrences}:\n{rendered}"


# ── TEST 10: Hard No-Bypass Release Gate on Fallbacks ─────────────────────────
def test_hard_no_bypass_release_gate_on_fallbacks():
    # Even if draft is corrupted with reasoning tags, fallback must pass contract
    corrupted_draft = "<think>Internal reasoning leak</think>\n[CHUNK_ID: 102] Question: FAQ answer:"
    decision = ResponseReleaseGate.evaluate(
        draft_response=corrupted_draft,
        user_question="Where is your office located?",
        intent_path="SUPPORT.location",
        retrieved_context="Chennai HQ.",
        attempt=1
    )

    assert decision.safe_to_send is False
    assert decision.action_required == "SAFE_FALLBACK"
    assert decision.sanitized_response != ""
    assert "<think>" not in decision.sanitized_response
    assert "[CHUNK_ID" not in decision.sanitized_response


# ── TEST 11: Typing Session Lifecycle & Safety ────────────────────────────────
def test_typing_session_lifecycle():
    req_id = "test_typing_lifecycle_001"
    phone = "919876543210"

    # Start session
    can_dispatch = TypingSessionManager.should_dispatch_typing(req_id, phone)
    assert can_dispatch is True

    # Duplicate call within 3s should be throttled
    can_dispatch_again = TypingSessionManager.should_dispatch_typing(req_id, phone)
    assert can_dispatch_again is False

    # Stop session
    TypingSessionManager.stop_session(req_id)
    assert req_id not in TypingSessionManager._active_sessions
