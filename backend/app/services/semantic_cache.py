"""
SemanticResponseCache — CACHE-1, CACHE-2, CACHE-3

Embedding-based semantic similarity cache for AI responses.
Eliminates LLM calls for repetitive questions (e.g., "What are the fees?").

Pipeline:
  User Question → Embedding → Similarity Search → Hit (>0.95) → Return Cache
                                                 → Miss → LLM Call → Store

Architecture:
  - In-memory with optional disk persistence (cache.json)
  - Cosine similarity via numpy dot product on normalized vectors
  - LRU eviction at MAX_ENTRIES (default 500)
  - TTL expiry per entry (default 6 hours)
  - Separate cache_hit_ratio metric for observability

CACHE-3: All metrics are exposed via get_cache_metrics().
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

_CACHE_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "cache", "semantic_cache.json")
_SIMILARITY_THRESHOLD = 0.95
_MAX_ENTRIES = 500
_TTL_SECONDS = 6 * 3600  # 6 hours


@dataclass
class CacheEntry:
    question: str
    response: str
    embedding: List[float]
    created_at: float
    intent_path: str = ""
    query_type: str = ""
    hit_count: int = 0
    kb_version: str = ""
    expires_at: float = field(default_factory=lambda: time.time() + _TTL_SECONDS)

    def is_expired(self) -> bool:
        return time.time() > self.expires_at

    def to_dict(self) -> Dict[str, Any]:
        # Normalize embedding: numpy arrays are NOT JSON-serializable.
        # Always convert to a plain Python list before serialization.
        embedding_list = (
            self.embedding.tolist()
            if hasattr(self.embedding, "tolist")
            else list(self.embedding)
        )
        return {
            "question": self.question,
            "response": self.response,
            "embedding": embedding_list,
            "created_at": self.created_at,
            "intent_path": self.intent_path,
            "query_type": self.query_type,
            "hit_count": self.hit_count,
            "kb_version": self.kb_version,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "CacheEntry":
        return cls(
            question=d["question"],
            response=d["response"],
            embedding=d["embedding"],
            created_at=d["created_at"],
            intent_path=d.get("intent_path", ""),
            query_type=d.get("query_type", ""),
            hit_count=d.get("hit_count", 0),
            kb_version=d.get("kb_version", ""),
            expires_at=d.get("expires_at", time.time() + _TTL_SECONDS),
        )


class SemanticResponseCache:
    """
    Embedding-based semantic cache.
    Thread-safe for asyncio (single-threaded event loop).
    """

    def __init__(
        self,
        threshold: float = _SIMILARITY_THRESHOLD,
        max_entries: int = _MAX_ENTRIES,
        ttl_seconds: int = _TTL_SECONDS,
        persist_path: Optional[str] = None,
    ) -> None:
        self.threshold = threshold
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self.persist_path = persist_path or _CACHE_PATH

        self._entries: List[CacheEntry] = []
        self._hits: int = 0
        self._misses: int = 0
        self._total_lookups: int = 0

        self._load_from_disk()

    @property
    def kb_version(self) -> str:
        return os.getenv("KB_VERSION", "7.3.0-followup-reactivation")

    # ── Persistence ───────────────────────────────────────────────────────

    def _load_from_disk(self) -> None:
        try:
            current_kb = os.getenv("KB_VERSION", "7.3.0-followup-reactivation")
            if os.path.exists(self.persist_path):
                with open(self.persist_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                entries = []
                for item in data.get("entries", []):
                    entry = CacheEntry.from_dict(item)
                    if not entry.is_expired():
                        # If entry has a kb_version that does not match current KB, invalidate it
                        if entry.kb_version and entry.kb_version != current_kb:
                            continue
                        entries.append(entry)
                self._entries = entries[-self.max_entries:]
                logger.info(f"[SEMANTIC_CACHE_LOADED] | entries={len(self._entries)} | kb_version={current_kb}")
        except Exception as e:
            logger.warning(f"[SEMANTIC_CACHE_LOAD_ERROR] | error={e}")
            self._entries = []

    def _save_to_disk(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.persist_path), exist_ok=True)
            data = {"entries": [e.to_dict() for e in self._entries]}
            with open(self.persist_path, "w", encoding="utf-8") as f:
                json.dump(data, f)
        except Exception as e:
            logger.warning(f"[SEMANTIC_CACHE_SAVE_ERROR] | error={e}")

    # ── Cosine similarity ─────────────────────────────────────────────────

    @staticmethod
    def _cosine_similarity(a: List[float], b: List[float]) -> float:
        """Compute cosine similarity between two embedding vectors."""
        try:
            va = np.array(a, dtype=np.float32)
            vb = np.array(b, dtype=np.float32)
            norm_a = np.linalg.norm(va)
            norm_b = np.linalg.norm(vb)
            if norm_a == 0 or norm_b == 0:
                return 0.0
            return float(np.dot(va, vb) / (norm_a * norm_b))
        except Exception:
            return 0.0

    # ── Public API ────────────────────────────────────────────────────────

    def get_entry_intent(self, question_embedding: List[float]) -> str:
        """Returns the intent_path of the cache entry matching the given embedding if above threshold."""
        best_score = 0.0
        best_entry: Optional[CacheEntry] = None
        for entry in self._entries:
            score = self._cosine_similarity(question_embedding, entry.embedding)
            if score > best_score:
                best_score = score
                best_entry = entry
        if best_score >= self.threshold and best_entry is not None:
            return best_entry.intent_path
        return ""

    def lookup(
        self,
        question_embedding: List[float],
        intent_path: str = "",
        query_type: str = ""
    ) -> Tuple[Optional[str], float]:
        """
        Search cache for a semantically similar question with intent/query-type compatibility.
        """
        self._total_lookups += 1
        self._evict_expired()

        best_score = 0.0
        best_entry: Optional[CacheEntry] = None

        current_kb = os.getenv("KB_VERSION", "7.3.0-followup-reactivation")

        for entry in self._entries:
            # Invalidate cache if knowledge version has changed
            if entry.kb_version and entry.kb_version != current_kb:
                continue
            # Prevent domain cache matches for identity/conversational queries
            if query_type in ("identity", "greeting") and entry.query_type and entry.query_type not in ("identity", "greeting"):
                continue
            if intent_path in ("SUPPORT.company", "SUPPORT.greeting") and entry.intent_path and not entry.intent_path.startswith("SUPPORT."):
                continue
            # Intent family compatibility check: if both have explicit intents from different top-level families, do not cross-match
            if intent_path and entry.intent_path and "." in intent_path and "." in entry.intent_path:
                cur_family = intent_path.split(".")[0]
                entry_family = entry.intent_path.split(".")[0]
                if cur_family != entry_family and cur_family not in ("GENERAL", "SUPPORT"):
                    continue

            score = self._cosine_similarity(question_embedding, entry.embedding)
            if score > best_score:
                best_score = score
                best_entry = entry

        if best_score >= self.threshold and best_entry is not None:
            best_entry.hit_count += 1
            self._hits += 1
            logger.info(
                f"[SEMANTIC_CACHE_HIT] | similarity={best_score:.4f} | "
                f"question_preview={best_entry.question[:50]!r} | cached_intent={best_entry.intent_path}"
            )
            return best_entry.response, best_score

        self._misses += 1
        return None, best_score

    def insert(
        self,
        question: str,
        question_embedding: List[float],
        response: str,
        intent_path: str = "",
        query_type: str = "",
        quality_passed: bool = True,
        coverage_status: str = "COMPLETE",
        unsupported_claims: int = 0,
        contradictions: int = 0,
        security_decision: str = "ALLOW",
    ) -> bool:
        """
        Store a question-response pair with its embedding and intent metadata.
        Strict Phase 14 validation: Caches ONLY responses with:
          quality_passed=True
          coverage=COMPLETE
          unsupported_claims=0
          contradictions=0
          security=ALLOW
        """
        if not quality_passed:
            logger.info("[SEMANTIC_CACHE_SKIP_INSERT] | reason=quality_not_passed")
            return False
        if coverage_status != "COMPLETE":
            logger.info(f"[SEMANTIC_CACHE_SKIP_INSERT] | reason=coverage_incomplete ({coverage_status})")
            return False
        if unsupported_claims > 0:
            logger.info(f"[SEMANTIC_CACHE_SKIP_INSERT] | reason=unsupported_claims_present ({unsupported_claims})")
            return False
        if contradictions > 0:
            logger.info(f"[SEMANTIC_CACHE_SKIP_INSERT] | reason=contradictions_present ({contradictions})")
            return False
        if security_decision not in ("ALLOW", "BENIGN", None):
            logger.info(f"[SEMANTIC_CACHE_SKIP_INSERT] | reason=security_decision_not_allow ({security_decision})")
            return False

        # Normalize incoming embedding to a plain Python list.
        if hasattr(question_embedding, "tolist"):
            question_embedding = question_embedding.tolist()
        elif not isinstance(question_embedding, list):
            question_embedding = list(question_embedding)

        # Check if we already have a near-identical entry
        existing_response, score = self.lookup(question_embedding, intent_path=intent_path, query_type=query_type)
        if existing_response and score >= 0.99:
            logger.debug("[SEMANTIC_CACHE_SKIP_INSERT] | reason=near_identical_entry_exists")
            return False

        # ── Phase 11 fix: use self.kb_version property (was referencing undefined `current_kb`) ──
        current_kb_version = self.kb_version

        entry = CacheEntry(
            question=question[:200],
            response=response,
            embedding=question_embedding,
            created_at=time.time(),
            intent_path=intent_path,
            query_type=query_type,
            kb_version=current_kb_version,
            expires_at=time.time() + self.ttl_seconds,
        )
        self._entries.append(entry)

        # LRU eviction (was dead code after premature `return True` — now correctly placed)
        if len(self._entries) > self.max_entries:
            # Remove least-recently-used (lowest hit count among oldest)
            self._entries.sort(key=lambda e: (e.hit_count, e.created_at))
            self._entries = self._entries[-self.max_entries:]

        # Async disk save
        try:
            import asyncio
            try:
                loop = asyncio.get_running_loop()
                if loop.is_running():
                    loop.run_in_executor(None, self._save_to_disk)
                else:
                    import threading
                    threading.Thread(target=self._save_to_disk, daemon=True).start()
            except RuntimeError:
                import threading
                threading.Thread(target=self._save_to_disk, daemon=True).start()
        except Exception:
            self._save_to_disk()

        logger.info(
            f"[SEMANTIC_CACHE_INSERT] | question_preview={question[:50]!r} | "
            f"kb_version={current_kb_version} | total_entries={len(self._entries)} | "
            f"cache_insert_status=SUCCESS"
        )
        return True

    def _evict_expired(self) -> None:
        """Remove expired entries."""
        before = len(self._entries)
        self._entries = [e for e in self._entries if not e.is_expired()]
        evicted = before - len(self._entries)
        if evicted > 0:
            logger.debug(f"[SEMANTIC_CACHE_EVICT] | evicted={evicted}")

    def get_metrics(self) -> Dict[str, Any]:
        """CACHE-3: Return cache observability metrics."""
        total = self._hits + self._misses
        hit_ratio = self._hits / total if total > 0 else 0.0
        return {
            "cache_entries": len(self._entries),
            "cache_hits": self._hits,
            "cache_misses": self._misses,
            "cache_hit_ratio": round(hit_ratio, 4),
            "total_lookups": self._total_lookups,
            "threshold": self.threshold,
            "max_entries": self.max_entries,
        }

    def clear(self) -> None:
        """Clear all cache entries."""
        self._entries = []
        self._hits = 0
        self._misses = 0
        self._total_lookups = 0
        self._save_to_disk()
        logger.info("[SEMANTIC_CACHE_CLEARED]")


# ── Module-level singleton ─────────────────────────────────────────────────────

_semantic_cache_instance: Optional[SemanticResponseCache] = None


def get_semantic_cache() -> SemanticResponseCache:
    global _semantic_cache_instance
    if _semantic_cache_instance is None:
        _semantic_cache_instance = SemanticResponseCache()
    return _semantic_cache_instance
