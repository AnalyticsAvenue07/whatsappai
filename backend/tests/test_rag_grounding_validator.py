# -*- coding: utf-8 -*-
"""
test_rag_grounding_validator.py - Suite 3: RAG Grounding, Atomic Claims & Anti-Extrapolation
"""

import pytest
from app.services.grounding_validator import GroundingValidator
from app.services.answer_validator import AnswerValidator
from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine


class TestRAGGroundingValidator:
    """Suite 3: Grounding, Anti-Hallucination & Canonical Facts Precedence."""

    def test_grounded_answer_passes_validator(self):
        context = (
            "Analytics Avenue is headquartered in Chennai, Tamil Nadu. "
            "We offer a 90-day comprehensive Data Analytics program covering SQL, Python, and Power BI."
        )
        response = "Analytics Avenue is based in Chennai and offers a 90-day Data Analytics program covering SQL, Python, and Power BI."
        res = GroundingValidator.validate(response, context)
        assert res.passed is True
        assert res.grounding_ratio >= 0.70

    def test_unsupported_factual_claim_blocked(self):
        context = "Analytics Avenue is headquartered in Chennai, Tamil Nadu."
        hallucinated_response = "Analytics Avenue has registered office branches in Mumbai, London, and Bangalore."
        res = GroundingValidator.validate(hallucinated_response, context)
        assert res.passed is False or res.grounding_ratio < 0.50

    def test_canonical_location_fact_resolution(self):
        loc = CanonicalFactResolutionEngine.get_canonical_location_profile()
        assert loc["headquarters"]["city"] == "Chennai"
        assert "Nungambakkam" in loc["registered_office"]["address"]
        assert "Live Online" in loc["operating_mode"]["mode"]

    def test_do_not_infer_policy_in_answer_validator(self):
        user_q = "Where are your offices?"
        ai_resp = "Our main headquarters is in Bangalore and Hyderabad."
        val = AnswerValidator.validate(
            user_question=user_q,
            ai_response=ai_resp,
            rag_context="Analytics Avenue headquarters is in Chennai.",
            intent="SUPPORT.location"
        )
        assert val.answers_question is False or val.contradiction_detected is True

    def test_canonical_mentor_subramani_registered(self):
        mentors = CanonicalFactResolutionEngine.get_all_mentors()
        mentor_names = [m.name for m in mentors]
        assert "Subramani" in mentor_names
        subramani = next(m for m in mentors if m.name == "Subramani")
        assert "Chief Data Scientist" in subramani.role or "Founder" in subramani.role
