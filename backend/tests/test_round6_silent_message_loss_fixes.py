"""
test_round6_silent_message_loss_fixes.py — Regression Test Suite for Round 6 Silent Message Loss Fixes

Covers:
  - Phase 1: KMS Readiness scoping, per-collection gating, and failure resilience.
  - Phase 2: Killing raw static template fallback and enforcing strictly <=1 URL domain.
  - Phase 3: Outbound quality-audit failure delivering safe fallback instead of silent drop.
  - Phase 6: Output guardrail synchronous pre-send checks.
"""

import pytest
import asyncio
import re
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.customer_response_validator import CustomerResponseValidator
from app.services.output_guardrail import OutputGuardrail
from app.services.message_handler import _SAFE_FALLBACK
from tests.eval_harness import GoldenEvaluator, GOLDEN_EVAL_SET


def test_rag_fallback_no_static_template_and_single_domain():
    """Phase 2: RAG fallback must never return raw static template and strictly <= 1 domain."""
    raw_template_input = (
        "ANALYTICS AVENUE — AUTHORITATIVE KNOWLEDGE BASE\n"
        "================================================\n"
        "Source   : https://analyticsavenue.in  (June 2026)\n"
        "Company  : Analytics Avenue — AI & Data Solutions + EdTech organisation\n"
        "Website  : https://analyticsavenue.in\n"
        "Consult  : https://pages.razorpay.com/discussion\n"
        "Email    : support@analyticsavenue.in\n"
    )

    fallback = CustomerResponseValidator.get_safe_fallback(
        intent_path="support.company",
        user_question="Where is Analytics Avenue located?",
        retrieval_context=raw_template_input,
    )

    # 1. Must NEVER contain the raw static template header
    assert "ANALYTICS AVENUE — AUTHORITATIVE KNOWLEDGE BASE" not in fallback
    assert "================================================" not in fallback

    # 2. Must NEVER contain multiple distinct URL domains
    urls = re.findall(r"https?://[^\s)\]]+", fallback)
    domains = set()
    for u in urls:
        m = re.search(r"https?://([^/]+)", u)
        if m:
            domains.add(m.group(1).lower())
    assert len(domains) <= 1, f"Found multiple domains in fallback: {domains}"

    # 3. Must be a friendly customer-facing string
    assert len(fallback) > 20
    assert "Analytics Avenue" in fallback


def test_output_guardrail_catches_template_and_multi_domains():
    """Phase 6: OutputGuardrail must reject reasoning tags, citations, static template, and multi-domains."""
    dirty_text = (
        "<think>Let me look up the knowledge base</think>\n"
        "ANALYTICS AVENUE — AUTHORITATIVE KNOWLEDGE BASE\n"
        "[Source: FAQ.pdf | Collection: faq | Relevance: 0.95]\n"
        "Visit our site at https://analyticsavenue.in or book at https://pages.razorpay.com/discussion"
    )

    result = OutputGuardrail.sanitize(
        dirty_text,
        intent_path="support.company",
        user_question="Tell me about Analytics Avenue",
        request_id="test_req_guardrail_001",
    )

    assert result.is_clean is True
    assert result.was_modified is True

    clean_text = result.text
    # Forbidden tokens must not appear
    assert "<think>" not in clean_text
    assert "[Source:" not in clean_text
    assert "[Relevance:" not in clean_text
    assert "ANALYTICS AVENUE — AUTHORITATIVE KNOWLEDGE BASE" not in clean_text

    # Domains must be <= 1
    urls = re.findall(r"https?://[^\s)\]]+", clean_text)
    domains = set()
    for u in urls:
        m = re.search(r"https?://([^/]+)", u)
        if m:
            domains.add(m.group(1).lower())
    assert len(domains) <= 1


def test_safe_fallback_single_domain_constant():
    """Verify default _SAFE_FALLBACK in message_handler has <= 1 domain."""
    urls = re.findall(r"https?://[^\s)\]]+", _SAFE_FALLBACK)
    domains = set()
    for u in urls:
        m = re.search(r"https?://([^/]+)", u)
        if m:
            domains.add(m.group(1).lower())
    assert len(domains) <= 1


def test_outbound_quality_audit_failure_delivers_fallback_instead_of_silent_drop():
    """Phase 3: Outbound queue must deliver safe fallback on audit failure without dropping message."""
    from app.services.outbound_queue import OutboundQueue

    async def _run_test():
        queue = OutboundQueue()
        mock_whatsapp_client = MagicMock()
        mock_whatsapp_client.send_message = AsyncMock(return_value={"status": "sent", "message_id": "test_msg_123"})

        bad_payload = {
            "phone": "919876543210",
            "message": (
                "Check both links: https://analyticsavenue.in and https://pages.razorpay.com/discussion"
            ),
            "lead_id": 999,
        }

        with patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_whatsapp_client):
            # Must not raise unhandled ValueError
            await queue._send_whatsapp(bad_payload, request_id="test_req_outbound_001")

            # Must have called send_message with a sanitized single-domain/link-free fallback message
            assert mock_whatsapp_client.send_message.called
            call_args = mock_whatsapp_client.send_message.call_args[1]
            sent_message = call_args["message"]

            assert sent_message != ""
            urls = re.findall(r"https?://[^\s)\]]+", sent_message)
            domains = set()
            for u in urls:
                m = re.search(r"https?://([^/]+)", u)
                if m:
                    domains.add(m.group(1).lower())
            assert len(domains) <= 1

    asyncio.run(_run_test())


def test_kms_readiness_scoping_and_failure_resilience():
    """Phase 1: Scoped per-collection readiness allows ready collections to serve queries."""
    from app.knowledge.knowledge_service import EnterpriseKnowledgeService
    from app.knowledge.vector_store import FAISSVectorStore

    # Instantiate KMS with pytest mode (background init skipped)
    service = EnterpriseKnowledgeService()

    # Initial state
    assert not service.is_ready(["organization"])
    assert not service.is_collection_ready("organization")

    # Simulate collection "organization" ready with 186 chunks
    org_store = service.vector_stores["organization"]
    org_store.chunks = [{"text": "Analytics Avenue in Chennai", "metadata": {"collection": "organization"}}]
    service._ready_collections.add("organization")
    service._collection_status["organization"] = "ready"
    service.initialized = True

    # Simulate collection "faq" failed
    service._collection_status["faq"] = "failed"

    # Scoped readiness asserts
    assert service.is_collection_ready("organization") is True
    assert service.is_collection_ready("faq") is False
    assert service.is_ready(["organization"]) is True
    assert service.is_ready() is True


def test_golden_qa_set_eval_harness_high_faithfulness():
    """Phase 5: Golden Q&A set eval harness passes threshold >= 90%."""
    sample_responses = {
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

    eval_summary = GoldenEvaluator.evaluate_batch(sample_responses)
    assert eval_summary["total"] == 20
    assert eval_summary["passed"] >= 18
    assert eval_summary["overall_score"] >= 0.90
