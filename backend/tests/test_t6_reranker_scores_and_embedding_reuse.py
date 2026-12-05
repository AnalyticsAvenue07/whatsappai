"""
test_t6_reranker_scores_and_embedding_reuse.py — T6 Validation Suite

Verifies:
1. Synthetic score distribution spanning [0.1, 0.9] correctly separated in BGEReranker._normalize_score.
2. calibrated_score <= raw_score on weak matches (< 0.50) in BGEReranker.calibrate_confidence.
3. Reranker hard timeout cap (1200ms) with fast pass-through fallback ordered by RRF score, logging RERANKER_TIMEOUT_FALLBACK_RRF.
4. Query embeddings computed once per query pass and reused across downstream passes.
"""

import asyncio
import logging
import math
import numpy as np
import pytest
from unittest.mock import MagicMock, patch

from app.config import settings
from app.knowledge.reranker import BGEReranker, _get_rerank_timeout_ms
from app.knowledge.embedding_service import BGEEmbeddingService


# ==============================================================================
# Test 1: Synthetic score distribution spanning [0.1, 0.9] correctly separated
# ==============================================================================

def test_synthetic_score_distribution_cleanly_separated():
    """
    Verifies that raw CrossEncoder logits spanning [-5.0, +5.0] map smoothly
    and monotonically across [0.02, 0.95], avoiding clustering around 0.5000-0.5005.
    """
    raw_logits = [-5.0, -3.0, -2.0, -1.0, -0.05, 0.0, 0.01, 0.05, 0.5, 1.0, 2.0, 3.5, 5.0]
    normalized_scores = [BGEReranker._normalize_score(x) for x in raw_logits]

    # 1. Monotonicity check
    for i in range(len(normalized_scores) - 1):
        assert normalized_scores[i] <= normalized_scores[i + 1], (
            f"Monotonicity violation: logit {raw_logits[i]} -> {normalized_scores[i]} > "
            f"logit {raw_logits[i+1]} -> {normalized_scores[i+1]}"
        )

    # 2. Irrelevant candidates map to < 0.20
    assert BGEReranker._normalize_score(-5.0) < 0.10
    assert BGEReranker._normalize_score(-2.0) < 0.20

    # 3. Neutral / weak candidates near 0.0 map to ~0.35-0.40 (below relevance threshold of 0.505)
    # and strictly do NOT cluster at 0.5000-0.5005
    score_zero = BGEReranker._normalize_score(0.0)
    score_small_pos = BGEReranker._normalize_score(0.01)
    assert 0.35 <= score_zero <= 0.40, f"Expected neutral logit 0.0 to map < 0.45, got {score_zero}"
    assert abs(score_zero - 0.5000) > 0.05, f"Logit 0.0 must not cluster at 0.5000, got {score_zero}"
    assert abs(score_small_pos - 0.5000) > 0.05, f"Logit 0.01 must not cluster at 0.5005, got {score_small_pos}"

    # 4. Relevant candidates map to > 0.50, and strong candidates reach >= 0.85
    assert BGEReranker._normalize_score(1.0) > 0.50
    assert BGEReranker._normalize_score(2.0) >= 0.65
    assert BGEReranker._normalize_score(3.5) >= 0.85
    assert BGEReranker._normalize_score(5.0) >= 0.90

    # 5. Full range spans from < 0.1 to > 0.9
    assert min(normalized_scores) < 0.10
    assert max(normalized_scores) > 0.90


# ==============================================================================
# Test 2: calibrated_score <= raw_score on weak matches
# ==============================================================================

def test_calibrated_confidence_weak_matches_le_raw_score():
    """
    Verifies that for weak matches (top_score < 0.50), calibrate_confidence enforces
    calibrated_score <= raw_score, preventing source authority (e.g. 100%) from artificially
    inflating irrelevant candidates into answerable confidence.
    """
    weak_raw_scores = [0.05, 0.15, 0.25, 0.35, 0.42, 0.48, 0.499]

    for raw_score in weak_raw_scores:
        chunk = {
            "text": "Irrelevant chunk text",
            "metadata": {
                "document": "official_faq.pdf",
                "chunk_id": "chunk_weak_1",
                "source_authority": 100,  # Maximum authority
            }
        }
        calibrated = BGEReranker.calibrate_confidence(
            [(chunk, raw_score)],
            intent_path="COURSE.fees",
            query_type="factual"
        )
        assert calibrated <= raw_score, (
            f"Inflation detected on weak match! raw_score={raw_score}, "
            f"calibrated_score={calibrated} > raw_score"
        )

    # Conversely, for a genuinely strong match (>= 0.60), authority should maintain high confidence
    strong_chunk = {
        "text": "Accurate curriculum text",
        "metadata": {
            "document": "official_curriculum.pdf",
            "chunk_id": "chunk_strong_1",
            "source_authority": 95,
        }
    }
    calibrated_strong = BGEReranker.calibrate_confidence(
        [(strong_chunk, 0.75)],
        intent_path="COURSE.curriculum",
        query_type="factual"
    )
    assert calibrated_strong >= 0.70, f"Expected strong match to retain high confidence, got {calibrated_strong}"


# ==============================================================================
# Test 3: Reranker hard timeout cap (1200ms) with fast pass-through (order by RRF score)
# ==============================================================================

@pytest.mark.asyncio
async def test_reranker_timeout_hard_cap_falls_back_to_rrf(caplog):
    """
    Verifies that if CrossEncoder prediction exceeds timeout budget, rerank_async:
    1. Returns without crashing.
    2. Falls back to fast pass-through ordered by input RRF/hybrid scores.
    3. Logs RERANKER_TIMEOUT_FALLBACK_RRF.
    """
    reranker = BGEReranker()
    reranker.enabled = True
    reranker.cache.clear()

    # Create dummy mock model whose predict sleeps longer than timeout
    mock_model = MagicMock()
    def slow_predict(*args, **kwargs):
        import time
        time.sleep(1.5)
        return [0.9, 0.8]
    mock_model.predict.side_effect = slow_predict
    reranker.model = mock_model

    candidates = [
        ({"text": "Candidate A with detailed curriculum overview", "metadata": {"chunk_id": "c_a", "document": "doc_a"}}, 0.85),
        ({"text": "Candidate B with fee structure details and emi options", "metadata": {"chunk_id": "c_b", "document": "doc_b"}}, 0.65),
        ({"text": "Candidate C with placement support statistics and hiring partners", "metadata": {"chunk_id": "c_c", "document": "doc_c"}}, 0.95),
    ]

    with patch.object(settings, "RAG_RERANK_TIMEOUT_MS", 200), \
         patch("app.knowledge.reranker._get_rerank_timeout_ms", return_value=200):
        with caplog.at_level(logging.WARNING):
            results = await reranker.rerank_async("test timeout query", candidates, top_n=3)

    assert len(results) == 3
    # Ordered by RRF/hybrid score descending: Candidate C (0.95), Candidate A (0.85), Candidate B (0.65)
    assert results[0][0]["metadata"]["chunk_id"] == "c_c"
    assert results[1][0]["metadata"]["chunk_id"] == "c_a"
    assert results[2][0]["metadata"]["chunk_id"] == "c_b"

    # Verify RERANKER_TIMEOUT_FALLBACK_RRF log emitted
    timeout_logs = [rec.message for rec in caplog.records if "RERANKER_TIMEOUT_FALLBACK_RRF" in rec.message]
    assert len(timeout_logs) > 0, f"Expected RERANKER_TIMEOUT_FALLBACK_RRF in logs, got {[r.message for r in caplog.records]}"


# ==============================================================================
# Test 4: Query embeddings computed once per query pass & reused
# ==============================================================================

def test_query_embeddings_computed_once_per_query_pass(caplog):
    """
    Verifies that BGEEmbeddingService caches query embeddings so that Stage 1
    query embeddings are reused for Stage 2, canonical searches, and fallback rescue
    without redundant model encoding.
    """
    embed_svc = BGEEmbeddingService()
    embed_svc.clear_query_cache()

    # Mock the underlying model
    mock_st = MagicMock()
    fake_vector = np.full(1024, 0.123, dtype=np.float32)
    mock_st.encode.return_value = [fake_vector]
    embed_svc.model = mock_st

    query_text = "What is the fee for the AI program?"

    # 1. First call (Stage 1 embed)
    with caplog.at_level(logging.INFO):
        emb1 = embed_svc.embed_query(query_text)
    assert mock_st.encode.call_count == 1
    assert emb1.shape == (1024,)

    # 2. Second call (e.g. Canonical FAQ semantic search) with identical query
    with caplog.at_level(logging.INFO):
        emb2 = embed_svc.embed_query(query_text)
    # Model encode should NOT have been called a second time
    assert mock_st.encode.call_count == 1
    np.testing.assert_allclose(emb1, emb2)

    # 3. Third call via batch embed_queries
    with caplog.at_level(logging.INFO):
        batch_res = embed_svc.embed_queries([query_text])
    assert mock_st.encode.call_count == 1
    np.testing.assert_allclose(emb1, batch_res[0])

    # Check for cache hit log line
    cache_hit_logs = [rec.message for rec in caplog.records if "EMBEDDING_CACHE_HIT" in rec.message]
    assert len(cache_hit_logs) >= 2, f"Expected EMBEDDING_CACHE_HIT in logs, got {[r.message for r in caplog.records]}"
