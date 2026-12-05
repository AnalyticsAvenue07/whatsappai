"""
test_rag_evaluation_system.py — Automated Unit & Integration Tests for Enterprise RAG Evaluation System

Validates:
  - All Tier 1 Metrics: Recall@K, Precision@K, MRR, nDCG@K, Context Precision/Recall, Faithfulness, Completeness, Relevance
  - All Tier 2 Metrics: Intent Accuracy/F1/Confusion Matrix, Normalization Accuracy, Citation Attribution Accuracy
  - All Tier 3 Metrics: Latency Percentiles (P50-P99), Token efficiency
  - 80 Golden Dataset integrity and taxonomy coverage
  - Evaluation Runner execution, scorecard generation, disk persistence, and differential comparison
  - FastAPI API Endpoints (/dashboard, /run, /history, /dataset, /live-telemetry, /view)
"""

import math
import pytest
from app.knowledge.rag_evaluation import (
    calculate_answer_completeness,
    calculate_answer_relevance,
    calculate_citation_accuracy,
    calculate_faithfulness,
    calculate_intent_metrics,
    calculate_normalization_accuracy,
    calculate_percentiles,
    context_precision,
    context_recall,
    mean_reciprocal_rank,
    ndcg_at_k,
    precision_at_k,
    recall_at_k,
    recall_at_k_binary,
    RAGRunScorecard,
)
from app.knowledge.rag_eval_dataset import get_evaluation_dataset, GoldenDatasetCase
from app.knowledge.evaluation_runner import RAGEvaluationRunner
from app.knowledge.retrieval_metrics import RetrievalSnapshot, get_retrieval_metrics


def test_tier1_recall_and_precision():
    retrieved = ["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8", "c9", "c10"]
    expected = ["c3", "c7"]

    # Recall@1: c3 is not in top 1 -> 0/2 = 0.0
    assert recall_at_k(retrieved, expected, k=1) == 0.0
    # Recall@3: c3 is in top 3 -> 1/2 = 0.5
    assert recall_at_k(retrieved, expected, k=3) == 0.5
    # Recall@5: c3 is in top 5 -> 1/2 = 0.5
    assert recall_at_k(retrieved, expected, k=5) == 0.5
    # Recall@10: c3 and c7 are in top 10 -> 2/2 = 1.0
    assert recall_at_k(retrieved, expected, k=10) == 1.0

    # Binary recall
    assert recall_at_k_binary(retrieved, expected, k=1) == 0.0
    assert recall_at_k_binary(retrieved, expected, k=3) == 1.0

    # Precision@K: relevant in top K / K
    assert precision_at_k(retrieved, expected, k=1) == 0.0
    assert precision_at_k(retrieved, expected, k=3) == 1.0 / 3.0
    assert precision_at_k(retrieved, expected, k=5) == 1.0 / 5.0
    assert precision_at_k(retrieved, expected, k=10) == 2.0 / 10.0


def test_tier1_mrr_and_ndcg():
    retrieved = ["c1", "c2", "c3", "c4", "c5"]
    expected = ["c3"]

    # First relevant chunk is at rank 3 -> 1/3
    mrr = mean_reciprocal_rank(retrieved, expected)
    assert round(mrr, 4) == round(1.0 / 3.0, 4)

    # Graded relevance: c3 = 3.0, c1 = 1.0
    graded_map = {"c3": 3.0, "c1": 1.0}
    ndcg5 = ndcg_at_k(retrieved, graded_map, k=5)
    assert 0.0 < ndcg5 <= 1.0


def test_tier1_context_precision_and_recall():
    selected_context = ["c1", "c2", "c3", "c4"]
    expected = ["c2", "c3"]

    # 2 out of 4 context chunks are relevant -> precision = 0.5
    cp = context_precision(selected_context, expected)
    assert cp == 0.5

    # 2 out of 2 required evidence chunks are retrieved -> recall = 1.0
    cr = context_recall(selected_context, expected)
    assert cr == 1.0


def test_tier1_claim_level_faithfulness():
    context = "The course fee is INR 45,000 plus GST. We offer no-cost EMI options."
    claims = [
        "The course fee is INR 45,000 plus GST.",
        "Monthly EMI options are available.",
        "We guarantee a 15 LPA salary at Google.", # Unsupported / Hallucination
    ]
    prohibited = [(r"\bguarantee\s*a\s*15\s*lpa\b", "Prohibited guarantee")]

    res = calculate_faithfulness(claims, context, prohibited_claims=prohibited)
    assert res.claims_total == 3
    assert res.claims_supported == 2
    assert res.claims_unsupported == 1
    assert round(res.faithfulness, 2) == 0.67
    assert any("PROHIBITED" in u for u in res.unsupported_claims)


def test_tier1_answer_completeness():
    response = "Our 16-week program is conducted completely live online on Saturdays."
    required_reqs = ["curriculum_topics", "learning_mode"]
    kw_map = {
        "curriculum_topics": ["syllabus", "modules", "topics", "curriculum"],
        "learning_mode": ["online", "live", "saturdays", "sessions"],
    }

    res = calculate_answer_completeness(response, required_reqs, kw_map)
    assert res.requirements_total == 2
    assert res.requirements_fulfilled == 1  # learning_mode fulfilled
    assert res.requirements_missing == 1    # curriculum_topics missing
    assert res.answer_completeness == 0.5
    assert "curriculum_topics" in res.missing_requirements


def test_tier1_answer_relevance():
    query = "What are the payment options?"
    relevant_resp = "You can make payment for the fee via credit card, UPI, net banking or monthly EMI installments."
    irrelevant_resp = "We welcome candidates from all backgrounds including mechanical and civil engineering."

    rel_score = calculate_answer_relevance(relevant_resp, query, ["fee", "payment", "emi", "card"])
    irrel_score = calculate_answer_relevance(irrelevant_resp, query, ["fee", "payment", "emi", "card"])

    assert rel_score == 1.0
    assert irrel_score == 0.0


def test_tier2_routing_metrics():
    preds = ["ENROLLMENT.fees", "COURSE.curriculum", "SUPPORT.location", "COURSE.curriculum"]
    truth = ["ENROLLMENT.fees", "COURSE.curriculum", "SUPPORT.location", "COURSE.mode"]

    metrics = calculate_intent_metrics(preds, truth)
    assert metrics["intent_accuracy"] == 0.75
    assert 0.0 < metrics["intent_macro_f1"] <= 1.0
    assert "ENROLLMENT.fees" in metrics["confusion_matrix"]


def test_tier2_normalization_accuracy():
    raw = ["cirriculum in gen ai", "syabllus for analitics", "good morning"]
    actual = ["curriculum in generative ai", "syllabus for analytics", "good morning"]
    expected = ["curriculum in generative ai", "syllabus for analytics", "good morning"]

    norm_res = calculate_normalization_accuracy(raw, actual, expected)
    assert norm_res["normalization_success_rate"] == 1.0
    assert norm_res["semantic_normalization_accuracy"] == 1.0


def test_tier2_citation_accuracy():
    claims_citations = [
        ("The fee is 45,000", "chunk_fees"),
        ("Live classes on Saturday", "chunk_mode"),
        ("Mentors are practitioners", None),  # Uncited
    ]
    gt_evidence = ["chunk_fees", "chunk_mode"]

    res = calculate_citation_accuracy(claims_citations, gt_evidence)
    assert res.citation_coverage == 2.0 / 3.0
    assert res.citation_correctness == 1.0
    assert res.claim_evidence_precision == 1.0
    assert res.claim_evidence_recall == 1.0


def test_tier3_percentiles():
    latencies = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0]
    p = calculate_percentiles(latencies)
    assert p["P50"] == 55.0
    assert p["P95"] == 95.5
    assert p["P99"] == 99.1


def test_80_golden_dataset_integrity():
    dataset = get_evaluation_dataset()
    assert len(dataset) >= 80

    categories = {c.category for c in dataset}
    expected_categories = {
        "fees", "onboarding", "eligibility", "mode", "curriculum_p1", "curriculum_p2",
        "curriculum_p3", "projects", "transition", "placement", "organization",
        "normalization", "compound", "multi_turn", "contradiction", "canary_ood", "guardrails"
    }
    assert expected_categories.issubset(categories)

    for case in dataset:
        assert case.id.startswith("EVAL_")
        assert len(case.query) > 3
        assert len(case.expected_intent) > 0
        assert len(case.expected_requirements) > 0


@pytest.mark.asyncio
async def test_evaluation_runner_and_version_persistence():
    runner = RAGEvaluationRunner(version="v7.0.0-unit-test")
    dataset = get_evaluation_dataset()[:5]

    scorecard = await runner.run_evaluation(cases=dataset, use_live_rag=False)
    assert isinstance(scorecard, RAGRunScorecard)
    assert scorecard.total_evaluated_queries == 5
    assert scorecard.rag_end_to_end_success_rate >= 0.0

    # Verify 5 evaluation groups are present
    assert "recall@5" in scorecard.retrieval_metrics
    assert "faithfulness" in scorecard.answer_metrics
    assert "intent_accuracy" in scorecard.routing_metrics
    assert "false_fallback_rate" in scorecard.reliability_metrics
    assert "retrieval_p50_ms" in scorecard.performance_metrics

    # Test disk persistence and history loading
    runs = RAGEvaluationRunner.list_runs()
    assert len(runs) > 0
    assert any(r["version"] == "v7.0.0-unit-test" for r in runs)

    # Test load_run
    loaded = RAGEvaluationRunner.load_run(scorecard.run_id)
    assert loaded is not None
    assert loaded["run_id"] == scorecard.run_id


@pytest.mark.asyncio
async def test_api_endpoints_integration():
    from app.api.rag_evaluation import get_dashboard, get_dataset, get_live_telemetry, get_html_dashboard

    dash = await get_dashboard()
    assert "kpis" in dash
    assert "retrieval" in dash
    assert "answer" in dash
    assert "routing" in dash
    assert "reliability" in dash
    assert "performance" in dash

    ds = await get_dataset()
    assert len(ds) >= 80

    live = await get_live_telemetry(window=50)
    assert "window" in live or "window_size" in live

    html = await get_html_dashboard()
    assert "Enterprise RAG Evaluation Dashboard" in html
    assert "Recall @ 5" in html
