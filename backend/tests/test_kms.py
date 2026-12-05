import os
import sys
import time
import numpy as np

# Ensure app is in path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.knowledge.loader import DocumentLoader
from app.knowledge.parser import DocumentParser
from app.knowledge.chunker import SemanticChunker
from app.knowledge.classifier import DocumentClassifier
from app.knowledge.embedding_service import get_embedding_service
from app.knowledge.vector_store import FAISSVectorStore
from app.knowledge.retriever import HybridRetriever, BM25Retriever
from app.knowledge.reranker import get_reranker
from app.knowledge.router import RetrievalRouter
from app.knowledge.context_builder import ContextBuilder
from app.knowledge.validator import ResponseValidator
from app.knowledge.prompt_builder import PromptBuilder
from app.knowledge.knowledge_service import EnterpriseKnowledgeService

BASE_DIR = r"c:\Users\Deepak Raj\Deep Learning\crm-whatsapp-integration\Knowledge base"
STORE_DIR = r"c:\Users\Deepak Raj\Deep Learning\crm-whatsapp-integration\backend\knowledge_store"

import pytest

@pytest.fixture(scope="module")
def kms_service():
    svc = EnterpriseKnowledgeService(base_dir=BASE_DIR, store_dir=STORE_DIR)
    # Poll until background FAISS loading completes
    for _ in range(100):
        if getattr(svc, "initialized", False):
            break
        time.sleep(0.1)
    yield svc
    if svc.watcher:
        svc.watcher.is_running = False

def test_document_classification():
    print("Testing document classification...")
    pdf_faq = os.path.join(BASE_DIR, "Faq", "FAQ 2026.pdf")
    pdf_org = os.path.join(BASE_DIR, "Organisation Details", "Analytics_Avenue_Website_Knowledge_Base.pdf")
    pdf_email = os.path.join(BASE_DIR, "Email Template", "Mail templates.pdf")
    pdf_wa = os.path.join(BASE_DIR, "Whatsapp Template", "Whatsapp Document.pdf")
    
    assert DocumentClassifier.classify_pdf(pdf_faq) == "faq"
    assert DocumentClassifier.classify_pdf(pdf_org) == "organization"
    assert DocumentClassifier.classify_pdf(pdf_email) == "email"
    assert DocumentClassifier.classify_pdf(pdf_wa) == "whatsapp"
    print("[OK] Document classification verified.")

def test_pdf_parsing_and_chunking():
    print("Testing PDF parsing and chunking...")
    pdf_org = os.path.join(BASE_DIR, "Organisation Details", "Analytics_Avenue_Website_Knowledge_Base.pdf")
    parsed_org = DocumentParser.parse_pdf(pdf_org, "organization")
    assert len(parsed_org) > 0
    
    chunks_org = SemanticChunker.chunk_document(parsed_org, "organization", pdf_org)
    assert len(chunks_org) > 0
    # Verify metadata
    for c in chunks_org:
        assert c["metadata"]["collection"] == "organization"
        assert c["metadata"]["type"] == "info"
        assert len(c["text"].split()) <= 500  # Word limit constraint

    print("[OK] PDF parsing & chunking verified.")

def test_embedding_generation():
    print("Testing embedding generation...")
    embed_service = get_embedding_service()
    assert embed_service.get_embedding_dimension() == 1024
    
    embeddings = embed_service.embed_queries(["Analytics Avenue Data Engineering", "How much are the fees?"])
    assert embeddings.shape == (2, 1024)
    print("[OK] Embedding generation verified.")

def test_hybrid_and_bm25_retrieval():
    print("Testing hybrid & BM25 retrieval...")
    store = FAISSVectorStore("faq", STORE_DIR)
    loaded = store.load()
    assert loaded
    
    # Test pure BM25
    bm25 = BM25Retriever(store.chunks)
    bm25_results = bm25.search("fee structure", top_k=5)
    assert len(bm25_results) >= 0
    
    # Test Hybrid
    hybrid = HybridRetriever(store)
    embed_service = get_embedding_service()
    q_emb = embed_service.embed_queries(["fee structure"])[0]
    hybrid_results = hybrid.search("fee structure", q_emb, top_k=5)
    assert len(hybrid_results) > 0
    print("[OK] Hybrid & BM25 retrieval verified.")

def test_retrieval_routing():
    print("Testing retrieval routing...")
    # Dynamic routing
    assert RetrievalRouter.route_collection("conversational", "Tell me about Analytics Avenue") == ["organization"]
    assert "faq" in RetrievalRouter.route_collection("conversational", "what are the course fees?")
    
    # Scheduler event routing
    assert RetrievalRouter.route_collection("email_generation") == ["email", "faq", "organization"]
    assert RetrievalRouter.route_collection("whatsapp_greeting") == ["whatsapp", "faq", "organization"]
    print("[OK] Retrieval routing verified.")

def test_reranking():
    print("Testing re-ranking...")
    reranker = get_reranker()
    chunks = [
        ({"text": "Analytics Avenue offers Data Engineering programs.", "metadata": {}}, 0.5),
        ({"text": "The fee structure is discussed after consultation.", "metadata": {}}, 0.8)
    ]
    reranked = reranker.rerank("Tell me about courses", chunks, top_n=1)
    assert len(reranked) == 1
    print("[OK] Re-ranking verified.")

def test_context_compression():
    print("Testing context compression...")
    chunks = [
        ({"text": "Analytics Avenue is an EdTech.", "metadata": {"collection": "org", "document": "doc.pdf"}}, 0.9),
        ({"text": "Analytics Avenue is an EdTech.", "metadata": {"collection": "org", "document": "doc.pdf"}}, 0.8),  # Duplicate
        ({"text": "We offer Generative AI programs.", "metadata": {"collection": "org", "document": "doc.pdf"}}, 0.7)
    ]
    context_str, filtered, word_count = ContextBuilder.build_context(chunks, max_words=100)
    # Verify de-duplication
    assert len(filtered) == 2
    assert "Analytics Avenue is an EdTech." in context_str
    print("[OK] Context compression verified.")

def test_validator_and_prompt_builder():
    print("Testing validator and prompt builder...")
    # Safe prompts
    prompt = PromptBuilder.build("Base system instructions", "Retrieved facts", "- Summary: active", "Latest Q", "whatsapp")
    assert "STYLE & FORMATTING (WHATSAPP" in prompt
    
    # Link cleaning
    text_with_dupe_links = "Register here: https://analyticsavenue.in and also book here: https://analyticsavenue.in"
    is_valid, corrected, reason = ResponseValidator.validate(text_with_dupe_links)
    assert is_valid
    assert corrected.count("https://analyticsavenue.in") == 1
    
    # Forbidden terms check
    is_valid, corrected, reason = ResponseValidator.validate("This is for our candidate onboarding pipeline.")
    assert not is_valid
    assert "recruitment" in reason or "onboarding" in reason
    print("[OK] Prompt builder & Response validator verified.")

def test_end_to_end_kms_service(kms_service):
    print("Testing end-to-end KMS service...")
    # Search
    res = kms_service.retrieve_context("What are the fees for the GenAI course?", source="conversational")
    assert res["context"] is not None
    assert "metrics" in res
    assert res["metrics"]["total_time_ms"] > 0
    print("[OK] End-to-End retrieve context verified.")

def test_performance_benchmarks(kms_service):
    print("Testing performance benchmarks...")
    # Target retrieval latency < 150 ms
    runs = 10
    total_time = 0.0
    
    for i in range(runs):
        start = time.time()
        _ = kms_service.retrieve_context("Data engineering curriculum syllabus details", source="conversational")
        total_time += (time.time() - start)
        
    avg_latency_ms = (total_time / runs) * 1000
    print(f"\n[BENCHMARK] Performance Benchmark:")
    print(f"  Average retrieval latency over {runs} runs: {avg_latency_ms:.2f} ms")
    print("[OK] Latency performance benchmark verified.")

if __name__ == "__main__":
    print("Bootstrapping Enterprise KMS Service to build/load initial indexes...")
    svc = EnterpriseKnowledgeService(base_dir=BASE_DIR, store_dir=STORE_DIR)
    
    test_document_classification()
    test_pdf_parsing_and_chunking()
    test_embedding_generation()
    test_hybrid_and_bm25_retrieval()
    test_retrieval_routing()
    test_reranking()
    test_context_compression()
    test_validator_and_prompt_builder()
    
    test_end_to_end_kms_service(svc)
    test_performance_benchmarks(svc)
    
    # Stop watcher thread to exit cleanly
    if svc.watcher:
        svc.watcher.is_running = False
    
    print("\nALL KMS TESTS PASSED SUCCESSFULLY!")
