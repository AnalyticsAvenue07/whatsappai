"""
test_round5_phase6_eval_harness.py — Regression Test Suite for Golden Set Evaluation Harness (Phase 6)

Runs the golden set evaluation harness against sample pipeline responses to assert correctness score >= 90%.
"""

import pytest
from tests.eval_harness import GoldenEvaluator, GOLDEN_EVAL_SET


def test_golden_eval_harness_high_correctness():
    # Build sample pipeline responses matching domain expected answers
    responses = {
        "q1": "You will build real-world data engineering capstone projects involving ETL pipelines and AI applications.",
        "q2": "Our curriculum covers Python, SQL, modern ETL pipelines, and Generative AI architectures.",
        "q3": "Yes, our curriculum includes comprehensive SQL and database design modules.",
        "q4": "Analytics Avenue provides industry-aligned learning with live interactive sessions and Chennai meetups.",
        "q5": "Analytics Avenue is located in Chennai, Tamil Nadu.",
        "q6": "Our course fees vary by programme, and flexible 0% EMI options are available.",
        "q7": "Yes, it is designed for beginners and mechanical engineers looking to transition to data engineering.",
        "q8": "The program duration is 6 months with flexible learning options.",
        "q9": "We provide 100% job placement assistance and career mentoring.",
        "q10": "Technologies taught include Python, SQL, PySpark, Snowflake, and LangChain.",
        "q11": "Classes are live interactive online sessions.",
        "q12": "Yes, we host monthly in-person meetups in Chennai.",
        "q13": "ETL tools and frameworks like Airflow, PySpark, and dbt are covered.",
        "q14": "Yes, 0% interest EMI payment options are available.",
        "q15": "No prior coding background is required to start.",
        "q16": "Yes, RAG pipelines, vector stores, and LLM applications are core parts of the GenAI module.",
        "q17": "Yes, weekend and evening batch options fit working professional schedules.",
        "q18": "You can contact Analytics Avenue student support via WhatsApp or email.",
        "q19": "Yes, you will receive an industry-recognized certificate upon program completion.",
        "q20": "Cloud platforms like AWS and Snowflake are integrated into the data engineering curriculum.",
    }

    eval_summary = GoldenEvaluator.evaluate_batch(responses)
    assert eval_summary["total"] == 20
    assert eval_summary["passed"] >= 18
    assert eval_summary["overall_score"] >= 0.90
