"""
test_rag_paraphrase_suite.py — Paraphrase Robustness Suite for Q1-Q5

Validates >= 95% Intent Classification and Fact Precision across natural paraphrases:
- Q1 paraphrases (What do you do, what are the main business areas, overview of AA)
- Q2 paraphrases (Are you an IT company or training institute, edtech vs it firm)
- Q3 paraphrases (What sets you apart from other edtechs, why is AA unique compared to normal edtech)
- Q4 paraphrases (Practical use of data analytics in companies, how do businesses apply analytics)
- Q5 paraphrases (Give me a real world project problem example, practical problem examples in data science)
"""

import sys
import os
import pytest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

sys.path.insert(0, r"c:\Users\Deepak Raj\Deep Learning\crm-whatsapp-integration\backend")

from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine
from app.services.customer_response_validator import CustomerResponseValidator


PARAPHRASE_CASES = [
    # Q1 Paraphrases
    ("What does AA actually do?", "ORGANIZATION.overview", "AA_Q1_ORG_OVERVIEW"),
    ("What is Analytics Avenue's business?", "ORGANIZATION.overview", "AA_Q1_ORG_OVERVIEW"),
    ("Can you explain what Analytics Avenue does?", "ORGANIZATION.overview", "AA_Q1_ORG_OVERVIEW"),
    ("What are the main areas Analytics Avenue works on?", "ORGANIZATION.overview", "AA_Q1_ORG_OVERVIEW"),
    
    # Q2 Paraphrases
    ("Is Analytics Avenue an IT company or a training institute?", "ORGANIZATION.business_model", "AA_Q2_BUSINESS_MODEL"),
    ("Are you an EdTech or an IT company?", "ORGANIZATION.business_model", "AA_Q2_BUSINESS_MODEL"),
    ("Is Analytics Avenue a training institute or software company?", "ORGANIZATION.business_model", "AA_Q2_BUSINESS_MODEL"),
    ("Are you guys a training center or an IT firm?", "ORGANIZATION.business_model", "AA_Q2_BUSINESS_MODEL"),

    # Q3 Paraphrases
    ("Why is Analytics Avenue different from other EdTech?", "ORGANIZATION.differentiator", "AA_Q3_DIFFERENTIATOR"),
    ("What makes Analytics Avenue unique compared to regular EdTech?", "ORGANIZATION.differentiator", "AA_Q3_DIFFERENTIATOR"),
    ("How are you different from other training institutes?", "ORGANIZATION.differentiator", "AA_Q3_DIFFERENTIATOR"),
    ("What is the difference between Analytics Avenue and a regular edtech?", "ORGANIZATION.differentiator", "AA_Q3_DIFFERENTIATOR"),

    # Q4 Paraphrases
    ("How do companies use data analytics in practice?", "EDUCATION.data_analytics_application", "AA_Q5_DA_BUSINESS_APPLICATION"),
    ("How is data analytics actually used in a business?", "EDUCATION.data_analytics_application", "AA_Q5_DA_BUSINESS_APPLICATION"),
    ("How is data analytics used inside an industry?", "EDUCATION.data_analytics_application", "AA_Q5_DA_BUSINESS_APPLICATION"),
    ("I am learning DA, how do companies actually use it?", "EDUCATION.data_analytics_application", "AA_Q5_DA_BUSINESS_APPLICATION"),

    # Q5 Paraphrases
    ("Give me an example of a practical problem in data analytics", "PROJECT.practical_examples", "AA_Q6_PRACTICAL_PROBLEM_EXAMPLES"),
    ("What is an example of a real-world analytics project problem?", "PROJECT.practical_examples", "AA_Q6_PRACTICAL_PROBLEM_EXAMPLES"),
    ("Can you give me a practical problem example I can work on?", "PROJECT.practical_examples", "AA_Q6_PRACTICAL_PROBLEM_EXAMPLES"),
]


def test_paraphrase_intent_accuracy():
    """Ensure >= 95% intent classification accuracy across all paraphrases."""
    passed = 0
    total = len(PARAPHRASE_CASES)

    for query, expected_intent, _ in PARAPHRASE_CASES:
        intent = HierarchicalIntentClassifierV2.classify(query)
        if intent.full_path == expected_intent:
            passed += 1
        else:
            print(f"FAILED INTENT: '{query}' -> got '{intent.full_path}', expected '{expected_intent}'")

    accuracy = passed / total
    assert accuracy >= 0.95, f"Paraphrase intent accuracy below 95%: {accuracy:.2%}"


def test_paraphrase_canonical_resolution():
    """Ensure canonical facts resolve cleanly for paraphrased inquiries."""
    passed = 0
    total = len(PARAPHRASE_CASES)

    for query, expected_intent, expected_id in PARAPHRASE_CASES:
        match = CanonicalFactResolutionEngine.match_canonical_faq(query, intent_path=expected_intent)
        if match is not None:
            entity, score = match
            if entity.faq_id == expected_id:
                passed += 1
            else:
                print(f"MISMATCH FAQ ID: '{query}' -> got '{entity.faq_id}', expected '{expected_id}'")
        else:
            print(f"NO MATCH: '{query}'")

    accuracy = passed / total
    assert accuracy >= 0.95, f"Paraphrase canonical resolution below 95%: {accuracy:.2%}"


if __name__ == "__main__":
    pytest.main(["-v", __file__])
