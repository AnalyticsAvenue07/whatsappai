"""
reranker.py — Async CrossEncoder Reranker with Intent-Specific Confidence Calibration

Pipeline:
  Merged candidates (Top 8 from RRF)
    → CrossEncoder (BGE-Reranker-Base) via asyncio.to_thread
    → Intent-Specific Confidence Calibration (Top-1 score + Score Margin + Source Authority)
    → Return Top 3 with Calibrated Confidence
"""

import asyncio
import logging
import math
import os
import re
import threading
import time
from typing import List, Dict, Any, Tuple, Optional
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

_RERANK_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="rerank-cross-encoder")
DEFAULT_RERANKER_MODEL_NAME = "BAAI/bge-reranker-base"
DEFAULT_MODEL_CACHE_DIR = "/app/models"
REQUIRED_CONFIG_FILES = ("config.json",)
KNOWN_WEIGHT_FILES = (
    "model.safetensors",
    "pytorch_model.bin",
    "model.safetensors.index.json",
    "pytorch_model.bin.index.json",
)


def get_hf_model_dir_name(model_name: str) -> str:
    """
    Derive the Hugging Face cache directory name from model ID.
    E.g., 'BAAI/bge-reranker-base' -> 'models--BAAI--bge-reranker-base'.
    """
    if model_name.startswith("models--"):
        return model_name
    return f"models--{model_name.replace('/', '--')}"


def validate_model_snapshot(snapshot_path: str) -> bool:
    """
    Validate that the resolved snapshot exists and contains the required
    model configuration and weight files.
    """
    if not snapshot_path or not os.path.isdir(snapshot_path):
        return False

    config_file = os.path.join(snapshot_path, "config.json")
    if not os.path.isfile(config_file):
        return False

    for wf in KNOWN_WEIGHT_FILES:
        if os.path.isfile(os.path.join(snapshot_path, wf)):
            return True

    try:
        entries = os.listdir(snapshot_path)
        for entry in entries:
            if (entry.endswith(".safetensors") or entry.endswith(".bin")) and os.path.isfile(
                os.path.join(snapshot_path, entry)
            ):
                return True
    except OSError:
        return False

    return False


def resolve_local_model_snapshot(
    model_name: str = DEFAULT_RERANKER_MODEL_NAME,
    cache_dir: Optional[str] = None,
) -> Optional[str]:
    """
    Resolve the model's local Hugging Face cache dynamically:
    - Cache root: the configured cache_dir, defaulting to /app/models.
    - Model cache directory: derive it from model ID following HF cache naming conventions.
    - Read revision from refs/main.
    - Resolve the corresponding directory under snapshots/<revision>.
    - Validate that the resolved snapshot exists and contains required config and weight files.

    Returns the absolute snapshot path if valid, or None otherwise.
    """
    if os.path.isdir(model_name) and validate_model_snapshot(model_name):
        return os.path.abspath(model_name)

    cache_root = str(cache_dir) if cache_dir is not None else DEFAULT_MODEL_CACHE_DIR
    if not os.path.isdir(cache_root):
        logger.debug(f"Model cache root directory does not exist: {cache_root}")
        return None

    # Handle case where cache_root directly points to model cache directory containing refs/main
    if os.path.isfile(os.path.join(cache_root, "refs", "main")):
        model_cache_dir = cache_root
    else:
        model_dir_name = get_hf_model_dir_name(model_name)
        model_cache_dir = os.path.join(cache_root, model_dir_name)

    if not os.path.isdir(model_cache_dir):
        logger.debug(f"Model cache directory does not exist: {model_cache_dir}")
        return None

    refs_main_path = os.path.join(model_cache_dir, "refs", "main")
    if not os.path.isfile(refs_main_path):
        logger.warning(f"Model revision ref not found at {refs_main_path}")
        return None

    try:
        with open(refs_main_path, "r", encoding="utf-8") as f:
            revision = f.read().strip()
    except Exception as e:
        logger.warning(f"Error reading revision ref from {refs_main_path}: {e}")
        return None

    if not revision:
        logger.warning(f"Empty revision ref in {refs_main_path}")
        return None

    snapshot_path = os.path.abspath(os.path.join(model_cache_dir, "snapshots", revision))
    if not os.path.isdir(snapshot_path):
        logger.warning(f"Snapshot directory not found: {snapshot_path}")
        return None

    if not validate_model_snapshot(snapshot_path):
        logger.warning(
            f"Snapshot directory missing required model configuration or weights: {snapshot_path}"
        )
        return None

    return snapshot_path


def _get_rerank_timeout_ms() -> int:
    try:
        from app.config import settings
        return int(getattr(settings, "RAG_RERANK_TIMEOUT_MS", 1200))
    except Exception:
        return int(os.getenv("RAG_RERANK_TIMEOUT_MS", "1200"))


class BaseReranker:
    async def rerank_async(
        self,
        query: str,
        chunks_with_scores: List[Tuple[Dict[str, Any], float]],
        top_n: int = 3,
    ) -> List[Tuple[Dict[str, Any], float]]:
        raise NotImplementedError()

    def rerank(
        self,
        query: str,
        chunks_with_scores: List[Tuple[Dict[str, Any], float]],
        top_n: int = 3,
    ) -> List[Tuple[Dict[str, Any], float]]:
        raise NotImplementedError()


class BGEReranker(BaseReranker):
    """
    Async BGE CrossEncoder reranker with intent-specific calibration.
    """

    _model_instance = None
    _failed_loading = False
    _init_lock = threading.Lock()

    # Expose resolution helpers on class
    get_hf_model_dir_name = staticmethod(get_hf_model_dir_name)
    validate_model_snapshot = staticmethod(validate_model_snapshot)
    resolve_local_model_snapshot = staticmethod(resolve_local_model_snapshot)

    @classmethod
    def reset_singleton(cls) -> None:
        """Reset cached singleton state (primarily for testing)."""
        global _default_reranker
        with cls._init_lock:
            cls._model_instance = None
            cls._failed_loading = False
            _default_reranker = None

    def __init__(
        self,
        model_name: str = DEFAULT_RERANKER_MODEL_NAME,
        cache_dir: str = DEFAULT_MODEL_CACHE_DIR,
    ) -> None:
        self.model_name = model_name
        self.cache_dir = cache_dir
        self.enabled = False

        self.cache: Dict[Tuple[str, str], float] = {}
        self.cache_lock = threading.Lock()
        self.cache_max_size = 1000

        self.recent_latencies: List[float] = []
        self.latency_lock = threading.Lock()

        with BGEReranker._init_lock:
            if not BGEReranker._failed_loading and BGEReranker._model_instance is None:
                try:
                    logger.info(
                        f"Initializing CrossEncoder reranker: {model_name} "
                        f"(cache_dir={cache_dir})"
                    )
                    snapshot_path = resolve_local_model_snapshot(
                        model_name=model_name,
                        cache_dir=cache_dir,
                    )

                    if not snapshot_path:
                        logger.warning(
                            f"No valid local snapshot found for CrossEncoder ({model_name}) "
                            f"in cache ({cache_dir}). Falling back to hybrid retrieval scores."
                        )
                        BGEReranker._failed_loading = True
                        BGEReranker._model_instance = None
                    else:
                        logger.info(
                            f"Loading CrossEncoder reranker from local snapshot: {snapshot_path} "
                            "with local_files_only=True"
                        )
                        from sentence_transformers import CrossEncoder

                        hf_token = os.getenv("HF_TOKEN") or None
                        kwargs = {"max_length": 256}
                        if hf_token:
                            kwargs["token"] = hf_token

                        BGEReranker._model_instance = CrossEncoder(
                            snapshot_path,
                            local_files_only=True,
                            **kwargs,
                        )
                        logger.info("CrossEncoder reranker loaded from local snapshot.")

                        # Startup warm-up so first query doesn't suffer cold-start latency
                        try:
                            BGEReranker._model_instance.predict(
                                [("warmup query", "warmup document")],
                                max_length=256,
                                batch_size=1,
                                show_progress_bar=False
                            )
                            logger.info("CrossEncoder reranker warm-up completed.")
                        except Exception as e:
                            logger.debug(f"CrossEncoder warm-up skipped: {e}")

                except Exception as e:
                    logger.warning(
                        f"Failed to load CrossEncoder ({model_name}): {e}. "
                        "Falling back to hybrid retrieval scores."
                    )
                    BGEReranker._failed_loading = True
                    BGEReranker._model_instance = None

        if BGEReranker._model_instance is not None:
            self.enabled = True
            self.model = BGEReranker._model_instance
        else:
            self.enabled = False
            self.model = None

    def _get_adaptive_timeout(self) -> float:
        static_budget_s = _get_rerank_timeout_ms() / 1000.0
        with self.latency_lock:
            if not self.recent_latencies or len(self.recent_latencies) < 3:
                return static_budget_s
            avg_ms = sum(self.recent_latencies) / len(self.recent_latencies)
            adaptive_s = (avg_ms * 1.8) / 1000.0
            return max(0.200, min(static_budget_s, adaptive_s))

    def _record_latency(self, elapsed_ms: float) -> None:
        with self.latency_lock:
            self.recent_latencies.append(elapsed_ms)
            if len(self.recent_latencies) > 20:
                self.recent_latencies.pop(0)

    @classmethod
    def calibrate_confidence(
        cls,
        reranked_chunks: List[Tuple[Dict[str, Any], float]],
        intent_path: str = "",
        query_type: str = "factual"
    ) -> float:
        """
        Multi-factor confidence calibration:
        Primary signal: Top-1 CrossEncoder semantic score (80% weight).
        Complementary candidate support: Multiple strong candidates reinforce confidence.
        Source authority: Supporting verification signal (15% weight).
        """
        if not reranked_chunks:
            return 0.0

        top_chunk, top_score = reranked_chunks[0]
        second_score = reranked_chunks[1][1] if len(reranked_chunks) > 1 else 0.0

        meta = top_chunk.get("metadata", {})
        auth = float(meta.get("source_authority", 50)) / 100.0

        # Primary baseline is the top CrossEncoder relevance score (80% weight)
        # Complementary reinforcement if second candidate is also strong
        if len(reranked_chunks) > 1 and second_score >= 0.52:
            multi_candidate_bonus = min(0.08, (second_score - 0.50) * 0.20)
        else:
            multi_candidate_bonus = 0.0

        try:
            from app.config import settings
            calib_enabled = getattr(settings, "ENABLE_RERANKER_SCORE_CALIBRATION", True)
        except Exception:
            calib_enabled = os.getenv("ENABLE_RERANKER_SCORE_CALIBRATION", "true").lower() in ("true", "1", "yes")

        if calib_enabled and top_score < 0.50:
            # Source authority must not artificially inflate weak relevance matches.
            # Invariant: calibrated_score <= raw_score for weak matches (top_score < 0.50).
            composite = min(top_score, (top_score * 0.80) + (auth * 0.15 * (top_score / 0.50)))
            composite = min(composite, top_score)
        else:
            composite = (top_score * 0.80) + (auth * 0.15) + multi_candidate_bonus

        intent_lower = intent_path.lower()
        if "location" in intent_lower or "fees" in intent_lower:
            if auth >= 0.80 and top_score >= 0.50:
                composite = max(composite, 0.90)
        elif intent_lower.startswith("technical"):
            if top_score >= 0.60:
                composite = max(composite, 0.85)
            elif top_score < 0.45:
                composite = min(composite, 0.40)
        elif query_type == "LIST_ALL":
            if len(reranked_chunks) < 3 and top_score < 0.60:
                composite = min(composite, 0.55)

        if calib_enabled and top_score < 0.50:
            composite = min(composite, top_score)

        return round(max(0.0, min(1.0, composite)), 4)

    @classmethod
    def calculate_multi_factor_score(
        cls,
        reranker_score: float,
        dense_score: float,
        lexical_score: float,
        entity_match_score: float,
        source_authority: int,
        is_current: bool = True,
        effective_from: str = "2026-01-01",
        redundancy_penalty: float = 0.0
    ) -> float:
        """
        Calibrated normalized multi-factor scoring formula:
        final_score = (
            0.45 * reranker
            + 0.20 * dense
            + 0.15 * lexical
            + 0.10 * entity_match
            + 0.05 * authority
            + 0.05 * freshness
            - redundancy_penalty
        )
        """
        auth_score = min(1.0, max(0.0, float(source_authority) / 100.0))
        freshness_score = 1.0 if is_current else 0.2

        final = (
            0.45 * float(reranker_score)
            + 0.20 * float(dense_score)
            + 0.15 * float(lexical_score)
            + 0.10 * float(entity_match_score)
            + 0.05 * float(auth_score)
            + 0.05 * float(freshness_score)
            - float(redundancy_penalty)
        )
        return round(max(0.0, min(1.0, final)), 4)

    @staticmethod
    def _normalize_score(score_val: float) -> float:
        """
        Calibrates BGE CrossEncoder raw logits into a clean [0.0, 1.0] confidence score.
        bge-reranker-base raw logits typically range from -6.0 to +6.0, where 0.0 is the
        decision boundary and positive logits indicate high semantic relevance.
        """
        try:
            from app.config import settings
            calib_enabled = getattr(settings, "ENABLE_RERANKER_SCORE_CALIBRATION", True)
        except Exception:
            calib_enabled = os.getenv("ENABLE_RERANKER_SCORE_CALIBRATION", "true").lower() in ("true", "1", "yes")

        if score_val < -10.0:
            return 0.0
        elif score_val > 10.0:
            return 1.0

        if calib_enabled:
            # Calibrated centering & temperature scaling:
            # - Weak / neutral candidates (logits around 0.0) map to ~0.38 (below relevance threshold 0.505)
            # - Irrelevant candidates (logits < -2.0) map to < 0.15
            # - Moderately relevant candidates (logits 1.0 - 2.0) map to 0.54 - 0.70
            # - Highly relevant candidates (logits >= 3.5) map to >= 0.86
            # Cleanly separates score distribution across [0.1, 0.9] without artificial clustering at 0.5000
            centered_logit = (score_val - 0.75) / 1.50
            return round(1.0 / (1.0 + math.exp(-centered_logit)), 4)
        else:
            # Legacy uncalibrated temperature sigmoid: score_val=0.0 -> 0.50, +1.5 -> 0.75, +3.0 -> 0.90
            return round(1.0 / (1.0 + math.exp(-score_val / 1.35)), 4)

    async def rerank_async(
        self,
        query: str,
        chunks_with_scores: List[Tuple[Dict[str, Any], float]],
        top_n: int = 3,
        intent_path: str = "",
    ) -> List[Tuple[Dict[str, Any], float]]:
        if not chunks_with_scores:
            return []

        # Single candidate logging
        if len(chunks_with_scores) == 1:
            logger.info(f"EVIDENCE_SUFFICIENT_SINGLE_CHUNK | candidate_count=1 | query={query!r}")

        # Deduplicate & cap candidates (max 2 per document, Jaccard near-duplicate filter)
        deduped_candidates: List[Tuple[Dict[str, Any], float]] = []
        seen_docs: Dict[str, int] = {}
        for item in chunks_with_scores:
            chunk = item[0]
            doc_name = chunk.get("metadata", {}).get("document", "unknown")
            if seen_docs.get(doc_name, 0) >= 2:
                continue
            
            # Near duplicate check against already accepted candidates
            text = chunk.get("text", "").lower()
            is_dupe = False
            words1 = set(text.split())
            for acc_chunk, _ in deduped_candidates:
                words2 = set(acc_chunk.get("text", "").lower().split())
                if words1 and words2 and len(words1 & words2) / len(words1 | words2) > 0.75:
                    is_dupe = True
                    break
            if is_dupe:
                continue
            
            seen_docs[doc_name] = seen_docs.get(doc_name, 0) + 1
            deduped_candidates.append(item)

        chunks_with_scores = deduped_candidates

        # Truncate candidates to top 8 for CPU/latency efficiency (Fix 5: hit@8=90% recall, p95 <= 415ms)
        if len(chunks_with_scores) > 8:
            chunks_with_scores = sorted(chunks_with_scores, key=lambda x: x[1], reverse=True)[:8]

        if not self.enabled or self.model is None:
            return self._hybrid_fallback(chunks_with_scores, top_n)

        reranked = []
        uncached_items = []

        with self.cache_lock:
            for item in chunks_with_scores:
                chunk = item[0]
                cache_key = (query, chunk.get("text", ""))
                if cache_key in self.cache:
                    c_score = self.cache[cache_key]
                    chunk.setdefault("metadata", {})["reranker_score"] = c_score
                    reranked.append((chunk, c_score))
                else:
                    uncached_items.append(item)

        if not uncached_items:
            reranked.sort(key=lambda x: x[1], reverse=True)
            top = reranked[:top_n]
            candidate_summary = [
                f"{item[0].get('metadata', {}).get('document', 'doc')}:{item[0].get('metadata', {}).get('chunk_id', 'id')}(score={item[1]:.4f})"
                for item in reranked
            ]
            logger.info(f"RERANKED_CANDIDATES_SCORED | total_candidates={len(reranked)} | top_n={len(top)} | candidates={candidate_summary}")
            return top

        # Hard timeout budget capped at RAG_RERANK_TIMEOUT_MS (default 1200ms) with fast pass-through
        timeout_budget_s = _get_rerank_timeout_ms() / 1000.0
        timeout_sec = min(timeout_budget_s, max(0.200, self._get_adaptive_timeout()))
        start_time = time.time()
        new_cache_entries = {}

        try:
            pairs = [(query, item[0].get("text", "")) for item in uncached_items]
            model = self.model

            def _predict_with_timing(pairs_to_predict):
                return model.predict(pairs_to_predict, max_length=256, batch_size=8, show_progress_bar=False)

            loop = asyncio.get_running_loop()
            scores = await asyncio.wait_for(
                loop.run_in_executor(
                    _RERANK_POOL,
                    lambda: _predict_with_timing(pairs)
                ),
                timeout=timeout_sec
            )

            for idx, score in enumerate(scores):
                chunk, _ = uncached_items[idx]
                norm_score = self._normalize_score(float(score))
                chunk.setdefault("metadata", {})["reranker_score"] = norm_score
                chunk["reranker_score"] = norm_score
                reranked.append((chunk, norm_score))
                new_cache_entries[(query, chunk.get("text", ""))] = norm_score

            with self.cache_lock:
                self.cache.update(new_cache_entries)
                if len(self.cache) > self.cache_max_size:
                    num_to_remove = len(self.cache) - self.cache_max_size
                    for _ in range(num_to_remove):
                        if self.cache:
                            self.cache.pop(next(iter(self.cache)))

            reranked.sort(key=lambda x: x[1], reverse=True)
            top = reranked[:top_n]
            self._record_latency((time.time() - start_time) * 1000.0)
            
            candidate_summary = [
                f"{item[0].get('metadata', {}).get('document', 'doc')}:{item[0].get('metadata', {}).get('chunk_id', 'id')}(score={item[1]:.4f})"
                for item in reranked
            ]
            logger.info(f"RERANKED_CANDIDATES_SCORED | total_candidates={len(reranked)} | top_n={len(top)} | candidates={candidate_summary}")
            return top

        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                f"RERANKER_TIMEOUT_FALLBACK_RRF | timeout_budget_ms={_get_rerank_timeout_ms()} | "
                f"candidates={len(chunks_with_scores)} | action=fast_passthrough_rrf"
            )
            return self._hybrid_fallback(chunks_with_scores, top_n)
        except Exception as e:
            logger.warning(f"RERANK_TIMEOUT_OR_ERROR | error={e} | falling back to hybrid scores")
            return self._hybrid_fallback(chunks_with_scores, top_n)

    def rerank(
        self,
        query: str,
        chunks_with_scores: List[Tuple[Dict[str, Any], float]],
        top_n: int = 3,
    ) -> List[Tuple[Dict[str, Any], float]]:
        if not chunks_with_scores:
            return []
        if self.enabled and self.model is not None:
            try:
                pairs = [(query, item[0].get("text", "")) for item in chunks_with_scores[:8]]
                scores = self.model.predict(pairs, max_length=256, batch_size=8, show_progress_bar=False)
                reranked = []
                for idx, score in enumerate(scores):
                    chunk, _ = chunks_with_scores[idx]
                    norm_score = self._normalize_score(float(score))
                    chunk.setdefault("metadata", {})["reranker_score"] = norm_score
                    reranked.append((chunk, norm_score))
                reranked.sort(key=lambda x: x[1], reverse=True)
                top = reranked[:top_n]
                candidate_summary = [
                    f"{item[0].get('metadata', {}).get('document', 'doc')}:{item[0].get('metadata', {}).get('chunk_id', 'id')}(score={item[1]:.4f})"
                    for item in reranked
                ]
                logger.info(f"RERANKED_CANDIDATES_SCORED | total_candidates={len(reranked)} | top_n={len(top)} | candidates={candidate_summary}")
                return top
            except Exception as e:
                logger.error(f"RERANK_SYNC_ERROR | error={e}")

        return self._hybrid_fallback(chunks_with_scores, top_n)

    def _hybrid_fallback(
        self,
        chunks_with_scores: List[Tuple[Dict[str, Any], float]],
        top_n: int = 3,
    ) -> List[Tuple[Dict[str, Any], float]]:
        for chunk, score in chunks_with_scores:
            chunk.setdefault("metadata", {}).setdefault("reranker_score", score)
        sorted_chunks = sorted(chunks_with_scores, key=lambda x: x[1], reverse=True)
        top = sorted_chunks[:top_n]
        candidate_summary = [
            f"{item[0].get('metadata', {}).get('document', 'doc')}:{item[0].get('metadata', {}).get('chunk_id', 'id')}(score={item[1]:.4f})"
            for item in sorted_chunks
        ]
        logger.info(f"RERANKED_CANDIDATES_HYBRID | total_candidates={len(sorted_chunks)} | top_n={len(top)} | candidates={candidate_summary}")
        return top


_default_reranker: Optional[BGEReranker] = None


def get_reranker() -> BGEReranker:
    global _default_reranker
    if _default_reranker is None:
        _default_reranker = BGEReranker()
    return _default_reranker