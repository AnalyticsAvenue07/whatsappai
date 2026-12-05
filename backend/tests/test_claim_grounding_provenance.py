import pytest
from app.services.grounding_validator import GroundingValidator
from app.knowledge.reranker import BGEReranker


def test_grounding_validator_factual_pass():
    """Verify grounded answer passes with high grounding ratio."""
    context = (
        "Analytics Avenue offers a Data Analytics Program covering Python, SQL, Power BI, "
        "and Tableau with live interactive Saturday sessions. Headquartered in Chennai."
    )
    response = (
        "Analytics Avenue provides comprehensive Data Analytics training covering Python, SQL, "
        "and Power BI with live interactive weekend sessions."
    )

    res = GroundingValidator.validate(response, context)
    assert res.passed is True
    assert res.grounding_ratio >= 0.85
    assert res.critical_facts_grounded is True


def test_grounding_validator_critical_fact_protection():
    """Verify critical fact protection rejects ungrounded fee claims."""
    context = (
        "Analytics Avenue offers Python and SQL training. Dedicated mentor support is provided."
    )
    # Hallucinated fee not in context
    response = (
        "The Data Analytics course covers Python and SQL. The total fee is ₹45,000 with 100% placement guarantee."
    )

    res = GroundingValidator.validate(response, context)
    assert res.passed is False
    assert res.critical_facts_grounded is False
    assert len(res.unsupported_critical_claims) >= 1


def test_partial_answer_composition():
    """Verify partial answer composer outputs verified answer for supported slot and honest statement for missing slot."""
    verified = {
        "machine_learning": "Machine Learning covers supervised and unsupervised algorithms, Scikit-Learn, and model evaluation."
    }
    missing = ["generative_ai"]

    composed = GroundingValidator.compose_partial_answer(verified, missing)
    assert "Machine Learning covers supervised" in composed
    assert "Generative Ai" in composed or "Generative AI" in composed or "generative ai" in composed.lower()
    assert "I don't have enough verified information" in composed


def test_calibrated_multi_factor_scoring_formula():
    """Verify BGEReranker.calculate_multi_factor_score applies normalized weights."""
    score = BGEReranker.calculate_multi_factor_score(
        reranker_score=0.90,
        dense_score=0.80,
        lexical_score=0.70,
        entity_match_score=1.0,
        source_authority=100,
        is_current=True,
        redundancy_penalty=0.0
    )
    # 0.45*0.9 + 0.20*0.8 + 0.15*0.7 + 0.10*1.0 + 0.05*1.0 + 0.05*1.0 = 0.405 + 0.16 + 0.105 + 0.10 + 0.05 + 0.05 = 0.87
    assert 0.85 <= score <= 0.90
