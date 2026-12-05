import pytest
from app.services.grounding_validator import GroundingValidator

def test_grounding_validator_passes_rich_bullet_response():
    context = (
        'Phase 2: Machine Learning and Applied AI (4-6 weeks)\n'
        'Focus: Predictive modeling, ML pipelines, and production deployments.\n'
        'Core Modules: Python for Data Science, EDA, Supervised Learning, XGBoost, Unsupervised Learning and MLOps\n'
        'Tools and Tech: Python, Scikit-Learn, Pandas, NumPy, FastAPI\n'
        'Projects: 4 practical projects including Customer Churn and Fraud Detection'
    )
    grounded_reply = (
        'Here is the Phase 2 curriculum:\n'
        '• Focus on predictive modeling and ML pipelines\n'
        '• Core modules include Python, EDA, and Supervised Learning\n'
        '• 4 practical industrial projects including Customer Churn\n\n'
        'Would you like to explore Phase 3?'
    )
    val = GroundingValidator()
    res = val.validate(grounded_reply, context)
    assert res.passed is True
    assert res.grounding_ratio >= 0.85
    assert len(res.ungrounded_sentences) == 0

def test_grounding_validator_catches_genuine_hallucinations():
    context = (
        'Phase 2: Machine Learning and Applied AI (4-6 weeks)\n'
        'Focus: Predictive modeling, ML pipelines, and production deployments.'
    )
    hallucinated_reply = (
        'Here is the Phase 2 curriculum:\n'
        '• 100% guaranteed 50 LPA placement at Google\n'
        '• Free MacBook Pro provided to all students on enrollment\n'
        '• Complete mastery of quantum computing and neurosurgery\n\n'
        'Would you like to explore Phase 3?'
    )
    val = GroundingValidator()
    res = val.validate(hallucinated_reply, context)
    assert res.passed is False
    assert res.grounding_ratio < 0.85