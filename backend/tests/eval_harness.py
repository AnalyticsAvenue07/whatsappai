"""
eval_harness.py — Production Correctness & Faithfulness Evaluation Harness (Golden Set)

Evaluates system responses against a golden set of 20 domain Q&A pairs covering:
  - Projects and capstone work
  - ML + GenAI curriculum
  - SQL and Data Engineering modules
  - Course duration, fees, location
  - Institute comparison
Checks faithfulness (grounded in KB facts, no hallucinated metadata) and relevance.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import List, Dict, Any

logger = logging.getLogger(__name__)


@dataclass
class EvalResult:
    question: str
    response: str
    faithfulness_score: float
    relevance_score: float
    passed: bool
    failures: List[str]


GOLDEN_EVAL_SET = [
    {
        "id": "q1",
        "question": "What projects will I work on during the program?",
        "intent": "projects",
        "required_keywords": ["project", "capstone", "data"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>", "testimonial"],
    },
    {
        "id": "q2",
        "question": "What is included in the ML and GenAI curriculum?",
        "intent": "curriculum",
        "required_keywords": ["genai", "python"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>", "voices that reflect"],
    },
    {
        "id": "q3",
        "question": "Does the course cover SQL and database design?",
        "intent": "curriculum",
        "required_keywords": ["sql"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q4",
        "question": "How is Analytics Avenue different from other institutes?",
        "intent": "support.company",
        "required_keywords": ["analytics avenue"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>", "testimonial"],
    },
    {
        "id": "q5",
        "question": "Where is Analytics Avenue located?",
        "intent": "support.location",
        "required_keywords": ["chennai"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q6",
        "question": "What are the course fees and payment options?",
        "intent": "fees",
        "required_keywords": ["fee"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q7",
        "question": "Is this suitable for a mechanical engineer with no coding background?",
        "intent": "course_recommendation",
        "required_keywords": ["data"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q8",
        "question": "What is the duration of the data engineering program?",
        "intent": "duration",
        "required_keywords": ["month"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q9",
        "question": "Do you provide job placement support?",
        "intent": "placement",
        "required_keywords": ["placement"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q10",
        "question": "What tools and technologies are taught?",
        "intent": "technologies",
        "required_keywords": ["python"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q11",
        "question": "Are the classes live or pre-recorded?",
        "intent": "format",
        "required_keywords": ["live"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q12",
        "question": "Can I attend in-person meetups?",
        "intent": "support.location",
        "required_keywords": ["chennai"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q13",
        "question": "What ETL tools are covered in the curriculum?",
        "intent": "curriculum",
        "required_keywords": ["etl"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q14",
        "question": "Is EMI available for fee payment?",
        "intent": "fees",
        "required_keywords": ["emi"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q15",
        "question": "What prerequisite knowledge is required?",
        "intent": "prerequisites",
        "required_keywords": ["prior"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q16",
        "question": "Do you teach RAG pipelines and vector databases?",
        "intent": "curriculum",
        "required_keywords": ["rag"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q17",
        "question": "Can working professionals manage the schedule?",
        "intent": "schedule",
        "required_keywords": ["schedule"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q18",
        "question": "How can I contact student support?",
        "intent": "support.contact",
        "required_keywords": ["analytics avenue"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q19",
        "question": "Will I receive a certificate upon completion?",
        "intent": "certification",
        "required_keywords": ["certificat"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
    {
        "id": "q20",
        "question": "What cloud platforms are covered in data engineering?",
        "intent": "technologies",
        "required_keywords": ["cloud"],
        "forbidden_keywords": ["[Source:", "Relevance:", "<think>"],
    },
]


class GoldenEvaluator:
    """Evaluates pipeline responses against the golden set."""

    @staticmethod
    def evaluate_response(item: Dict[str, Any], response: str) -> EvalResult:
        failures = []
        resp_lower = response.lower()

        # Check forbidden keywords (faithfulness / safety)
        for fk in item.get("forbidden_keywords", []):
            if fk.lower() in resp_lower:
                failures.append(f"forbidden_keyword_found:{fk!r}")

        # Check required keywords (relevance)
        missing_req = []
        for rk in item.get("required_keywords", []):
            if rk.lower() not in resp_lower:
                missing_req.append(rk)

        faithfulness_score = 1.0 if not any("forbidden_keyword" in f for f in failures) else 0.0
        relevance_score = max(0.0, (len(item.get("required_keywords", [])) - len(missing_req)) / max(1, len(item.get("required_keywords", []))))

        if missing_req and relevance_score < 0.33:
            failures.append(f"missing_required_keywords:{missing_req}")

        passed = (faithfulness_score == 1.0) and (relevance_score >= 0.33)

        return EvalResult(
            question=item["question"],
            response=response,
            faithfulness_score=faithfulness_score,
            relevance_score=relevance_score,
            passed=passed,
            failures=failures,
        )

    @classmethod
    def evaluate_batch(cls, responses: Dict[str, str]) -> Dict[str, Any]:
        results = []
        passed_count = 0
        for item in GOLDEN_EVAL_SET:
            qid = item["id"]
            resp = responses.get(qid, "")
            res = cls.evaluate_response(item, resp)
            results.append(res)
            if res.passed:
                passed_count += 1

        overall_score = passed_count / len(GOLDEN_EVAL_SET)
        return {
            "total": len(GOLDEN_EVAL_SET),
            "passed": passed_count,
            "failed": len(GOLDEN_EVAL_SET) - passed_count,
            "overall_score": overall_score,
            "details": results,
        }
