"""
test_bge_reranker_offline_init.py — Focused Unit Tests for Offline BGE CrossEncoder Reranker Initialization

Covers:
1. Valid local snapshot resolution from Hugging Face cache structure:
   - Standard HF cache naming conventions (models--BAAI--bge-reranker-base)
   - Reading commit SHA from refs/main
   - Resolving directory under snapshots/<revision>
   - Validating config.json and weight files (safetensors, bin, sharded index)
   - Cache dir pointing directly to model folder
   - model_name already formatted with models-- prefix
   - model_name pointing directly to a valid local snapshot path
2. Missing or invalid snapshot handling:
   - Non-existent cache root
   - Non-existent model folder
   - Missing refs/main file
   - Empty or whitespace-only refs/main
   - Non-existent snapshot directory
   - Snapshot missing config.json
   - Snapshot missing weight files
   - Broken symlinks
3. CrossEncoder initialization with resolved path:
   - CrossEncoder receives absolute snapshot path (not the Hugging Face model ID)
   - local_files_only=True is passed
   - max_length=256 is passed
   - Warm-up prediction is invoked with max_length=256
   - Warm-up failure does not invalidate model instance
4. Safe fallback to hybrid retrieval scores:
   - Missing snapshot fallback: enabled=False, model=None, logs hybrid fallback
   - Invalid snapshot fallback: enabled=False, model=None, logs hybrid fallback
   - CrossEncoder constructor exception fallback: does not crash, logs warning
   - Output candidates sorted by input hybrid/RRF score without pretending to be model predictions
   - Singleton initialization and thread safety
"""

import asyncio
import logging
import os
import pathlib
import threading
from typing import List, Tuple, Dict, Any
from unittest.mock import MagicMock, patch

import pytest

from app.knowledge.reranker import (
    BGEReranker,
    DEFAULT_RERANKER_MODEL_NAME,
    DEFAULT_MODEL_CACHE_DIR,
    get_hf_model_dir_name,
    validate_model_snapshot,
    resolve_local_model_snapshot,
    get_reranker,
)


@pytest.fixture(autouse=True)
def reset_reranker_state():
    """Ensure every test starts and ends with a clean singleton state."""
    BGEReranker.reset_singleton()
    yield
    BGEReranker.reset_singleton()


def _create_mock_hf_cache(
    root_dir: pathlib.Path,
    model_name: str = "BAAI/bge-reranker-base",
    revision: str = "278f246949392e27299a912ff9587a8b4117b438",
    has_config: bool = True,
    weight_file: str = "model.safetensors",
    refs_content: str = None,
) -> pathlib.Path:
    """Helper to construct a mock Hugging Face model cache layout."""
    dir_name = get_hf_model_dir_name(model_name)
    model_dir = root_dir / dir_name
    refs_dir = model_dir / "refs"
    snapshots_dir = model_dir / "snapshots"
    refs_dir.mkdir(parents=True, exist_ok=True)
    snapshots_dir.mkdir(parents=True, exist_ok=True)

    if refs_content is None:
        refs_content = f"{revision}\n"
    if refs_content != "__OMIT__":
        (refs_dir / "main").write_text(refs_content, encoding="utf-8")

    snapshot_path = snapshots_dir / revision
    if revision and revision != "__NONE__":
        snapshot_path.mkdir(parents=True, exist_ok=True)
        if has_config:
            (snapshot_path / "config.json").write_text('{"model_type": "xlm-roberta"}', encoding="utf-8")
        if weight_file:
            (snapshot_path / weight_file).write_text("mock_weight_data", encoding="utf-8")

    return snapshot_path


# ==============================================================================
# Group 1: Valid Local Snapshot Resolution
# ==============================================================================

def test_resolve_valid_snapshot_safetensors(tmp_path):
    """Verifies resolution of valid snapshot with model.safetensors weights."""
    expected_snapshot = _create_mock_hf_cache(tmp_path, weight_file="model.safetensors")
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(tmp_path))

    assert resolved is not None
    assert resolved == str(expected_snapshot.resolve())
    assert os.path.isabs(resolved)


def test_resolve_valid_snapshot_pytorch_model_bin(tmp_path):
    """Verifies resolution of valid snapshot with pytorch_model.bin weights."""
    expected_snapshot = _create_mock_hf_cache(tmp_path, weight_file="pytorch_model.bin")
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(tmp_path))

    assert resolved is not None
    assert resolved == str(expected_snapshot.resolve())


def test_resolve_valid_snapshot_sharded_index(tmp_path):
    """Verifies resolution of valid snapshot with sharded index file."""
    expected_snapshot = _create_mock_hf_cache(tmp_path, weight_file="model.safetensors.index.json")
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(tmp_path))

    assert resolved is not None
    assert resolved == str(expected_snapshot.resolve())


def test_resolve_valid_snapshot_custom_weight_extension(tmp_path):
    """Verifies resolution when weights have custom shard names (e.g. model-00001-of-00002.safetensors)."""
    expected_snapshot = _create_mock_hf_cache(
        tmp_path, weight_file="model-00001-of-00002.safetensors"
    )
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(tmp_path))

    assert resolved is not None
    assert resolved == str(expected_snapshot.resolve())


def test_resolve_valid_snapshot_cache_dir_is_model_dir(tmp_path):
    """Verifies resolution when cache_dir points directly to the model directory containing refs/main."""
    expected_snapshot = _create_mock_hf_cache(tmp_path)
    model_dir = tmp_path / get_hf_model_dir_name("BAAI/bge-reranker-base")
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(model_dir))

    assert resolved is not None
    assert resolved == str(expected_snapshot.resolve())


def test_resolve_valid_snapshot_when_model_name_has_models_prefix(tmp_path):
    """Verifies resolution when model_name already contains 'models--' prefix."""
    expected_snapshot = _create_mock_hf_cache(tmp_path, model_name="BAAI/bge-reranker-base")
    resolved = resolve_local_model_snapshot(
        "models--BAAI--bge-reranker-base", cache_dir=str(tmp_path)
    )

    assert resolved is not None
    assert resolved == str(expected_snapshot.resolve())


def test_resolve_valid_snapshot_direct_directory_path(tmp_path):
    """Verifies resolution when model_name itself is an existing valid snapshot directory."""
    expected_snapshot = _create_mock_hf_cache(tmp_path)
    resolved = resolve_local_model_snapshot(str(expected_snapshot))

    assert resolved is not None
    assert resolved == str(expected_snapshot.resolve())


def test_resolve_revision_strips_newlines_and_spaces(tmp_path):
    """Verifies that revision hashes in refs/main with spaces/newlines are cleanly trimmed."""
    commit_sha = "abc123def456"
    expected_snapshot = _create_mock_hf_cache(
        tmp_path, revision=commit_sha, refs_content=f"  \n\r\t{commit_sha}\n  \r\n"
    )
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(tmp_path))

    assert resolved is not None
    assert resolved == str(expected_snapshot.resolve())


# ==============================================================================
# Group 2: Missing or Invalid Snapshot Handling
# ==============================================================================

def test_missing_cache_dir():
    """Cache root directory does not exist on disk."""
    non_existent = os.path.abspath("/non/existent/cache/dir/98765")
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=non_existent)
    assert resolved is None


def test_missing_model_cache_dir(tmp_path):
    """Cache root exists but the model-specific cache directory is absent."""
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(tmp_path))
    assert resolved is None


def test_missing_refs_main(tmp_path):
    """Model cache directory exists but refs/main is missing."""
    _create_mock_hf_cache(tmp_path, refs_content="__OMIT__")
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(tmp_path))
    assert resolved is None


def test_empty_refs_main(tmp_path):
    """refs/main exists but contains only empty whitespace."""
    _create_mock_hf_cache(tmp_path, refs_content="   \n\t  ")
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(tmp_path))
    assert resolved is None


def test_missing_snapshot_directory(tmp_path):
    """refs/main specifies a revision, but the corresponding snapshots/<revision> directory does not exist."""
    _create_mock_hf_cache(tmp_path, revision="missing_rev", refs_content="missing_rev")
    # Delete the snapshot dir
    model_dir = tmp_path / get_hf_model_dir_name("BAAI/bge-reranker-base")
    snapshot_dir = model_dir / "snapshots" / "missing_rev"
    if snapshot_dir.exists():
        import shutil
        shutil.rmtree(snapshot_dir)

    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(tmp_path))
    assert resolved is None


def test_invalid_snapshot_missing_config_json(tmp_path):
    """Snapshot directory exists with weight files, but config.json is missing."""
    _create_mock_hf_cache(tmp_path, has_config=False, weight_file="model.safetensors")
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(tmp_path))
    assert resolved is None


def test_invalid_snapshot_missing_weights(tmp_path):
    """Snapshot directory exists with config.json, but has no weight files."""
    _create_mock_hf_cache(tmp_path, has_config=True, weight_file="")
    resolved = resolve_local_model_snapshot("BAAI/bge-reranker-base", cache_dir=str(tmp_path))
    assert resolved is None


def test_validate_model_snapshot_helper(tmp_path):
    """Directly tests validate_model_snapshot validator edge cases."""
    assert validate_model_snapshot("") is False
    assert validate_model_snapshot(str(tmp_path / "does_not_exist")) is False

    folder = tmp_path / "snapshot_test"
    folder.mkdir()
    assert validate_model_snapshot(str(folder)) is False

    # Only config.json
    (folder / "config.json").write_text("{}", encoding="utf-8")
    assert validate_model_snapshot(str(folder)) is False

    # config.json + model.safetensors -> True
    (folder / "model.safetensors").write_text("weights", encoding="utf-8")
    assert validate_model_snapshot(str(folder)) is True

    # Remove config.json -> False
    (folder / "config.json").unlink()
    assert validate_model_snapshot(str(folder)) is False


def test_broken_symlink_handling(tmp_path):
    """Broken symlink in snapshot should fail validation."""
    snapshot_dir = tmp_path / "snap"
    snapshot_dir.mkdir()
    (snapshot_dir / "config.json").write_text("{}", encoding="utf-8")

    # Create a broken symlink for weight file pointing to non-existent blob
    broken_link = snapshot_dir / "model.safetensors"
    target = tmp_path / "non_existent_blob"
    try:
        broken_link.symlink_to(target)
        # On platforms supporting symlinks without admin rights
        assert validate_model_snapshot(str(snapshot_dir)) is False
    except (OSError, NotImplementedError):
        # On Windows environments where symlink creation requires admin privilege
        pass


# ==============================================================================
# Group 3: CrossEncoder Receiving Resolved Local Path & local_files_only=True
# ==============================================================================

def test_cross_encoder_initialized_with_local_path_and_flags(tmp_path):
    """
    Verifies that when a valid snapshot exists:
    1. CrossEncoder receives the absolute snapshot directory path (not the model ID).
    2. local_files_only=True is passed.
    3. max_length=256 is passed.
    4. reranker.enabled becomes True.
    5. Warm-up predict is executed.
    """
    expected_snapshot = _create_mock_hf_cache(tmp_path)

    mock_model = MagicMock()
    mock_model.predict.return_value = [0.85]

    with patch("sentence_transformers.CrossEncoder", return_value=mock_model) as mock_ce_cls:
        reranker = BGEReranker(
            model_name="BAAI/bge-reranker-base",
            cache_dir=str(tmp_path),
        )

        assert mock_ce_cls.call_count == 1
        call_args, call_kwargs = mock_ce_cls.call_args

        # First positional argument MUST be the resolved absolute snapshot path
        assert call_args[0] == str(expected_snapshot.resolve())
        # First argument MUST NOT be the HF Hub repo name
        assert call_args[0] != "BAAI/bge-reranker-base"

        # Key parameters
        assert call_kwargs.get("local_files_only") is True
        assert call_kwargs.get("max_length") == 256

        # State check
        assert reranker.enabled is True
        assert reranker.model is mock_model

        # Warm-up check
        mock_model.predict.assert_called_once_with(
            [("warmup query", "warmup document")],
            max_length=256,
            batch_size=1,
            show_progress_bar=False,
        )


def test_cross_encoder_warmup_failure_preserves_model(tmp_path):
    """Verifies that if warm-up predict raises an exception, the model remains loaded and enabled."""
    _create_mock_hf_cache(tmp_path)

    mock_model = MagicMock()
    mock_model.predict.side_effect = RuntimeError("Warmup CUDA out of memory")

    with patch("sentence_transformers.CrossEncoder", return_value=mock_model):
        reranker = BGEReranker(
            model_name="BAAI/bge-reranker-base",
            cache_dir=str(tmp_path),
        )

        assert reranker.enabled is True
        assert reranker.model is mock_model


# ==============================================================================
# Group 4: Safe Fallback When Loading Fails
# ==============================================================================

def test_fallback_when_snapshot_missing(caplog):
    """When snapshot is missing, reranker gracefully falls back to hybrid scores."""
    non_existent = os.path.abspath("/non/existent/models/cache/path")

    with caplog.at_level(logging.WARNING):
        reranker = BGEReranker(
            model_name="BAAI/bge-reranker-base",
            cache_dir=non_existent,
        )

    assert reranker.enabled is False
    assert reranker.model is None
    assert BGEReranker._failed_loading is True

    # Warning logged
    assert any("No valid local snapshot found" in r.message for r in caplog.records)

    # Test sync rerank fallback
    candidates = [
        ({"text": "Doc A", "metadata": {"chunk_id": "c1", "document": "doc1"}}, 0.60),
        ({"text": "Doc B", "metadata": {"chunk_id": "c2", "document": "doc2"}}, 0.85),
    ]
    with caplog.at_level(logging.INFO):
        results = reranker.rerank("query text", candidates, top_n=2)

    assert len(results) == 2
    # Ordered by input hybrid score descending
    assert results[0][0]["metadata"]["chunk_id"] == "c2"
    assert results[1][0]["metadata"]["chunk_id"] == "c1"
    assert results[0][1] == 0.85
    assert any("RERANKED_CANDIDATES_HYBRID" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_async_fallback_when_snapshot_invalid(tmp_path, caplog):
    """When snapshot is invalid (missing weights), rerank_async gracefully falls back to hybrid scores."""
    _create_mock_hf_cache(tmp_path, has_config=True, weight_file="")

    with caplog.at_level(logging.WARNING):
        reranker = BGEReranker(
            model_name="BAAI/bge-reranker-base",
            cache_dir=str(tmp_path),
        )

    assert reranker.enabled is False
    assert reranker.model is None

    candidates = [
        ({"text": "Doc Low", "metadata": {"chunk_id": "low", "document": "d_low"}}, 0.30),
        ({"text": "Doc High", "metadata": {"chunk_id": "high", "document": "d_high"}}, 0.90),
    ]
    with caplog.at_level(logging.INFO):
        results = await reranker.rerank_async("sample query", candidates, top_n=2)

    assert len(results) == 2
    assert results[0][0]["metadata"]["chunk_id"] == "high"
    assert results[1][0]["metadata"]["chunk_id"] == "low"
    assert any("RERANKED_CANDIDATES_HYBRID" in r.message for r in caplog.records)


def test_fallback_when_cross_encoder_constructor_raises(tmp_path, caplog):
    """When CrossEncoder constructor raises an error, reranker safely catches it and falls back."""
    _create_mock_hf_cache(tmp_path)

    with patch("sentence_transformers.CrossEncoder", side_effect=OSError("Corrupt safetensors header")):
        with caplog.at_level(logging.WARNING):
            reranker = BGEReranker(
                model_name="BAAI/bge-reranker-base",
                cache_dir=str(tmp_path),
            )

    assert reranker.enabled is False
    assert reranker.model is None
    assert BGEReranker._failed_loading is True
    assert any("Failed to load CrossEncoder" in r.message for r in caplog.records)

    # Calling rerank does not raise an exception
    candidates = [
        ({"text": "Fallback Doc", "metadata": {"chunk_id": "fb1"}}, 0.77),
    ]
    results = reranker.rerank("query", candidates)
    assert len(results) == 1
    assert results[0][1] == 0.77


def test_thread_safe_singleton_initialization(tmp_path):
    """Verifies that concurrent initializations from multiple threads instantiate CrossEncoder exactly once."""
    _create_mock_hf_cache(tmp_path)
    mock_model = MagicMock()

    with patch("sentence_transformers.CrossEncoder", return_value=mock_model) as mock_ce_cls:
        instances = []

        def worker():
            r = BGEReranker(
                model_name="BAAI/bge-reranker-base",
                cache_dir=str(tmp_path),
            )
            instances.append(r)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(instances) == 5
        # CrossEncoder constructor should be called EXACTLY once
        assert mock_ce_cls.call_count == 1
        for inst in instances:
            assert inst.enabled is True
            assert inst.model is mock_model


def test_get_reranker_singleton_cached():
    """Verifies get_reranker returns a singleton instance."""
    r1 = get_reranker()
    r2 = get_reranker()
    assert r1 is r2
