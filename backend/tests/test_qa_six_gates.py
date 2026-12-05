import pytest
from app.services.answer_validator import AnswerValidator

def test_gate1_safety_contract_rejection():
    """Gate 1 must reject reasoning leaks, think tags, and internal prompt leaks."""
    leaked_response = "<think>Let me see what the user asked.</think> We offer Python and SQL."
    res = AnswerValidator.validate("What courses do you offer?", leaked_response)
    assert not res.answers_question
    assert any("customer_contract_fail" in fc or "customer_response_contract_fail" in fc for fc in res.failed_checks)

def test_gate2_relevance_and_contamination_rejection():
    """Gate 2 must reject cross-turn contaminated text and off-topic domain mismatches."""
    contaminated_response = "I'm not looking for data analyst course. We teach SQL and Python."
    res = AnswerValidator.validate("What are the projects in data analytics?", contaminated_response)
    assert not res.answers_question
    assert "stale_context_contamination" in res.failed_checks

def test_gate2_deflection_rejection():
    """Gate 2 must reject deflections like 'having technical issue'."""
    deflection_response = "We are having a technical issue, please resend your query."
    res = AnswerValidator.validate("What are the fees?", deflection_response)
    assert not res.answers_question
    assert "deflection_detected" in res.failed_checks

def test_gate3_slot_coverage_projects():
    """Gate 3 must require concrete project topics when user asks for projects."""
    generic_response = "We have many great things in our course. You will learn a lot."
    res = AnswerValidator.validate("What are the projects in data analytics?", generic_response, intent="PROJECT.list")
    assert not res.answers_question
    assert "missing_project_slots" in res.failed_checks

    valid_project_response = "In Data Analytics, you work on real-world projects including Sales Performance Dashboards, Customer Churn Prediction, and Fraud Analytics."
    res_valid = AnswerValidator.validate("What are the projects in data analytics?", valid_project_response, intent="PROJECT.list")
    assert "missing_project_slots" not in res_valid.failed_checks

def test_gate4_evidence_consistency():
    """Gate 4 must reject citing stale or unrelated evidence chunks."""
    retrieved_evidence = [
        {
            "chunk_id": "chunk_bad",
            "topic": "general",
            "content": "Question: What has changed since you contacted me? Answer: Nothing."
        }
    ]
    response = "Our data analytics projects cover customer churn and sales dashboards."
    res = AnswerValidator.validate(
        user_question="What are the projects in data analytics?",
        ai_response=response,
        evidence_ids=["chunk_bad"],
        retrieved_evidence=retrieved_evidence
    )
    assert not res.answers_question
    assert not res.evidence_consistency_passed
    assert any("inconsistent_evidence_cited" in fc for fc in res.failed_checks)

def test_gate6_adaptive_style_and_header_rejection():
    """Gate 6 must reject raw document headers dumped into response."""
    header_dump = "GUEST LECTURES & WORKSHOPS SECTION: We teach SQL and Python basics in 6 weeks."
    res = AnswerValidator.validate("Tell me about SQL", header_dump)
    assert not res.answers_question
    assert "raw_document_header_dump" in res.failed_checks
