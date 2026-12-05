import pytest
from app.knowledge.query_planner import QueryPlanner, QueryPlan
from app.knowledge.evidence_registry import EvidenceRegistry


def test_query_planner_compound_ml_and_genai():
    """Verify QueryPlanner decomposes 'Explain Machine Learning and Generative AI' into two atomic queries."""
    query = "Explain me about what is Machine learning and Generative ai"
    plan = QueryPlanner.plan_query(query)

    assert plan.query_type == "compound"
    assert "machine_learning" in plan.topics
    assert "generative_ai" in plan.topics
    assert len(plan.atomic_queries) == 2
    
    q1 = plan.atomic_queries[0]
    q2 = plan.atomic_queries[1]
    assert q1.atomic_query_id == "Q1"
    assert "machine_learning" in q1.intent
    assert q2.atomic_query_id == "Q2"
    assert "generative_ai" in q2.intent
    assert len(plan.answer_slots) >= 2


def test_query_planner_compound_program_and_fees():
    """Verify QueryPlanner decomposes 'Explain your programs and the fees structure'."""
    query = "Explain your programs and the fees structure"
    plan = QueryPlanner.plan_query(query)

    assert plan.query_type == "compound"
    assert len(plan.atomic_queries) == 2
    intents = [aq.intent for aq in plan.atomic_queries]
    assert any("TECHNICAL" in i or "COURSE" in i for i in intents)
    assert any("fees" in i.lower() for i in intents)


def test_query_planner_contextual_follow_up():
    """Verify QueryPlanner rewrites 'What about placement?' with conversation context."""
    query = "What about placement?"
    context = {"current_program": "data_analytics"}
    plan = QueryPlanner.plan_query(query, conversation_context=context)

    assert plan.conversation_context_required is True
    assert "data_analytics" in plan.topics
    assert "data analytics" in plan.normalized_query.lower()
    assert len(plan.atomic_queries) == 1
    assert "placement" in plan.atomic_queries[0].intent.lower()


def test_evidence_registry_mapping_and_validation():
    """Verify EvidenceRegistry maps backend chunks to E1, E2 and rejects unknown cited tokens."""
    registry = EvidenceRegistry(request_id="test_req_01")
    raw_chunks = [
        {
            "chunk_id": "canonical_tech_ml",
            "content": "Machine Learning module covers Supervised, Unsupervised learning, Regression, and Scikit-Learn.",
            "source_type": "curriculum",
            "source_authority": 100,
            "metadata": {"program_slug": "machine_learning", "section": "Module 4"}
        },
        {
            "chunk_id": "canonical_tech_genai",
            "content": "Generative AI module covers LLMs, Transformers, Prompt Engineering, RAG, and LangChain.",
            "source_type": "curriculum",
            "source_authority": 100,
            "metadata": {"program_slug": "generative_ai", "section": "Module 5"}
        }
    ]

    items = registry.register_chunks(raw_chunks)
    assert len(items) == 2
    assert items[0].evidence_id == "E1"
    assert items[1].evidence_id == "E2"

    prompt_block = registry.get_prompt_evidence_block()
    assert "<retrieved_evidence_data>" in prompt_block
    assert "[E1] Source: Curriculum" in prompt_block
    assert "[E2] Source: Curriculum" in prompt_block

    # Test valid citation
    is_valid, chunk_ids, unknown = registry.validate_citations(["E1", "E2"])
    assert is_valid is True
    assert chunk_ids == ["canonical_tech_ml", "canonical_tech_genai"]
    assert len(unknown) == 0

    # Test invalid / invented citation (Hard failure)
    is_valid_bad, _, unknown_bad = registry.validate_citations(["E1", "E99", "chunk_invented_123"])
    assert is_valid_bad is False
    assert "E99" in unknown_bad
    assert "chunk_invented_123" in unknown_bad
