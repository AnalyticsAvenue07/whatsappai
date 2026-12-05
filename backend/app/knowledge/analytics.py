import logging
from typing import Dict, Any, List
from datetime import datetime, timezone
import json
import os

logger = logging.getLogger(__name__)

class KnowledgeAnalytics:
    """
    Tracks and records operational KMS analytics such as search counts,
    similarity scores, and fallback rates.
    """
    def __init__(self, analytics_dir: str) -> None:
        self.log_path = os.path.join(analytics_dir, "kms_analytics.json")
        self.stats = {
            "search_count": 0,
            "fallback_count": 0,
            "average_similarity": 0.0,
            "faq_hits": {},
            "chunk_hits": {},
            "collection_usage": {
                "organization": 0,
                "faq": 0,
                "email": 0,
                "whatsapp": 0
            },
            "recent_failed_queries": []
        }
        self._load_analytics()

    def _load_analytics(self) -> None:
        if os.path.exists(self.log_path):
            try:
                with open(self.log_path, "r") as f:
                    self.stats = json.load(f)
            except Exception as e:
                logger.error(f"Failed to load knowledge analytics: {e}")

    def save_analytics(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
            with open(self.log_path, "w") as f:
                json.dump(self.stats, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save knowledge analytics: {e}")

    def record_search(
        self,
        query: str,
        collection_used: List[str],
        hits_count: int,
        best_similarity: float,
        is_fallback: bool
    ) -> None:
        """Records metadata of a search operation."""
        self.stats["search_count"] = self.stats.get("search_count", 0) + 1
        
        # Track fallbacks
        if is_fallback:
            self.stats["fallback_count"] = self.stats.get("fallback_count", 0) + 1
            # Add to recent failed queries
            failed = self.stats.get("recent_failed_queries", [])
            failed.append({
                "query": query,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "similarity": best_similarity
            })
            # keep last 50
            self.stats["recent_failed_queries"] = failed[-50:]
            
        # Track average similarity
        total_sim = self.stats.get("average_similarity", 0.0) * (self.stats["search_count"] - 1) + best_similarity
        self.stats["average_similarity"] = total_sim / self.stats["search_count"]
        
        # Track collection usage
        usage = self.stats.get("collection_usage", {})
        for coll in collection_used:
            usage[coll] = usage.get(coll, 0) + 1
        self.stats["collection_usage"] = usage

        # Save stats periodically
        if self.stats["search_count"] % 10 == 0:
            self.save_analytics()

    def record_chunk_hit(self, text: str, collection: str) -> None:
        """Increment count for a specific chunk or FAQ text."""
        # Clean text to use as key
        key = text[:100].strip()
        if collection == "faq":
            hits = self.stats.setdefault("faq_hits", {})
            hits[key] = hits.get(key, 0) + 1
        else:
            hits = self.stats.setdefault("chunk_hits", {})
            hits[key] = hits.get(key, 0) + 1

    def get_summary(self) -> Dict[str, Any]:
        return self.stats
