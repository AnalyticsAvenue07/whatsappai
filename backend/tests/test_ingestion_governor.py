"""
Test Suite for IngestionGovernor & Contamination Filter.
"""

import pytest
from app.knowledge.ingestion_governor import IngestionGovernor, DocumentPublishState


def test_clean_document_ingestion_and_publishing():
    gov = IngestionGovernor()
    raw_doc = (
        "Analytics Avenue Machine Learning Curriculum:\n"
        "Lead mentor: Subramani\n"
        "Tools: Python, Scikit-Learn, XGBoost, Pandas\n"
        "Modules include regression, classification, and hyperparameter tuning."
    )
    doc = gov.process_and_publish(
        filename="ml_curriculum_2026.txt",
        raw_text=raw_doc,
        domain="machine_learning",
        phase=2,
        version="2026.1"
    )
    assert doc.status == DocumentPublishState.PUBLISHED
    assert len(doc.rejection_reasons) == 0
    assert len(doc.extracted_facts) >= 2
    assert gov.is_published(doc.document_id) is True


def test_evaluator_contamination_rejection():
    gov = IngestionGovernor()
    contaminated_doc = (
        "Analytics Avenue FAQ [E1]\n"
        "Question: What is Phase 1? Answer: SQL and Power BI\n"
        "Evaluation benchmark test data."
    )
    doc = gov.process_and_publish(
        filename="faq_eval_fixture.txt",
        raw_text=contaminated_doc,
        domain="faq"
    )
    assert doc.status == DocumentPublishState.REJECTED
    assert len(doc.rejection_reasons) > 0
    assert any("evaluator" in r.lower() or "qa" in r.lower() for r in doc.rejection_reasons)
    assert gov.is_published(doc.document_id) is False


def test_duplicate_document_rejection():
    gov = IngestionGovernor()
    raw_doc = "Unique company overview document content."
    doc1 = gov.process_and_publish("doc1.txt", raw_doc)
    assert doc1.status == DocumentPublishState.PUBLISHED

    doc2 = gov.process_and_publish("doc2.txt", raw_doc)
    assert doc2.status == DocumentPublishState.REJECTED
    assert "Exact duplicate" in doc2.rejection_reasons[0]
