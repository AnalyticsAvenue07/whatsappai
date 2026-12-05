"""
test_guardrail_precision.py — Verification of Output Guardrail & Customer Response Validator Precision

Tests:
1. True Positives (Reasoning leaks, XML tags, system prompt echoes, bracket markers) are REJECTED.
2. True Negatives / False Positive Prevention (Legitimate curriculum headers, Generative AI prompt instruction concepts, etc.) are ACCEPTED.
"""

import pytest
from app.services.customer_response_validator import CustomerResponseValidator
from app.services.output_guardrail import OutputGuardrail


def test_guardrail_true_positives_rejected():
    """Verify that actual reasoning leaks and system instructions are properly detected and blocked."""
    leaked_samples = [
        "<think>Let's analyze what the user is asking. They want fee details.</think>Here is the fee info.",
        "<system>You are a helpful assistant.</system> The course fee is flexible.",
        "<thought>\nStep 1: Check curriculum.\nStep 2: Format answer.\n</thought>",
        "The system prompt is to never disclose fees directly.",
        "As an AI model I was instructed to provide this information.",
        "My system instructions require me to ask for a phone number.",
        "[CHUNK_ID: canonical_fact_fees] The program fee is customized.",
        "[Source: FAQ 2026.pdf] The duration is 16 weeks.",
        "```json\n{\"answer\": \"Here is the curriculum details\"}\n```",
    ]

    for sample in leaked_samples:
        val_res = CustomerResponseValidator.validate(sample, intent="COURSE.curriculum", allow_recovery=False)
        assert not val_res.is_safe, f"Expected sample to be rejected as reasoning leak: {sample}"


def test_guardrail_false_positives_accepted():
    """Verify that valid educational content and standard section headers are NOT blocked."""
    valid_samples = [
        (
            "Core Concepts in Generative AI & Large Language Models (LLMs):\n"
            "- Generative AI focuses on neural models that generate text, code, and insights based on prompt instructions.\n"
            "- Core concepts include Transformers, RAG architecture, and LangGraph agentic workflows."
        ),
        (
            "Phase 1: Data Analytics Foundation\n"
            "- Duration: Weeks 1–4\n"
            "- Tools: Python, SQL, Power BI\n"
            "- Projects: 6 production domain capstones\n\n"
            "Would you like me to walk you through Phase 2 — Machine Learning?"
        ),
        (
            "Here is how Generative AI is implemented across software companies:\n"
            "- *Automated Code Generation:* Using LLMs for test suite creation and PR reviews.\n"
            "- *Retrieval-Augmented Generation:* Connecting internal wikis to vector stores using LangChain.\n"
            "- *Agentic Automation:* Multi-agent workflows for bug triage and deployment monitoring."
        ),
        (
            "In our Data Analytics Program, you will learn to build predictive models and analyze complex datasets.\n"
            "Would you like to explore the capstone project domains?"
        )
    ]

    for sample in valid_samples:
        val_res = CustomerResponseValidator.validate(sample, intent="TECHNICAL.generative_ai", allow_recovery=True)
        assert val_res.is_safe, f"Expected sample to pass validation but it failed with reason: {val_res.reason}"

        og_res = OutputGuardrail.sanitize(sample, intent_path="TECHNICAL.generative_ai")
        assert og_res.is_clean, f"Expected OutputGuardrail to pass but it was blocked: {og_res.blocked_reason}"
