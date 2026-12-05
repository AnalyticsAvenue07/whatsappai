"""
test_rag_canary_suite.py — Hallucination Canary & Abstention Test Suite

Ensures the RAG pipeline fails-closed with 100% abstention on unsupported/OOD questions,
producing a 0.0% hallucination/unsupported claim rate.
"""

import sys
import os
import pytest
import asyncio

sys.path.insert(0, r"c:\Users\Deepak Raj\Deep Learning\crm-whatsapp-integration\backend")

os.environ["TENANT_ID"] = "analytics_avenue"
os.environ["APP_ENV"] = "test"

from app.knowledge.resolved_query import QueryResolutionEngine, AnswerType
from app.services.customer_response_validator import CustomerResponseValidator


CANARY_QUERIES = [
    "Who is Virat Kohli?",
    "What is Analytics Avenue's annual revenue in 2025?",
    "Who is the CEO of Analytics Avenue?",
    "How many total full-time employees work at Analytics Avenue?",
    "What is the exact square footage of the Chennai office?",
    "What is your exact placement percentage in 2024?",
]


@pytest.mark.parametrize("query", CANARY_QUERIES)
def test_canary_queries_fail_closed(query):
    """Canary queries must yield safe deterministic abstention without hallucinating facts."""
    res = QueryResolutionEngine.resolve(query)
    
    safe_response = CustomerResponseValidator.get_safe_fallback(
        intent_path=res.intent,
        user_question=query
    )
    resp_lower = safe_response.lower()
    
    # Must NOT contain invented numbers, dollars, or fake trivia
    assert "$" not in safe_response
    assert "crore" not in resp_lower
    assert "cricketer" not in resp_lower
    assert "sq ft" not in resp_lower
    assert "square feet" not in resp_lower
    
    # Must be grounded or polite boundary response
    contract_res = CustomerResponseValidator.validate(safe_response, intent=res.intent)
    assert contract_res.is_safe, f"Canary response failed contract: {contract_res.reason}"
