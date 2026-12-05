import pytest
from app.knowledge.multi_query import split_multi_intent_query, decompose_to_atomic_slots

def test_multi_program_query_splitting():
    q = "Explain me the courses and curriculum in machine learning and gen ai"
    parts = split_multi_intent_query(q)
    assert len(parts) >= 2
    assert any("machine learning" in p.lower() for p in parts)
    assert any("generative ai" in p.lower() or "gen ai" in p.lower() for p in parts)

def test_atomic_slot_tracking():
    q = "Explain Machine Learning and Gen AI courses and curriculum"
    records = decompose_to_atomic_slots(q)
    assert len(records) >= 2
    ml_rec = next(r for r in records if r["program"] == "machine_learning")
    genai_rec = next(r for r in records if r["program"] == "generative_ai")
    
    assert "curriculum_modules" in ml_rec["required_slots"]
    assert "curriculum_modules" in genai_rec["required_slots"]
    assert ml_rec["retrieval_status"] == "pending"

def test_single_intent_query_preservation():
    q = "What is the fee for data engineering?"
    records = decompose_to_atomic_slots(q)
    assert len(records) == 1
    assert records[0]["program"] in ("data_engineering", "data_engineering_genai")
    assert "fees_and_emi" in records[0]["required_slots"]
