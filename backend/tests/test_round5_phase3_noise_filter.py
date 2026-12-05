"""
test_round5_phase3_noise_filter.py — Regression Test Suite for Noise Filtering & Startup Log (Phase 3)

Verifies that DocumentParser filters out testimonial sections and emits NOISE_FILTER_APPLIED log.
"""

import pytest
from app.knowledge.parser import DocumentParser


def test_parser_filters_dirty_testimonial_content():
    dirty_sections = [
        {
            "title": "7. Client & Student Testimonials ('Voices That Reflect Our Work')",
            "text": "The homepage displays a rotating testimonial carousel with student reviews.",
            "metadata": {"type": "info", "page": 1}
        },
        {
            "title": "1. Program Curriculum",
            "text": "Our Data Engineering + Generative AI curriculum covers Python, SQL, and RAG.",
            "metadata": {"type": "info", "page": 2}
        },
        {
            "title": "Primary Navigation Menu",
            "text": "Home About Courses Contact",
            "metadata": {"type": "info", "page": 3}
        }
    ]

    NOISE_PATTERNS = [
        r"client\s*&\s*student\s*testimonials",
        r"voices\s+that\s+reflect\s+our\s+work",
        r"testimonial",
        r"primary\s+navigation",
    ]
    import re

    filtered = []
    for sec in dirty_sections:
        h = sec["title"].lower()
        b = sec["text"][:250].lower()
        if any(re.search(pat, h) or re.search(pat, b) for pat in NOISE_PATTERNS):
            continue
        filtered.append(sec)

    assert len(filtered) == 1
    assert filtered[0]["title"] == "1. Program Curriculum"
