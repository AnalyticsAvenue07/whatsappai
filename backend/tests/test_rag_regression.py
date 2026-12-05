import os
import sys
import numpy as np

# Ensure app is in path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.knowledge.query_rewriter import QueryRewriter
from app.knowledge.router import RetrievalRouter
from app.knowledge.retriever import HybridRetriever
from app.knowledge.reranker import get_reranker
from app.knowledge.context_builder import ContextBuilder
from app.services.planner import PlannerAgent, PlannerRoute
from app.services.grounding_validator import GroundingValidator

def test_query_preprocessing_and_normalization():
    print("Testing Preprocessing & Normalization...")
    rewriter = QueryRewriter()
    
    # Spell check
    q1 = "analitics course fees and enginering syllabus"
    norm1 = rewriter.preprocess_and_expand(q1)
    assert "analytics" in norm1
    assert "engineering" in norm1
    assert "fee" in norm1
    
    # Whitespace & casing
    q2 = "   WHAT   are the  FESS ?  "
    norm2 = rewriter.preprocess_and_expand(q2)
    assert norm2.lower().startswith("what are the fee")
    print("  [OK] Normalization & Spelling Correction passed.")

def test_semantic_query_expansion():
    print("Testing Semantic Query Expansion...")
    rewriter = QueryRewriter()
    
    # Salary expansion
    q1 = "salary hike after data analytics"
    expanded1 = rewriter.preprocess_and_expand(q1)
    assert "CTC" in expanded1
    assert "career" in expanded1
    assert "growth" in expanded1
    
    # AI Course expansion
    q2 = "AI course reviews"
    expanded2 = rewriter.preprocess_and_expand(q2)
    assert "Artificial" in expanded2
    assert "Machine" in expanded2
    assert "Generative" in expanded2
    print("  [OK] Semantic Query Expansion passed.")

def test_routing_confidence():
    print("Testing Confidence-Based Routing...")
    
    # High confidence FAQ
    r1 = RetrievalRouter.route_collection("conversational", "how much are the course fees?")
    assert "faq" in r1
    
    # High confidence Organization
    r2 = RetrievalRouter.route_collection("conversational", "tell me about the syllabus of data engineering")
    assert "organization" in r2
    
    # Medium confidence fallback
    r3 = RetrievalRouter.route_collection("conversational", "what is the timing?")
    assert "faq" in r3 and "organization" in r3
    print("  [OK] Confidence Routing passed.")

def test_adaptive_top_k():
    print("Testing Adaptive top_k intent mappings...")
    from app.knowledge.router import RetrievalRouter
    
    # FAQ query -> top_k = 5
    i1, _ = RetrievalRouter.classify_intent("what are the fees?")
    assert i1 in ("fees", "ENROLLMENT.fees")
    
    # Syllabus query -> top_k = 12
    i2, _ = RetrievalRouter.classify_intent("give me the course syllabus")
    assert i2 in ("syllabus", "COURSE.curriculum")
    print("  [OK] Adaptive top_k mapping passed.")

def test_context_builder_no_empty_context():
    print("Testing Context Builder No-Empty-Context Fallback...")
    chunks = [
        ({"text": "Analytics Avenue description.", "metadata": {"collection": "org", "document": "website.pdf"}}, 0.20),
        ({"text": "Generative AI details.", "metadata": {"collection": "org", "document": "ai.pdf"}}, 0.15)
    ]
    # Under min_score=0.40, normally this yields out=0. Ensure fallback is triggered!
    context_str, filtered_chunks, word_count = ContextBuilder.build_context(chunks, min_score=0.40)
    assert len(filtered_chunks) > 0
    assert "website.pdf" in context_str
    print("  [OK] Context Builder Fallback verified.")

def test_context_builder_near_duplicate_removal():
    print("Testing Context Builder fuzzy near-duplicate removal...")
    chunks = [
        ({"text": "Analytics Avenue is an EdTech based in Bangalore offering AI programs.", "metadata": {"collection": "org", "document": "a.pdf"}}, 0.90),
        ({"text": "analytics avenue is an edtech based in bangalore offering ai programs", "metadata": {"collection": "org", "document": "b.pdf"}}, 0.85)  # Near-duplicate
    ]
    context_str, filtered, _ = ContextBuilder.build_context(chunks)
    assert len(filtered) == 1
    print("  [OK] Context Builder near-duplicate removal passed.")

def test_planner_confidence_aggregation():
    print("Testing Planner Confidence Aggregations...")
    # Mock lead
    class MockLead:
        id = 1
        name = "Deepak"
        handoff_active = False
        conversation_state = "NEW_LEAD"
    
    lead = MockLead()
    
    # Mock RAG output
    rag_res = {
        "final_chunks": [
            {"metadata": {"score": 0.90, "document": "a.pdf", "collection": "org"}},
            {"metadata": {"score": 0.85, "document": "a.pdf", "collection": "org"}},
        ]
    }
    
    decision = PlannerAgent.plan(
        message="tell me about placements",
        lead=lead,
        rag_score=0.90,
        request_id="test_id",
        rag_res=rag_res
    )
    
    assert decision.route == PlannerRoute.RAG_LLM
    assert "composite_confidence" in decision.metadata
    assert decision.metadata["composite_confidence"] >= 0.75
    print("  [OK] Planner Confidence Aggregation passed.")

if __name__ == "__main__":
    test_query_preprocessing_and_normalization()
    test_semantic_query_expansion()
    test_routing_confidence()
    test_adaptive_top_k()
    test_context_builder_no_empty_context()
    test_context_builder_near_duplicate_removal()
    test_planner_confidence_aggregation()
    print("\nALL RAG OPTIMIZATION REGRESSION TESTS PASSED!")
