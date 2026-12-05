"""
Test Suite for State-Aware Semantic Cache with Partitioned Keys.
"""

import os
import shutil
import tempfile
import numpy as np
import pytest
from app.knowledge.cache import SemanticCache


@pytest.fixture
def temp_cache():
    temp_dir = tempfile.mkdtemp()
    cache = SemanticCache(cache_dir=temp_dir, threshold=0.90)
    yield cache
    shutil.rmtree(temp_dir)


def test_state_aware_cache_phase_isolation(temp_cache):
    vec1 = np.array([1.0, 0.0, 0.0])
    
    # Insert Phase 1 response
    temp_cache.insert(
        query="explain curriculum",
        query_embedding=vec1,
        response="Phase 1 Data Analytics details",
        intent="COURSE.curriculum_phase1",
        phase=1,
        knowledge_version="7.0.0"
    )

    # Lookup requesting Phase 1 -> Hit
    res1, score1 = temp_cache.lookup(
        query_embedding=vec1,
        intent="COURSE.curriculum_phase1",
        phase=1,
        knowledge_version="7.0.0"
    )
    assert res1 == "Phase 1 Data Analytics details"
    assert score1 >= 0.90

    # Lookup requesting Phase 2 with same vector -> Must NOT return Phase 1 answer
    res2, score2 = temp_cache.lookup(
        query_embedding=vec1,
        intent="COURSE.curriculum_phase2",
        phase=2,
        knowledge_version="7.0.0"
    )
    assert res2 is None


def test_knowledge_version_cache_isolation(temp_cache):
    vec1 = np.array([0.0, 1.0, 0.0])

    temp_cache.insert(
        query="what is the fee",
        query_embedding=vec1,
        response="Old fee structure 2025",
        intent="ENROLLMENT.fees",
        knowledge_version="6.0.0"
    )

    # Lookup for new version 7.0.0 -> Miss
    res, score = temp_cache.lookup(
        query_embedding=vec1,
        intent="ENROLLMENT.fees",
        knowledge_version="7.0.0"
    )
    assert res is None
