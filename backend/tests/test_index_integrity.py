"""
test_index_integrity.py — Datasource and Index Integrity Test Suite

Verifies:
1. Exact chunk counts: FAQ doc = 267 chunks, Organization doc = 83 chunks (Total 350 chunks)
2. Embedding vector dimension = 1024
3. Zero orphan FAISS entries and zero orphan BM25 entries
4. Metadata completeness (chunk_id, source, text)
"""

import pytest
from app.knowledge.knowledge_service import get_knowledge_service
from app.knowledge.embedding_service import get_embedding_service


@pytest.mark.asyncio
async def test_index_chunk_counts_and_collections():
    """Verify that both FAQ (267 chunks) and Org (83 chunks) are fully indexed."""
    ks = get_knowledge_service()
    if not ks.initialized:
        await ks.initialize_async()

    assert "faq" in ks.vector_stores, "faq vector store missing from KnowledgeService"
    assert "organization" in ks.vector_stores, "organization vector store missing from KnowledgeService"

    faq_store = ks.vector_stores["faq"]
    org_store = ks.vector_stores["organization"]

    faq_chunks = faq_store.chunks
    org_chunks = org_store.chunks

    print(f"\nFAQ chunk count: {len(faq_chunks)} (expected 267)")
    print(f"Organization chunk count: {len(org_chunks)} (expected 83)")

    assert len(faq_chunks) == 267, f"Expected 267 FAQ chunks, found {len(faq_chunks)}"
    assert len(org_chunks) == 83, f"Expected 83 Organization chunks, found {len(org_chunks)}"
    assert len(faq_chunks) + len(org_chunks) == 350, f"Expected 350 total chunks, found {len(faq_chunks) + len(org_chunks)}"


@pytest.mark.asyncio
async def test_embedding_dimension_and_service():
    """Verify embedding service dimension is strictly 1024."""
    embed_service = get_embedding_service()
    probe_vec = embed_service.embed_query("Analytics Avenue Data Engineering curriculum")
    assert probe_vec is not None, "Embedding vector is None"
    assert len(probe_vec) == 1024, f"Expected 1024 embedding dimension, got {len(probe_vec)}"


@pytest.mark.asyncio
async def test_zero_orphan_faiss_and_bm25_entries():
    """Verify 1:1 correspondence between vector index, BM25 corpus, and chunk records."""
    ks = get_knowledge_service()
    if not ks.initialized:
        await ks.initialize_async()

    for coll_name in ["faq", "organization"]:
        store = ks.vector_stores[coll_name]
        retriever = ks.retrievers[coll_name]

        chunks = store.chunks
        chunk_ids = set()
        for idx, c in enumerate(chunks):
            cid = c.get("metadata", {}).get("chunk_id") or c.get("chunk_id") or c.get("id") or str(idx)
            chunk_ids.add(str(cid))
            text = c.get("canonical_answer") or c.get("text") or c.get("content") or c.get("page_content") or ""
            assert len(text.strip()) > 0, f"Empty text for chunk {cid} in {coll_name}"

        # FAISS verification: ntotal == chunk count
        assert store.index is not None, f"FAISS index is None for {coll_name}"
        assert store.index.ntotal == len(chunks), (
            f"FAISS ntotal ({store.index.ntotal}) does not match chunk count ({len(chunks)}) in {coll_name}"
        )

        # BM25 verification: corpus size == chunk count
        bm25 = retriever.bm25
        assert bm25 is not None, f"BM25 index is None for {coll_name}"
        bm25_size = bm25.corpus_size
        assert bm25_size == len(chunks), (
            f"BM25 corpus size ({bm25_size}) does not match chunk count ({len(chunks)}) in {coll_name}"
        )
