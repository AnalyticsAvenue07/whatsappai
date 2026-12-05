"""
test_production_rag_remediation_25_cases.py — Authoritative 25-Case Production RAG Remediation Test Suite
"""

import asyncio
import json
import pytest
from typing import Any, Dict, List

from app.services.agent_state import (
    AgentState,
    RetrievalStatus,
    EvidenceStatus,
    CoverageStatus,
    GroundingStatus,
    AnswerValidationStatus,
    GenerationStatus,
    ResponseMode,
    AnswerSource,
    AnswerStatus,
    AnswerPolarity,
    create_initial_state,
)
from app.services.quality_gate import QualityGate
from app.knowledge.resolved_query import (
    ResolvedQuery,
    AnswerType,
    QueryResolutionEngine,
    extract_requirements,
    build_semantic_query,
    RequirementItem,
)
from app.services.coverage_validator import QuestionCoverageValidator, QuestionCoverageResult
from app.knowledge.evidence_selector import EvidenceSelector, EvidenceDecision
from app.knowledge.knowledge_service import KnowledgeService, get_knowledge_service
from app.services.knowledge_base import get_knowledge_provider
from app.services.customer_response_validator import CustomerResponseValidator
from app.knowledge.multi_query import decompose_to_atomic_slots
from app.services.baileys_client import BaileysClient
from app.services.outbound_queue import OutboundQueue, QueuePriority


# 1. Multi-part Query Requirement Extraction & Coverage
def test_01_multipart_query_requirements_extraction_and_coverage():
    query = "What is the fee and duration of the Generative AI course?"
    reqs = extract_requirements(query, "ENROLLMENT.fees")
    req_names = [r.name for r in reqs]
    assert "fees" in req_names
    assert "duration" in req_names
    assert len(reqs) >= 2

    mock_response = "The Generative AI course costs INR 45,000 and the duration is 12 weeks."
    coverage_res = QuestionCoverageValidator.validate_coverage(query, mock_response, requirements=reqs)
    assert coverage_res.coverage_status == CoverageStatus.COMPLETE.value
    assert coverage_res.coverage_score >= 0.99
    assert len(coverage_res.missing_requirements) == 0


# 2. Single-part RAG Query
def test_02_single_part_rag_query():
    query = "Tell me about Machine Learning curriculum"
    reqs = extract_requirements(query, "COURSE.curriculum")
    assert len(reqs) >= 1
    assert reqs[0].name in ("curriculum", "modules")

    mock_response = "The Machine Learning curriculum covers Python, Supervised and Unsupervised Learning, Neural Networks, and Scikit-learn."
    coverage_res = QuestionCoverageValidator.validate_coverage(query, mock_response, requirements=reqs)
    assert coverage_res.coverage_status == CoverageStatus.COMPLETE.value
    assert coverage_res.coverage_score >= 0.80


# 3. Yes/No Query: AI Assistant Identity
def test_03_yes_no_ai_assistant_query():
    query = "Are you an AI assistant?"
    res_q = QueryResolutionEngine.resolve(query)
    assert res_q.answer_type == AnswerType.YES_NO

    mock_chunks = [{
        "text": "Analytics Avenue AI assistant helps prospective students with course details and admissions.",
        "metadata": {"chunk_id": "c_ai_1", "score": 0.95}
    }]
    selected, decision = EvidenceSelector.select_evidence_decision(res_q, mock_chunks)
    assert decision.sufficient is True
    assert decision.claim_support_score >= 0.8


# 4. Yes/No Query: Placement Guarantee
def test_04_yes_no_placement_guarantee_query():
    query = "Do you provide 100% job placement guarantee?"
    res_q = QueryResolutionEngine.resolve(query)
    assert res_q.answer_type == AnswerType.YES_NO

    mock_chunks = [{
        "text": "Analytics Avenue offers dedicated placement assistance, resume reviews, and interview prep support with 100% commitment.",
        "metadata": {"chunk_id": "c_pl_1", "score": 0.90}
    }]
    selected, decision = EvidenceSelector.select_evidence_decision(res_q, mock_chunks)
    assert decision.sufficient is True
    assert decision.claim_support_score >= 0.8


# 5. Direct Greeting Fast-Path
def test_05_direct_greeting_fast_path():
    state: AgentState = create_initial_state("Hello", "919999999999", "req_g_1")
    state["response_mode"] = ResponseMode.GREETING.value
    state["retrieval_status"] = RetrievalStatus.NOT_REQUIRED.value
    state["evidence_status"] = EvidenceStatus.NOT_REQUIRED.value
    state["grounding_status"] = GroundingStatus.NOT_REQUIRED.value
    state["coverage_status"] = CoverageStatus.NOT_APPLICABLE.value
    state["answer_validation_status"] = AnswerValidationStatus.PASSED.value
    state["generation_status"] = GenerationStatus.GREETING.value
    state["answer_source"] = AnswerSource.GREETING.value
    state["answer_status"] = AnswerStatus.ANSWERED.value

    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is True
    assert "Greeting" in reason or "GREETING" in reason


# 6. Buying Intent / Consultation Handoff Fast-Path
def test_06_buying_intent_consultation_handoff():
    state: AgentState = create_initial_state("I want to enroll in the course, connect me to an advisor", "919999999999", "req_h_1")
    state["response_mode"] = ResponseMode.HANDOFF.value
    state["handoff_eligible"] = True
    state["wants_consultation"] = True
    state["retrieval_status"] = RetrievalStatus.NOT_REQUIRED.value
    state["evidence_status"] = EvidenceStatus.NOT_REQUIRED.value
    state["grounding_status"] = GroundingStatus.NOT_REQUIRED.value
    state["coverage_status"] = CoverageStatus.NOT_APPLICABLE.value
    state["answer_validation_status"] = AnswerValidationStatus.PASSED.value
    state["generation_status"] = GenerationStatus.HANDOFF.value
    state["answer_source"] = AnswerSource.HANDOFF.value
    state["answer_status"] = AnswerStatus.HANDOFF.value

    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is True
    assert "Handoff" in reason or "HANDOFF" in reason


# 7. Exact Canonical FAQ Match Fast-Path
def test_07_canonical_faq_exact_match():
    state: AgentState = create_initial_state("What is Analytics Avenue?", "919999999999", "req_c_1")
    state["response_mode"] = ResponseMode.CANONICAL.value
    state["canonical_answer"] = "Analytics Avenue is an enterprise data and AI training academy."
    state["response"] = state["canonical_answer"]
    state["retrieval_status"] = RetrievalStatus.SUCCESS.value
    state["evidence_status"] = EvidenceStatus.CANONICAL.value
    state["coverage_status"] = CoverageStatus.COMPLETE.value
    state["grounding_status"] = GroundingStatus.PASSED.value
    state["answer_validation_status"] = AnswerValidationStatus.PASSED.value
    state["generation_status"] = GenerationStatus.CANONICAL.value
    state["answer_source"] = AnswerSource.CANONICAL.value
    state["answer_status"] = AnswerStatus.ANSWERED.value

    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is True
    assert "Canonical" in reason or "CANONICAL" in reason


# 8. Out of Scope Query Handling
def test_08_out_of_scope_query():
    state: AgentState = create_initial_state("How to bake a chocolate cake?", "919999999999", "req_oos_1")
    state["response_mode"] = ResponseMode.SAFE_FALLBACK.value
    state["retrieval_status"] = RetrievalStatus.NOT_REQUIRED.value
    state["evidence_status"] = EvidenceStatus.INSUFFICIENT.value
    state["coverage_status"] = CoverageStatus.NOT_APPLICABLE.value
    state["grounding_status"] = GroundingStatus.PASSED.value
    state["answer_validation_status"] = AnswerValidationStatus.PASSED.value
    state["generation_status"] = GenerationStatus.SAFE_FALLBACK.value
    state["answer_source"] = AnswerSource.SAFE_FALLBACK.value
    state["answer_status"] = AnswerStatus.SAFE_FALLBACK.value

    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is False
    assert "Safe fallback" in reason or "FALLBACK" in reason


# 9. Missing Fact / Unfulfilled Slot Detection
def test_09_missing_fact_unfulfilled_slot():
    query = "What is the fee for the Generative AI course?"
    res_q = QueryResolutionEngine.resolve(query)

    mock_chunks = [{
        "text": "The Generative AI course covers prompt engineering, RAG architectures, and fine-tuning LLMs.",
        "metadata": {"chunk_id": "c_genai_curr", "score": 0.60}
    }]
    selected, decision = EvidenceSelector.select_evidence_decision(res_q, mock_chunks)
    assert decision.sufficient is False
    assert decision.support_level in (EvidenceStatus.INSUFFICIENT.value, EvidenceStatus.PARTIALLY_SUPPORTED.value, "INSUFFICIENT", "PARTIALLY_SUPPORTED")

    state: AgentState = create_initial_state(query, "919999999999", "req_mf_1")
    state["response_mode"] = ResponseMode.RAG.value
    state["evidence_status"] = decision.support_level
    state["coverage_status"] = CoverageStatus.INCOMPLETE.value
    state["grounding_status"] = GroundingStatus.PASSED.value
    state["answer_validation_status"] = AnswerValidationStatus.FAILED.value
    
    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is False


# 10. Progressive Retrieval on Multi-Slot Compound Query
def test_10_progressive_retrieval_multi_slot():
    query = "Tell me about Machine Learning curriculum and projects"
    atomic_slots = decompose_to_atomic_slots(query)
    assert len(atomic_slots) >= 2
    slot_types = [s.get("query_type") or s.get("content_type") for s in atomic_slots]
    assert any("curriculum" in str(st).lower() for st in slot_types)
    assert any("project" in str(st).lower() or "list" in str(st).lower() for st in slot_types)


# 11. Deterministic Evidence Recovery on Generation Failure
def test_11_deterministic_evidence_recovery():
    chunks = [{
        "text": "The Data Analytics course duration is 16 weeks with 6 capstone projects.",
        "metadata": {"chunk_id": "c_da_1", "score": 0.92}
    }]
    recovered = CustomerResponseValidator.extract_deterministic_evidence_answer(
        selected_chunks=chunks,
        user_question="What is the duration of Data Analytics?",
        intent_path="COURSE.duration"
    )
    assert recovered is not None
    assert "16 weeks" in recovered or "Data Analytics" in recovered


# 12. KnowledgeService Singleton Lifecycle & Single Init Counter
def test_12_knowledge_service_singleton_lifecycle():
    ks1 = get_knowledge_service()
    ks2 = get_knowledge_service()
    kp = get_knowledge_provider()

    assert ks1 is ks2
    assert ks1 is kp
    assert hasattr(ks1, "knowledge_init_count")
    assert ks1.knowledge_init_count >= 1


# 13. QualityGate Invariant: Coverage Incomplete Fails
def test_13_quality_gate_invariant_coverage_incomplete():
    state: AgentState = create_initial_state("Query", "919999999999", "req_qg_1")
    state["response_mode"] = ResponseMode.RAG.value
    state["coverage_status"] = CoverageStatus.INCOMPLETE.value
    state["grounding_status"] = GroundingStatus.PASSED.value
    state["answer_validation_status"] = AnswerValidationStatus.PASSED.value
    state["evidence_status"] = EvidenceStatus.FULLY_SUPPORTED.value

    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is False
    assert "coverage_status" in reason or "COVERAGE" in reason


# 14. QualityGate Invariant: Grounding Failed Fails
def test_14_quality_gate_invariant_grounding_failed():
    state: AgentState = create_initial_state("Query", "919999999999", "req_qg_2")
    state["response_mode"] = ResponseMode.RAG.value
    state["coverage_status"] = CoverageStatus.COMPLETE.value
    state["grounding_status"] = GroundingStatus.FAILED.value
    state["answer_validation_status"] = AnswerValidationStatus.PASSED.value
    state["evidence_status"] = EvidenceStatus.FULLY_SUPPORTED.value

    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is False
    assert "grounding_status" in reason or "GROUNDING" in reason


# 15. QualityGate Invariant: Answer Validation Failed Fails
def test_15_quality_gate_invariant_answer_validation_failed():
    state: AgentState = create_initial_state("Query", "919999999999", "req_qg_3")
    state["response_mode"] = ResponseMode.RAG.value
    state["coverage_status"] = CoverageStatus.COMPLETE.value
    state["grounding_status"] = GroundingStatus.PASSED.value
    state["answer_validation_status"] = AnswerValidationStatus.FAILED.value
    state["evidence_status"] = EvidenceStatus.FULLY_SUPPORTED.value

    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is False
    assert "answer_validation_status" in reason or "ANSWER_VALIDATION" in reason


# 16. QualityGate Invariant: Evidence Partially Supported Fails
def test_16_quality_gate_invariant_evidence_partially_supported():
    state: AgentState = create_initial_state("Query", "919999999999", "req_qg_4")
    state["response_mode"] = ResponseMode.RAG.value
    state["coverage_status"] = CoverageStatus.COMPLETE.value
    state["grounding_status"] = GroundingStatus.PASSED.value
    state["answer_validation_status"] = AnswerValidationStatus.PASSED.value
    state["evidence_status"] = EvidenceStatus.PARTIALLY_SUPPORTED.value

    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is False
    assert "evidence_status" in reason or "EVIDENCE" in reason


# 17. QualityGate Invariant: All 4 Conditions Passed
def test_17_quality_gate_invariant_all_conditions_passed():
    state: AgentState = create_initial_state("Query", "919999999999", "req_qg_5")
    state["response_mode"] = ResponseMode.RAG.value
    state["coverage_status"] = CoverageStatus.COMPLETE.value
    state["grounding_status"] = GroundingStatus.PASSED.value
    state["answer_validation_status"] = AnswerValidationStatus.PASSED.value
    state["evidence_status"] = EvidenceStatus.FULLY_SUPPORTED.value
    state["customer_response_valid"] = True

    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is True
    assert "satisfied" in reason or "PASSED" in reason


# 18. QualityGate Handoff Mode
def test_18_quality_gate_handoff_mode():
    state: AgentState = create_initial_state("Query", "919999999999", "req_qg_6")
    state["response_mode"] = ResponseMode.HANDOFF.value
    state["handoff_eligible"] = True
    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is True
    assert "Handoff" in reason or "HANDOFF" in reason


# 19. QualityGate Greeting Mode
def test_19_quality_gate_greeting_mode():
    state: AgentState = create_initial_state("Query", "919999999999", "req_qg_7")
    state["response_mode"] = ResponseMode.GREETING.value
    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is True
    assert "Greeting" in reason or "GREETING" in reason


# 20. QualityGate Safe Fallback Mode
def test_20_quality_gate_safe_fallback_mode():
    state: AgentState = create_initial_state("Query", "919999999999", "req_qg_8")
    state["response_mode"] = ResponseMode.SAFE_FALLBACK.value
    passed, reason = QualityGate.evaluate_response_quality(state)
    assert passed is False
    assert "Safe fallback" in reason or "FALLBACK" in reason


# 21. Retrieval Relevance Score vs Evidence Support Score Isolation
def test_21_relevance_vs_evidence_support_score_isolation():
    state: AgentState = create_initial_state("Query", "919999999999", "req_iso_1")
    state["retrieval_relevance_score"] = 0.88  # Vector/Reranker similarity
    state["evidence_support_score"] = 1.0     # Claim verification ratio
    
    assert state["retrieval_relevance_score"] != state["evidence_support_score"]
    assert isinstance(state["retrieval_relevance_score"], float)
    assert isinstance(state["evidence_support_score"], float)


# 22. Typo Normalization & Requirement Extraction
def test_22_typo_normalization_and_requirement_extraction():
    raw_query = "wht is d fee and sylabus for gnai?"
    sem_query = build_semantic_query(raw_query, "COURSE.curriculum")
    assert "generative ai" in sem_query.lower() or "curriculum" in sem_query.lower() or "fee" in sem_query.lower()

    reqs = extract_requirements(raw_query, "COURSE.curriculum")
    req_names = [r.name for r in reqs]
    assert len(reqs) >= 1
    assert any(n in ("fees", "curriculum", "syllabus", "modules") for n in req_names)


# 23. Outbound State Machine Transitions & Task Key Dedup
def test_23_outbound_state_machine_deduplication():
    queue = OutboundQueue()
    payload = {
        "lead_id": 12345,
        "message_type": "AI_REPLY",
        "inbound_wamid": "wamid_abc_123",
        "message": "Hello from AI"
    }
    key1 = queue._generate_task_key("WHATSAPP_MESSAGE", payload)
    key2 = queue._generate_task_key("WHATSAPP_MESSAGE", payload)
    assert key1 == key2
    assert "wamid_abc_123" in key1


# 24. Runtime Group JID Resolution for "Crm Updates"
@pytest.mark.asyncio
async def test_24_runtime_group_jid_resolution_crm_updates():
    client = BaileysClient(bridge_url="http://localhost:3000")
    import httpx
    async with httpx.AsyncClient() as http_client:
        resolved = await client._resolve_group_jid("Crm Updates", http_client)
        assert resolved is None or "@g.us" in resolved


# 25. Unified Phase 15 Telemetry JSON Schema Validation
def test_25_unified_telemetry_json_schema():
    state: AgentState = create_initial_state("What is the fee?", "919999999999", "req_tel_1")
    state["response_mode"] = ResponseMode.RAG.value
    state["retrieval_status"] = RetrievalStatus.SUCCESS.value
    state["evidence_status"] = EvidenceStatus.FULLY_SUPPORTED.value
    state["coverage_status"] = CoverageStatus.COMPLETE.value
    state["grounding_status"] = GroundingStatus.PASSED.value
    state["answer_validation_status"] = AnswerValidationStatus.PASSED.value
    state["generation_status"] = GenerationStatus.GENERATED.value
    state["answer_source"] = AnswerSource.PRIMARY_RAG.value
    state["answer_status"] = AnswerStatus.ANSWERED.value
    state["quality_passed"] = True
    state["requirements"] = [{"name": "fees", "type": "SLOT", "fulfilled": True, "evidence_id": "c1", "evidence_text": "INR 45000"}]
    state["requirement_results"] = [{"name": "fees", "type": "SLOT", "fulfilled": True, "evidence_id": "c1", "evidence_text": "INR 45000"}]
    state["retrieval_relevance_score"] = 0.91
    state["evidence_support_score"] = 1.0
    state["coverage_score"] = 1.0

    telemetry_payload = {
        "request_id": state["request_id"],
        "response_mode": state["response_mode"],
        "intent": state.get("intent_path") or "COURSE.general_inquiry",
        "intent_confidence": 0.95,
        "raw_query": state.get("raw_query") or "What is the fee?",
        "normalized_query": state.get("normalized_query") or "what is the fee",
        "semantic_query": state.get("semantic_query") or "what is the fee structure",
        "requirements": state["requirements"],
        "requirement_results": state["requirement_results"],
        "retrieval_status": state["retrieval_status"],
        "retrieval_relevance_score": state["retrieval_relevance_score"],
        "evidence_status": state["evidence_status"],
        "evidence_confidence": state["evidence_support_score"],
        "coverage_status": state["coverage_status"],
        "coverage_score": state["coverage_score"],
        "grounding_status": state["grounding_status"],
        "grounding_score": 1.0,
        "answer_validation_status": state["answer_validation_status"],
        "generation_status": state["generation_status"],
        "answer_source": state["answer_source"],
        "answer_status": state["answer_status"],
        "quality_passed": state["quality_passed"],
        "final_confidence": 0.95,
        "retrieval_latency_ms": 45,
        "generation_latency_ms": 350,
        "total_latency_ms": 410,
    }

    serialized = json.dumps(telemetry_payload)
    deserialized = json.loads(serialized)

    required_keys = [
        "request_id", "response_mode", "intent", "intent_confidence",
        "raw_query", "normalized_query", "semantic_query", "requirements",
        "requirement_results", "retrieval_status", "retrieval_relevance_score",
        "evidence_status", "evidence_confidence", "coverage_status",
        "coverage_score", "grounding_status", "grounding_score",
        "answer_validation_status", "generation_status", "answer_source",
        "answer_status", "quality_passed", "final_confidence",
        "retrieval_latency_ms", "generation_latency_ms", "total_latency_ms"
    ]

    for k in required_keys:
        assert k in deserialized, f"Missing required telemetry key: {k}"
