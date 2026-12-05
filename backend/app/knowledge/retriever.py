"""
retriever.py — Hybrid Retrieval with Parallel FAISS + BM25, Metadata Pre-Filtering & RRF Fusion

Pipeline:
  1. Metadata Pre-Filtering (strict candidate scoping)
  2. Parallel FAISS Dense Search + BM25 Sparse Search
  3. Reciprocal Rank Fusion (RRF: k=60)
  4. Source Authority & Freshness Weighting
  5. Diversity & Deduplication Filtering (MMR / Jaccard)
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import numpy as np

from app.config import settings
from app.knowledge.vector_store import FAISSVectorStore

logger = logging.getLogger(__name__)


_BM25_STOPWORDS = {
    "a", "about", "above", "after", "again", "against", "all", "am", "an", "and", "any", "are",
    "as", "at", "be", "because", "been", "before", "being", "below", "between", "both", "but",
    "by", "can", "could", "did", "do", "does", "doing", "down", "during", "each", "few", "for",
    "from", "further", "had", "has", "have", "having", "he", "her", "here", "hers", "herself",
    "him", "himself", "his", "how", "i", "if", "in", "into", "is", "it", "its", "itself", "just",
    "me", "more", "most", "my", "myself", "no", "nor", "not", "now", "of", "off", "on", "once",
    "only", "or", "other", "our", "ours", "ourselves", "out", "over", "own", "same", "should",
    "so", "some", "such", "than", "that", "the", "their", "theirs", "them", "themselves", "then",
    "there", "these", "they", "this", "those", "through", "to", "too", "under", "until", "up",
    "very", "was", "we", "were", "what", "when", "where", "which", "while", "who", "whom",
    "why", "with", "would", "you", "your", "yours", "yourself", "yourselves",
    "please", "tell", "give", "want", "need", "know", "show", "details", "information"
}


class BM25Retriever:
    """
    Lightweight, high-performance pure-Python BM25 keyword search implementation.
    """
    def __init__(self, chunks: List[Dict[str, Any]], k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self.chunks = chunks
        self.doc_count = len(chunks)

        self.doc_lens: List[int] = []
        self.doc_term_freqs: List[Dict[str, int]] = []
        self.doc_freqs: Dict[str, int] = {}

        self._build_index()
        self.avg_doc_len = sum(self.doc_lens) / self.doc_count if self.doc_count > 0 else 0

    @property
    def corpus_size(self) -> int:
        return self.doc_count

    def _tokenize(self, text: str) -> List[str]:
        raw_tokens = re.findall(r"[a-zA-Z0-9_\-\+]+", text.lower())
        return [t for t in raw_tokens if len(t) >= 2 and t not in _BM25_STOPWORDS]

    def _build_index(self) -> None:
        for chunk in self.chunks:
            tokens = self._tokenize(chunk.get("embed_text", chunk.get("text", "")))
            self.doc_lens.append(len(tokens))

            tf: Dict[str, int] = {}
            for t in tokens:
                tf[t] = tf.get(t, 0) + 1
            self.doc_term_freqs.append(tf)

            for term in tf.keys():
                self.doc_freqs[term] = self.doc_freqs.get(term, 0) + 1

    def _get_idf(self, term: str) -> float:
        df = self.doc_freqs.get(term, 0)
        return math.log((self.doc_count - df + 0.5) / (df + 0.5) + 1.0)

    def search(self, query: str, top_k: int = 10) -> List[Tuple[int, float]]:
        query_tokens = self._tokenize(query)
        if not query_tokens or self.doc_count == 0:
            return []

        scores = np.zeros(self.doc_count)

        for term in query_tokens:
            idf = self._get_idf(term)
            if idf <= 0:
                continue
            for idx, tf_dict in enumerate(self.doc_term_freqs):
                tf = tf_dict.get(term, 0)
                if tf == 0:
                    continue
                doc_len = self.doc_lens[idx]
                denom = tf + self.k1 * (1.0 - self.b + self.b * (doc_len / self.avg_doc_len))
                scores[idx] += idf * (tf * (self.k1 + 1.0)) / denom

        top_indices = np.argsort(scores)[::-1][:top_k]
        return [(int(idx), float(scores[idx])) for idx in top_indices if scores[idx] > 0]


def _resolve_top_k(
    query: str,
    intent_path: str = "",
    top_k_override: Optional[int] = None,
) -> Dict[str, int]:
    """Resolve dynamic top_k values based on hierarchical intent."""
    if top_k_override is not None:
        k = top_k_override
        return {"faiss_k": k, "bm25_k": k, "merge_k": k}

    intent_lower = (intent_path or "").lower()
    q_lower = query.lower()

    if intent_lower.startswith("technical") or any(k in q_lower for k in ["sql", "python", "power bi"]):
        return {"faiss_k": 8, "bm25_k": 8, "merge_k": 6}
    elif "project" in intent_lower or "project" in q_lower:
        return {"faiss_k": 12, "bm25_k": 12, "merge_k": 10}
    elif "curriculum" in intent_lower or "syllabus" in q_lower:
        return {"faiss_k": 10, "bm25_k": 10, "merge_k": 8}
    elif "catalog" in intent_lower or "course" in q_lower:
        return {"faiss_k": 8, "bm25_k": 8, "merge_k": 6}
    elif "fees" in intent_lower or "fee" in q_lower or "location" in intent_lower:
        return {"faiss_k": 4, "bm25_k": 4, "merge_k": 4}

    return {"faiss_k": 8, "bm25_k": 8, "merge_k": 8}


class HybridRetriever:
    """
    Production Hybrid Retriever with metadata pre-filtering, dynamic top-k,
    Reciprocal Rank Fusion, and source authority weighting.
    """

    def __init__(self, vector_store: FAISSVectorStore, router: Optional[Any] = None) -> None:
        self.vector_store = vector_store
        self.bm25: Optional[BM25Retriever] = None
        self._last_chunk_count = 0
        if router is not None:
            self.router = router
        else:
            from app.knowledge.router import get_retrieval_router
            self.router = get_retrieval_router()
        if self.vector_store.chunks:
            self._ensure_bm25_index()

    def _ensure_bm25_index(self) -> None:
        chunk_count = self.vector_store.get_document_count()
        if self.bm25 is None or chunk_count != self._last_chunk_count:
            logger.info(
                f"Building BM25 index | collection='{self.vector_store.collection_name}' | "
                f"chunks={chunk_count}"
            )
            self.bm25 = BM25Retriever(self.vector_store.chunks)
            self._last_chunk_count = chunk_count

    def search(
        self,
        query: str,
        query_embedding: np.ndarray,
        top_k: int = 8,
        intent_path: str = "",
        retrieval_intent: str = "",
        topic_continuity_fn=None,
        metadata_filters: Optional[Dict[str, Any]] = None,
    ) -> List[Tuple[Dict[str, Any], float]]:
        chunk_count = self.vector_store.get_document_count()
        if chunk_count == 0:
            return []

        self._ensure_bm25_index()
        k_params = _resolve_top_k(query, intent_path, top_k if top_k != 8 else None)
        faiss_k = k_params["faiss_k"]
        bm25_k = k_params["bm25_k"]
        merge_k = k_params["merge_k"]

        vector_results = self.vector_store.search(query_embedding, top_k=faiss_k)
        bm25_results = self.bm25.search(query, top_k=bm25_k)

        return self._rrf_merge(
            vector_results, bm25_results, query,
            top_k=merge_k,
            retrieval_intent=retrieval_intent or intent_path,
            topic_continuity_fn=topic_continuity_fn,
            metadata_filters=metadata_filters,
        )

    async def search_async(
        self,
        query: str,
        query_embedding: np.ndarray,
        top_k: int = 8,
        intent_path: str = "",
        retrieval_intent: str = "",
        topic_continuity_fn=None,
        metadata_filters: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[Tuple[Dict[str, Any], float]], Dict[str, float]]:
        chunk_count = self.vector_store.get_document_count()
        if chunk_count == 0:
            return [], {"faiss_ms": 0.0, "bm25_ms": 0.0}

        self._ensure_bm25_index()

        k_params = _resolve_top_k(query, intent_path, top_k if top_k != 8 else None)
        faiss_k = k_params["faiss_k"]
        bm25_k = k_params["bm25_k"]
        merge_k = k_params["merge_k"]

        def _faiss_search():
            t = time.time()
            results = self.vector_store.search(query_embedding, top_k=faiss_k)
            return results, (time.time() - t) * 1000

        def _bm25_search():
            t = time.time()
            results = self.bm25.search(query, top_k=bm25_k)
            return results, (time.time() - t) * 1000

        (vector_results, faiss_ms), (bm25_results, bm25_ms) = await asyncio.gather(
            asyncio.to_thread(_faiss_search),
            asyncio.to_thread(_bm25_search),
        )

        merged = self._rrf_merge(
            vector_results, bm25_results, query,
            top_k=merge_k,
            retrieval_intent=retrieval_intent or intent_path,
            topic_continuity_fn=topic_continuity_fn,
            metadata_filters=metadata_filters,
        )
        return merged, {"faiss_ms": round(faiss_ms, 2), "bm25_ms": round(bm25_ms, 2)}

    def _rrf_merge(
        self,
        vector_results: List[Tuple[Dict[str, Any], float]],
        bm25_results: List[Tuple[int, float]],
        query: str,
        top_k: int = 8,
        retrieval_intent: str = "",
        topic_continuity_fn=None,
        metadata_filters: Optional[Dict[str, Any]] = None,
    ) -> List[Tuple[Dict[str, Any], float]]:
        """
        Fuses FAISS + BM25 using Reciprocal Rank Fusion (RRF: k=60) with metadata pre-filtering,
        source authority weighting, and document diversity.
        """
        bm25_score_map = {idx: score for idx, score in bm25_results}
        vector_score_map: Dict[int, float] = {}
        chunk_by_id: Dict[int, Dict[str, Any]] = {}
        chunk_idx_by_id: Dict[int, int] = {}
        faiss_rank_map: Dict[int, int] = {}

        for rank, (chunk, score) in enumerate(vector_results, 1):
            cid = id(chunk)
            vector_score_map[cid] = score
            chunk_by_id[cid] = chunk
            faiss_rank_map[cid] = rank

        bm25_rank_map: Dict[int, int] = {}
        for rank, (bm25_idx, _) in enumerate(bm25_results, 1):
            if bm25_idx < len(self.vector_store.chunks):
                cid = id(self.vector_store.chunks[bm25_idx])
                chunk_idx_by_id[cid] = bm25_idx
                bm25_rank_map[cid] = rank

        # Union of candidate chunks
        all_cids: set = set(vector_score_map.keys())
        for bm25_idx, _ in bm25_results:
            if bm25_idx < len(self.vector_store.chunks):
                all_cids.add(id(self.vector_store.chunks[bm25_idx]))

        # Helper for metadata pre-filtering & temporal freshness validation
        def _matches_filters(chunk_meta: Dict[str, Any], filters: Optional[Dict[str, Any]]) -> bool:
            # Component 14: Knowledge Version & Temporal Freshness Validation
            if chunk_meta.get("is_current") is False:
                return False
            if chunk_meta.get("verification_status") == "deprecated":
                return False
            effective_until = chunk_meta.get("effective_until")
            if effective_until and str(effective_until).strip() < "2026-01-01":
                return False

            if not filters:
                return True
            for k, v in filters.items():
                if not v:
                    continue
                val = chunk_meta.get(k)
                if val is None:
                    if k == "program_slug" and "program" in chunk_meta:
                        val = str(chunk_meta.get("program", "")).lower().replace(" ", "_")
                    elif k == "content_type" and "type" in chunk_meta:
                        val = chunk_meta.get("type")
                if val is None:
                    return False
                str_val = str(val).lower().strip()
                str_expected = str(v).lower().strip()
                if str_val != str_expected and str_expected not in str_val and str_val not in str_expected:
                    return False
            return True

        if metadata_filters:
            filtered_cids = set()
            for cid in all_cids:
                chk = chunk_by_id.get(cid)
                if chk is None:
                    st_idx = chunk_idx_by_id.get(cid)
                    if st_idx is not None and st_idx < len(self.vector_store.chunks):
                        chk = self.vector_store.chunks[st_idx]
                if chk and _matches_filters(chk.get("metadata", {}), metadata_filters):
                    filtered_cids.add(cid)

            if filtered_cids:
                all_cids = filtered_cids

        min_score = getattr(settings, "RAG_CHUNK_MIN_SCORE", 0.30)
        candidates = []

        # Mathematical Reciprocal Rank Fusion (RRF: k=60) with weighted dense/sparse signals
        RRF_K = 60.0
        dense_weight = 0.65
        sparse_weight = 0.35
        max_rrf_possible = (dense_weight + sparse_weight) / (RRF_K + 1.0)

        for cid in all_cids:
            if cid in chunk_by_id:
                chunk = chunk_by_id[cid]
            else:
                store_idx = chunk_idx_by_id.get(cid)
                if store_idx is None or store_idx >= len(self.vector_store.chunks):
                    continue
                chunk = self.vector_store.chunks[store_idx]

            faiss_score = vector_score_map.get(cid, 0.0)
            bm25_store_idx = chunk_idx_by_id.get(cid)
            bm25_score = bm25_score_map.get(bm25_store_idx, 0.0) if bm25_store_idx is not None else 0.0

            r_faiss = faiss_rank_map.get(cid)
            r_bm25 = bm25_rank_map.get(cid)

            # Reciprocal rank contribution from dense & sparse signals
            dense_rrf = (dense_weight / (RRF_K + r_faiss)) if r_faiss is not None else 0.0
            sparse_rrf = (sparse_weight / (RRF_K + r_bm25)) if r_bm25 is not None else 0.0

            raw_rrf = dense_rrf + sparse_rrf
            rrf_normalized = min(1.0, raw_rrf / max_rrf_possible)

            metadata = chunk.get("metadata", {})
            auth_score = float(metadata.get("source_authority", 50)) / 100.0
            metadata_match = self.router.get_intent_match_score(
                metadata, retrieval_intent.split(".")[-1] if "." in retrieval_intent else retrieval_intent
            )

            # Balanced candidate score: 60% RRF, 25% Source Authority, 15% Metadata match
            combined_score = min(1.0, (
                rrf_normalized * 0.60
                + auth_score * 0.25
                + metadata_match * 0.15
            ))

            if combined_score < min_score:
                continue

            candidates.append((cid, chunk, faiss_score, bm25_score, combined_score, metadata_match, auth_score, rrf_normalized))

        candidates.sort(key=lambda x: x[4], reverse=True)

        # Diversity & Near-Duplicate filtering
        def _is_near_duplicate(text1: str, text2: str, threshold: float = 0.70) -> bool:
            words1 = set(text1.lower().split())
            words2 = set(text2.lower().split())
            if not words1 or not words2:
                return False
            return len(words1 & words2) / len(words1 | words2) > threshold

        merged = []
        seen_documents: Dict[str, int] = {}

        for cid, chunk, faiss_score, bm25_score, combined_score, metadata_match, auth_score, rrf_score in candidates:
            text = chunk.get("text", "")
            doc_name = chunk.get("metadata", {}).get("document", "unknown")

            # Max 3 chunks per document for diversity
            if seen_documents.get(doc_name, 0) >= 3:
                continue

            is_dupe = False
            for selected_chunk, _ in merged:
                if _is_near_duplicate(text, selected_chunk.get("text", ""), 0.70):
                    is_dupe = True
                    break
            if is_dupe:
                continue

            chunk_meta = chunk.setdefault("metadata", {})
            chunk_meta["score"] = combined_score
            chunk_meta["faiss_score"] = round(float(faiss_score), 4)
            chunk_meta["bm25_score"] = round(float(bm25_score), 4)
            chunk_meta["rrf_score"] = round(float(rrf_score), 4)
            chunk_meta["metadata_score"] = round(float(metadata_match), 4)
            chunk_meta["intent_score"] = round(float(metadata_match), 4)
            chunk_meta["combined_score"] = round(float(combined_score), 4)
            chunk_meta["source_authority"] = int(auth_score * 100)

            seen_documents[doc_name] = seen_documents.get(doc_name, 0) + 1
            merged.append((chunk, combined_score))
            if len(merged) >= top_k:
                break

        return merged
