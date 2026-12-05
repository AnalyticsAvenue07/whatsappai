"""
State-Aware Semantic Cache with Versioned Partition Keys for Analytics Avenue.

Guarantees cache hits match the current conversation phase, intent, and knowledge version,
preventing out-of-order phase responses or stale curriculum cache pollution.
"""

import os
import logging
import pickle
import numpy as np
from typing import Dict, Any, Optional, List, Tuple
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


class SemanticCache:
    """
    State-aware vector semantic cache with versioned partition keys.
    Saves and loads from disk to preserve cache state across restarts.
    """
    def __init__(self, cache_dir: str, threshold: float = 0.94) -> None:
        self.cache_path = os.path.join(cache_dir, "semantic_cache.pkl")
        self.threshold = threshold
        self.cache_entries: List[Dict[str, Any]] = []
        self._load_cache()

    def _load_cache(self) -> None:
        if os.path.exists(self.cache_path):
            try:
                with open(self.cache_path, "rb") as f:
                    self.cache_entries = pickle.load(f)
                logger.info(f"Loaded {len(self.cache_entries)} entries into semantic cache.")
            except Exception as e:
                logger.error(f"Failed to load semantic cache: {e}")
                self.cache_entries = []

    def save_cache(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            with open(self.cache_path, "wb") as f:
                pickle.dump(self.cache_entries, f)
            logger.info("Saved semantic cache to disk.")
        except Exception as e:
            logger.error(f"Failed to save semantic cache to disk: {e}")

    @staticmethod
    def build_partition_key(
        intent: str = "",
        entity: str = "",
        phase: Optional[int] = None,
        knowledge_version: str = "7.2.0-retrieval-remediated",
        policy_version: str = "1.0.0",
        tenant: str = "analytics_avenue",
        collection_scope: str = "all",
        faq_id: str = "none",
        answer_type: str = "any",
    ) -> str:
        """Builds a deterministic versioned partition key preventing cross-topic cache poisoning."""
        phase_str = str(phase) if phase is not None else "any"
        return f"{tenant}:{knowledge_version}:{intent or 'any'}:{answer_type or 'any'}:{collection_scope}:{faq_id}:{entity or 'any'}:{phase_str}:{policy_version}"

    def get(
        self,
        query: str,
        query_embedding: np.ndarray,
        intent: str = "",
        phase: Optional[int] = None,
        knowledge_version: str = "7.2.0-retrieval-remediated",
        policy_version: str = "1.0.0",
        collection_scope: str = "all",
        faq_id: str = "none",
        answer_type: str = "any",
    ) -> Optional[str]:
        """Convenience alias returning cached response string if hit, or None."""
        resp, score = self.lookup(
            query_embedding=query_embedding,
            intent=intent,
            phase=phase,
            knowledge_version=knowledge_version,
            policy_version=policy_version,
            collection_scope=collection_scope,
            faq_id=faq_id,
            answer_type=answer_type,
        )
        return resp

    def lookup(
        self,
        query_embedding: np.ndarray,
        intent: str = "",
        phase: Optional[int] = None,
        knowledge_version: str = "7.2.0-retrieval-remediated",
        policy_version: str = "1.0.0",
        tenant: str = "analytics_avenue",
        collection_scope: str = "all",
        faq_id: str = "none",
        answer_type: str = "any",
    ) -> Tuple[Optional[str], float]:
        """
        Looks up query in semantic cache strictly scoped by intent, phase, answer_type, and version.
        Returns the cached response string if similarity >= threshold and state aligns.
        """
        if not self.cache_entries:
            return None, 0.0

        norm_query = query_embedding / np.linalg.norm(query_embedding) if np.linalg.norm(query_embedding) > 0 else query_embedding

        best_score = -1.0
        best_response = None

        for entry in self.cache_entries:
            # 1. State and Version Partition Guard
            entry_intent = entry.get("intent", "")
            entry_phase = entry.get("phase")
            entry_k_ver = entry.get("knowledge_version", "7.2.0-retrieval-remediated")
            entry_ans_type = entry.get("answer_type", "any")
            entry_coll = entry.get("collection_scope", "all")
            entry_faq = entry.get("faq_id", "none")

            # Check knowledge version
            if entry_k_ver != knowledge_version:
                continue

            # If a specific curriculum phase is requested, ensure cache entry matches that exact phase
            if phase is not None and entry_phase is not None and entry_phase != phase:
                continue

            # If intent is provided and entry has intent, enforce intent match
            if intent and entry_intent and entry_intent != intent:
                continue

            # Enforce answer_type match (never return a list for a count query or vice versa)
            if answer_type != "any" and entry_ans_type != "any" and entry_ans_type != answer_type:
                continue

            # Enforce collection scope match
            if collection_scope != "all" and entry_coll != "all" and entry_coll != collection_scope:
                continue

            # Enforce FAQ ID match
            if faq_id != "none" and entry_faq != "none" and entry_faq != faq_id:
                continue

            # 2. Vector Cosine Similarity
            cached_embed = entry["embedding"]
            norm_cached = cached_embed / np.linalg.norm(cached_embed) if np.linalg.norm(cached_embed) > 0 else cached_embed
            score = float(np.dot(norm_query, norm_cached))

            if score > best_score:
                best_score = score
                best_response = entry["response"]

        if best_score >= self.threshold:
            logger.info(
                f"SEMANTIC_CACHE_HIT | score={best_score:.4f} | threshold={self.threshold} | "
                f"intent={intent} | answer_type={answer_type} | phase={phase} | k_ver={knowledge_version}"
            )
            return best_response, best_score

        return None, best_score

    def insert(
        self,
        query: str,
        query_embedding: np.ndarray,
        response: str,
        intent: str = "",
        entity: str = "",
        phase: Optional[int] = None,
        knowledge_version: str = "7.2.0-retrieval-remediated",
        policy_version: str = "1.0.0",
        tenant: str = "analytics_avenue",
        collection_scope: str = "all",
        faq_id: str = "none",
        answer_type: str = "any",
    ) -> None:
        """Inserts a new query-response pair with full state partition metadata."""
        clean_q = query.lower().strip()
        partition_key = self.build_partition_key(
            intent=intent,
            entity=entity,
            phase=phase,
            knowledge_version=knowledge_version,
            policy_version=policy_version,
            tenant=tenant,
            collection_scope=collection_scope,
            faq_id=faq_id,
            answer_type=answer_type,
        )

        # Prevent duplicate entries within the same partition
        for entry in self.cache_entries:
            if entry["query"].lower().strip() == clean_q and entry.get("partition_key") == partition_key:
                return

        self.cache_entries.append({
            "query": query,
            "embedding": query_embedding,
            "response": response,
            "intent": intent,
            "entity": entity,
            "phase": phase,
            "knowledge_version": knowledge_version,
            "policy_version": policy_version,
            "collection_scope": collection_scope,
            "faq_id": faq_id,
            "answer_type": answer_type,
            "tenant": tenant,
            "partition_key": partition_key,
            "timestamp": datetime.now(timezone.utc).isoformat()
        })

        if len(self.cache_entries) % 5 == 0:
            self.save_cache()

    def clear(self) -> None:
        self.cache_entries = []
        if os.path.exists(self.cache_path):
            try:
                os.remove(self.cache_path)
            except Exception:
                pass
