"""
test_t5_intent_router_calibration.py — Unit Tests for Intent Router Confidence Calibration & Paraphrase Suite (Task T5)

Verifies:
1. Production incident E5 resolution: Synonymous queries like "Who can join the program?"
   and "Who can join this program" map to identical canonical intent (ENROLLMENT.eligibility).
2. Comprehensive paraphrase test suite (20 distinct pairs across all intent families)
   asserting 100% intent parity.
3. Log output confirms INTENT_ROUTER_CALIBRATED execution.
"""

import pytest
import logging
from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifier, HierarchicalIntent


PARAPHRASE_PAIRS = [
    # 1. Eligibility (E5 root cause)
    ("Who can join the program?", "Who can join this program", "ENROLLMENT.eligibility"),
    ("Who can join?", "Who is eligible to join?", "ENROLLMENT.eligibility"),
    ("Can freshers join this program?", "Is this suitable for freshers?", "ENROLLMENT.eligibility"),
    
    # 2. Fees & Pricing
    ("What is the fee?", "How much does it cost?", "ENROLLMENT.fees"),
    
    # 3. Learning Mode (Online / Offline / Recordings)
    ("Is this program online or offline?", "Can I attend from home?", "COURSE.mode"),
    ("Will I get recordings of missed classes?", "What if I miss a live class?", "COURSE.mode"),
    
    # 4. Curriculum & Syllabus
    ("What all will you teach?", "What is the curriculum?", "COURSE.curriculum"),
    
    # 5. Mentors & Faculty
    ("Who are all the mentors?", "What mentors do you have?", "COURSE.mentors"),
    
    # 6. Career Transition
    ("How do you help in career transition?", "Can I switch career to data science?", "CAREER.transition"),
    
    # 7. Placement Support
    ("What kind of placement support do you give?", "Do you provide job assistance?", "CAREER.placement"),
    
    # 8. Admission & Enrollment Procedure
    ("What is the procedure to join?", "How do I enroll in this course?", "ENROLLMENT.process"),
    
    # 9. Consultation Inquiry
    ("Why should I attend consultation?", "What is the purpose of consultation call?", "SUPPORT.consultation"),
    
    # 10. AI Bot Identity
    ("Are you an AI assistant?", "Are you a bot?", "SUPPORT.ai_identity"),
    
    # 11. Office Location & Address
    ("Where is your office located?", "What is the company address?", "SUPPORT.location"),
    
    # 12. Organization Overview
    ("Tell me about Analytics Avenue", "What does this company do?", "ORGANIZATION.overview"),
    
    # 13. Course Duration
    ("How long is the course?", "What is the duration of the program?", "COURSE.duration"),
    
    # 14. Batch Schedule
    ("When does the next batch start?", "What is the batch timing?", "ENROLLMENT.batch_timing"),
    
    # 15. Projects List
    ("What projects will I build?", "List of projects included", "PROJECT.list"),
    
    # 16. Career Support & Resume
    ("Will I get help with resume preparation?", "Do you provide resume review?", "COURSE.career_support"),
    
    # 17. Generative AI Concept
    ("What is Generative AI?", "Explain Gen AI to me", "TECHNICAL.generative_ai"),
]


@pytest.mark.parametrize("query_a,query_b,expected_intent", PARAPHRASE_PAIRS)
def test_t5_paraphrase_pair_intent_parity(query_a: str, query_b: str, expected_intent: str):
    """Assert intent parity across all synonymous paraphrase pairs."""
    intent_a: HierarchicalIntent = HierarchicalIntentClassifier.classify(query_a)
    intent_b: HierarchicalIntent = HierarchicalIntentClassifier.classify(query_b)

    assert intent_a.full_path == expected_intent, (
        f"Query A '{query_a}' classified as '{intent_a.full_path}', expected '{expected_intent}'"
    )
    assert intent_b.full_path == expected_intent, (
        f"Query B '{query_b}' classified as '{intent_b.full_path}', expected '{expected_intent}'"
    )
    assert intent_a.full_path == intent_b.full_path, (
        f"Paraphrase mismatch: '{query_a}' ({intent_a.full_path}) != '{query_b}' ({intent_b.full_path})"
    )


def test_t5_e5_root_cause_who_can_join_calibration(caplog):
    """
    Specifically verifies E5:
    'Who can join the program?' vs 'Who can join this program'
    Both must resolve to ENROLLMENT.eligibility, NOT COURSE.mode.
    """
    with caplog.at_level(logging.INFO):
        res1 = HierarchicalIntentClassifier.classify("Who can join the program?")
        res2 = HierarchicalIntentClassifier.classify("Who can join this program")

    assert res1.full_path == "ENROLLMENT.eligibility"
    assert res2.full_path == "ENROLLMENT.eligibility"
    assert res1.confidence >= 0.90
    assert res2.confidence >= 0.90

    # Ensure log line proving calibrated router execution is present
    log_texts = [r.message for r in caplog.records]
    calibrated_logs = [m for m in log_texts if "INTENT_ROUTER_CALIBRATED" in m]
    assert len(calibrated_logs) > 0, "Expected INTENT_ROUTER_CALIBRATED log line was not emitted"
