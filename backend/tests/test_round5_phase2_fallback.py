"""
test_round5_phase2_fallback.py — Regression Test Suite for Fallback & Metadata Stripping (Phase 2)

Verifies that get_safe_fallback and ContextBuilder strip internal [Source: ...] brackets,
avoid raw chunk pastes, cut at complete sentences, and omit raw metadata.
"""

import pytest
from app.services.customer_response_validator import CustomerResponseValidator
from app.knowledge.context_builder import ContextBuilder


def test_fallback_strips_source_brackets():
    rag_context = (
        "[Source: Analytics_Avenue_Website_Knowledge_Base.pdf | Collection: organization | Relevance: 0.80]\n"
        "7. Client & Student Testimonials ('Voices That Reflect Our Work') The homepage displays a rotating testimonial carousel... "
        "Analytics Avenue provides live interactive online programmes with monthly in-person meetups in Chennai."
    )
    fallback = CustomerResponseValidator.get_safe_fallback(
        intent_path="support.company",
        user_question="where are you located?",
        retrieval_context=rag_context
    )
    assert "[Source:" not in fallback
    assert "[Collection:" not in fallback
    assert "[Relevance:" not in fallback
    assert "7. Client & Student Testimonials" not in fallback
    assert "Analytics Avenue" in fallback


def test_context_builder_strip_metadata_headers():
    ctx = "[Source: doc1.pdf | Collection: org | Relevance: 0.95]\nHere is the course info.\n---\n[Source: doc2.pdf | Collection: org | Relevance: 0.85]\nMore info."
    cleaned = ContextBuilder.strip_metadata_headers(ctx)
    assert "[Source:" not in cleaned
    assert "Relevance:" not in cleaned
    assert "Here is the course info." in cleaned
    assert "More info." in cleaned
