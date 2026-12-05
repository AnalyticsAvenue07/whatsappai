"""
agent_state.py — Canonical AgentState TypedDict & Explicit Typed Enums

Defines the explicit typed state model and invariants flowing through the RAG pipeline.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Union
from enum import Enum
try:
    from typing import TypedDict
except ImportError:
    from typing_extensions import TypedDict


class RetrievalStatus(str, Enum):
    NOT_REQUIRED = "NOT_REQUIRED"
    NOT_STARTED = "NOT_STARTED"
    SUCCESS = "SUCCESS"
    INSUFFICIENT = "INSUFFICIENT"
    FAILED = "FAILED"
    # Legacy / Compatibility aliases
    NOT_RUN = "NOT_STARTED"
    PENDING = "NOT_STARTED"
    EMPTY = "INSUFFICIENT"
    PARTIAL = "INSUFFICIENT"


class EvidenceStatus(str, Enum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    NONE = "NONE"
    PARTIALLY_SUPPORTED = "PARTIALLY_SUPPORTED"
    FULLY_SUPPORTED = "FULLY_SUPPORTED"
    CONTRADICTORY = "CONTRADICTORY"
    # Legacy / Compatibility aliases
    NOT_EVALUATED = "PENDING"
    SUFFICIENT = "FULLY_SUPPORTED"
    PARTIAL = "PARTIALLY_SUPPORTED"
    INSUFFICIENT = "NONE"
    CANONICAL = "FULLY_SUPPORTED"


class CoverageStatus(str, Enum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    INCOMPLETE = "INCOMPLETE"
    COMPLETE = "COMPLETE"
    # Legacy / Compatibility aliases
    NOT_EVALUATED = "PENDING"
    PARTIAL = "INCOMPLETE"
    NOT_APPLICABLE = "NOT_REQUIRED"


class GroundingStatus(str, Enum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    FAILED = "FAILED"
    PASSED = "PASSED"
    # Legacy / Compatibility aliases
    NOT_EVALUATED = "PENDING"


class AnswerValidationStatus(str, Enum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    FAILED = "FAILED"
    PASSED = "PASSED"
    # Legacy / Compatibility aliases
    NOT_EVALUATED = "PENDING"


# Alias for compatibility with tests and callers
ValidationStatus = AnswerValidationStatus


class QualityStatus(str, Enum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    FAILED = "FAILED"
    PASSED = "PASSED"
    # Legacy aliases
    NOT_EVALUATED = "PENDING"


class RequirementStatus(str, Enum):
    PENDING = "PENDING"
    SUPPORTED = "SUPPORTED"
    PARTIAL = "PARTIAL"
    MISSING = "MISSING"
    CONTRADICTED = "CONTRADICTED"


class FinalResponseContract(TypedDict, total=False):
    """
    Authoritative final response contract.
    No downstream node may overwrite the semantic answer without an explicit state transition.
    """
    response_mode: str
    answer_source: str
    intent: str
    requirements: List[Dict[str, Any]]
    evidence_ids: List[str]
    claims: List[Dict[str, Any]]
    coverage: Dict[str, Any]
    grounding: Dict[str, Any]
    validation: Dict[str, Any]
    security: Dict[str, Any]
    quality: Dict[str, Any]
    content: str
    version: str


class AnswerOverwriteError(Exception):
    """Raised when planned_answer_source != final_answer_source without explicit transition."""
    pass


class GenerationStatus(str, Enum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    DETERMINISTIC = "DETERMINISTIC"
    DETERMINISTIC_RECOVERY = "DETERMINISTIC_RECOVERY"
    FAILED = "FAILED"
    # Legacy / Compatibility aliases
    NOT_RUN = "PENDING"
    FALLBACK = "FAILED"
    GENERATED = "SUCCESS"
    GREETING = "NOT_REQUIRED"
    HANDOFF = "NOT_REQUIRED"
    CANONICAL = "DETERMINISTIC"
    SAFE_FALLBACK = "FAILED"
    RECOVERED_DETERMINISTIC = "DETERMINISTIC_RECOVERY"


class ResponseMode(str, Enum):
    GREETING = "GREETING"
    HANDOFF = "HANDOFF"
    CANONICAL = "CANONICAL"
    YES_NO = "YES_NO"
    RAG_SINGLE = "RAG_SINGLE"
    RAG_MULTI = "RAG_MULTI"
    SAFE_FALLBACK = "SAFE_FALLBACK"
    # Aliases
    RAG = "RAG_SINGLE"
    PRIMARY_RAG = "RAG_SINGLE"


class AnswerSource(str, Enum):
    CANONICAL_FAQ = "CANONICAL_FAQ"
    PRIMARY_RAG = "PRIMARY_RAG"
    DETERMINISTIC = "DETERMINISTIC"
    DETERMINISTIC_RECOVERY = "DETERMINISTIC_RECOVERY"
    SAFE_FALLBACK = "SAFE_FALLBACK"
    HANDOFF = "HANDOFF"
    GREETING = "GREETING"
    CACHE = "CACHE"
    TOOL = "TOOL"
    PENDING = "PENDING"
    # Legacy aliases
    CANONICAL = "CANONICAL_FAQ"
    RAG = "PRIMARY_RAG"
    CLARIFICATION = "SAFE_FALLBACK"


class AnswerStatus(str, Enum):
    ANSWERED = "ANSWERED"
    PARTIAL = "PARTIAL"
    NEEDS_MORE_RETRIEVAL = "NEEDS_MORE_RETRIEVAL"
    CLARIFICATION = "CLARIFICATION"
    SAFE_FALLBACK = "SAFE_FALLBACK"
    QA_FAILED = "QA_FAILED"
    CONVERSATIONAL = "CONVERSATIONAL"
    HANDOFF = "CONVERSATIONAL"

    PENDING = "PENDING"
    ERROR = "SAFE_FALLBACK"


class AnswerPolarity(str, Enum):
    YES = "YES"
    NO = "NO"
    UNKNOWN = "UNKNOWN"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class RagMetrics(TypedDict, total=False):
    query_rewriting_time_ms: int
    embedding_time_ms: int
    retrieval_time_ms: int
    reranking_time_ms: int
    compression_time_ms: int
    total_time_ms: int
    best_similarity_score: float
    confidence: str          # "high" | "medium" | "low"
    is_cache_hit: bool
    collections_searched: List[str]
    recall_at_5: float
    precision_at_5: float
    mrr: float
    ndcg: float
    grounded_sentences: int
    total_sentences: int
    grounding_ratio: float


class AgentState(TypedDict, total=False):
    # ── Input ─────────────────────────────────────────────────────────────────
    request_id: str
    phone: str
    raw_message: str
    channel: str             # "whatsapp" | "email" | "web_chat"
    lead_id: int
    lead_name: str
    inbound_message_id: str  # Original inbound WhatsApp WAMID / message ID
    inbound_wamid: str       # Alias for inbound Meta WhatsApp message ID
    message_id: str          # Inbound message ID

    # ── Processing pipeline ───────────────────────────────────────────────────
    normalized_message: str          # after sanitization
    rewritten_query: str             # after query rewriting (if triggered)
    query_embedding: List[float]     # BGE-M3 embedding (1024-dim)
    intent: str                      # from IntentClassifier
    intent_path: str                 # Hierarchical intent path (e.g. "COURSE.skill_gap")
    intent_confidence: float         # 0.0–1.0 from authoritative hierarchical classifier
    canonical_intent: str
    business_intent: str
    informational_intent: str
    conversation_stage: str          # from ConversationStateMachine / ConversationPolicy
    conversation_state: str          # DB state (NEW | GREETING_SENT | ...)
    funnel_stage: str                # Normalized funnel stage (discovery | interest | learning | ...)
    dialogue_phase: Optional[str]    # Curriculum phase / progressive disclosure state (CURRICULUM_PHASE_1/2/3)

    # ── FAQ / Planner ─────────────────────────────────────────────────────────
    faq_mode: Optional[str]          # FAQ_HIT | HANDOFF | OUT_OF_SCOPE | LLM_NEEDED
    faq_answer: Optional[str]
    faq_intent_key: Optional[str]
    planner_route: Optional[str]     # ROUTE_FAQ | ROUTE_CACHE | ROUTE_RAG_LLM | ...
    planner_reason: Optional[str]
    planner_confidence: float        # 0.0–1.0

    # ── RAG ───────────────────────────────────────────────────────────────────
    rag_context: str
    rag_score: float
    rag_chunks: List[Dict[str, Any]]
    rag_metrics: RagMetrics
    rag_confidence: str              # "high" | "medium" | "low"
    retrieval_attempts: int
    progressive_retrieval_count: int

    # ── Memory ────────────────────────────────────────────────────────────────
    memory_context: str
    short_term_history: List[Dict[str, str]]
    conversation_summary: str        # from SemanticMemory.summary
    episodic_context: str            # from EpisodicMemory
    crm_context: str                 # from LongTermCRMMemory

    # ── LLM ───────────────────────────────────────────────────────────────────
    system_prompt: str
    prompt_version: str
    llm_model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    llm_latency_ms: int
    llm_retry_count: int
    response_generation_attempt: int # 0 = original generation, 1 = one regeneration (max 1)

    # ── Output ────────────────────────────────────────────────────────────────
    response: str
    hit_type: str                    # FAQ_HIT | CACHE | RAG_LLM | LLM | FALLBACK
    sentiment: str

    # ── Validation & Quality ──────────────────────────────────────────────────
    validation_passed: bool
    validation_reason: str
    quality_score: float
    quality_passed: bool
    quality_reason: str
    grounding_passed: bool           # Answer Grounding Validator
    grounding_ratio: float
    customer_response_valid: bool    # Customer Response Contract Safety Validator
    failed_checks: List[str]

    # ── CTA & Adaptive Length ─────────────────────────────────────────────────
    cta_type: str                    # "none" | "soft" | "consultation" | "website"
    target_word_count: int           # Adaptive target (20-150 depending on stage/intent)

    # ── Control flow ─────────────────────────────────────────────────────────
    handoff_triggered: bool
    handoff_reason: Optional[str]
    is_rate_limited: bool
    is_injection: bool
    is_oos: bool
    early_exit: bool                 # True if pipeline stopped early (FAQ/CACHE/HANDOFF)
    early_exit_reason: str

    # ── Observability ─────────────────────────────────────────────────────────
    total_latency_ms: int
    step_latencies: Dict[str, float] # {"STEP_NAME": latency_ms}
    token_budget: Dict[str, int]
    ab_prompt_variant: str           # "A" | "B" | "C"

    # ── Context Keys ─────────────────────────────────────────────────────────
    memory: Union[Dict[str, Any], str]
    retrieval_context: Any
    quality: Union[Dict[str, Any], str]
    next_action: str
    wants_consultation: bool
    consultation_requested_this_turn: bool

    # ── CTA Dialogue State ───────────────────────────────────────────────────
    pending_cta_type: Optional[str]
    pending_cta_topic: Optional[str]
    pending_cta_payload: Optional[Dict[str, Any]]
    affirmation_resolution: Optional[str]

    # ── Sales & Handoff ──────────────────────────────────────────────────────
    sales_intent: Optional[str]
    sales_intent_confidence: float
    handoff_eligible: bool
    handoff_action_required: bool
    knowledge_required: bool
    retrieval_required: bool
    grounding_required: bool

    # ── RAG Requirement Control ───────────────────────────────────────────────
    rag_required: bool
    rag_satisfied: bool
    evidence_sufficient: bool

    # ── Notification Eligibility ─────────────────────────────────────────────
    notification_eligible: bool
    notification_suppressed_reason: Optional[str]

    # ── Global Request Budget ────────────────────────────────────────────────
    deadline_remaining_ms: int

    # ── Answer Lineage & Evidence ────────────────────────────────────────────
    current_user_query: str
    evidence_ids: List[str]
    retrieved_evidence: List[Dict[str, Any]]
    retrieval_candidate_ids: List[str]
    reranked_candidate_ids: List[str]
    selected_evidence_ids: List[str]
    generation_context_ids: List[str]
    required_answer_slots: List[str]
    atomic_queries: List[Dict[str, Any]]
    evidence_consistency_passed: bool
    provenance_passed: bool

    # ── Canonical Knowledge ──────────────────────────────────────────────────
    canonical_faq_id: Optional[str]
    canonical_answer: Optional[str]
    canonical_facts: List[Dict[str, Any]]
    is_canonical_hit: bool
    allowed_collections: List[str]
    required_facts: List[str]
    forbidden_topics: List[str]
    resolved_query: Dict[str, Any]
    query_plan: Dict[str, Any]
    answer_type: str
    is_static_fallback: bool
    slot_coverage_score: float
    grounded: bool
    grounding_score: float

    # ── Explicit Typed State Attributes (Phase 2 & 15) ──────────────────────
    response_mode: str                 # GREETING | HANDOFF | CANONICAL | YES_NO | RAG_SINGLE | RAG_MULTI | SAFE_FALLBACK
    retrieval_status: str              # NOT_REQUIRED | NOT_STARTED | SUCCESS | INSUFFICIENT | FAILED
    retrieval_relevance_score: float
    retrieval_relevance_confidence: float
    evidence_status: str               # NOT_REQUIRED | PENDING | NONE | PARTIALLY_SUPPORTED | FULLY_SUPPORTED | CONTRADICTORY
    evidence_support_score: float
    evidence_confidence: float
    coverage_status: str               # NOT_REQUIRED | PENDING | INCOMPLETE | COMPLETE
    coverage_score: float
    coverage_confidence: float
    grounding_status: str              # NOT_REQUIRED | PENDING | FAILED | PASSED
    grounding_confidence: float
    answer_validation_status: str      # NOT_REQUIRED | PENDING | FAILED | PASSED
    answer_validation_score: float
    answer_validation_confidence: float
    validation_status: str             # NOT_REQUIRED | PENDING | FAILED | PASSED
    quality_status: str                # NOT_REQUIRED | PENDING | FAILED | PASSED
    generation_status: str             # NOT_REQUIRED | PENDING | SUCCESS | DETERMINISTIC | DETERMINISTIC_RECOVERY | FAILED
    planned_answer_source: str         # Intended source before execution
    answer_source: str                 # CANONICAL_FAQ | PRIMARY_RAG | DETERMINISTIC_RECOVERY | SAFE_FALLBACK | HANDOFF | GREETING | CACHE | TOOL
    answer_status: str                 # ANSWERED | PARTIAL | NEEDS_MORE_RETRIEVAL | CLARIFICATION | SAFE_FALLBACK | QA_FAILED | CONVERSATIONAL
    answer_polarity: str               # YES | NO | UNKNOWN | NOT_APPLICABLE
    final_confidence: float
    final_response: str
    final_customer_answer: str
    final_response_contract: Optional[Dict[str, Any]]

    # ── Requirements Tracking (Phase 5 & 6) ──────────────────────────────────
    raw_query: str
    normalized_query: str
    semantic_query: str
    requirements: List[Dict[str, Any]]
    requirement_results: List[Dict[str, Any]]
    missing_requirements: List[str]
    fulfilled_requirements: List[str]
    requested_requirements: List[str]

    # ── Latencies ─────────────────────────────────────────────────────────────
    retrieval_latency_ms: int
    generation_latency_ms: int

    # ── Error & Fallback ─────────────────────────────────────────────────────
    generation_error: Optional[str]
    generation_error_type: Optional[str]
    fallback_used: bool
    fallback_reason: Optional[str]
    is_code_error: bool
    candidate_count: int
    selected_evidence_count: int
    generation_context_count: int
    generation_skipped: bool
    source_support_status: str
    query_expansions: List[str]


def create_initial_state(
    request_id: str,
    phone: str,
    raw_message: str,
    channel: str = "whatsapp",
    lead_id: int = 0,
    lead_name: str = "there",
    inbound_message_id: str = "",
    inbound_wamid: str = "",
    message_id: str = "",
) -> AgentState:
    """Create a fresh AgentState initialized with explicit typed defaults."""
    resolved_inbound_id = inbound_wamid or inbound_message_id or message_id or request_id
    return AgentState(
        request_id=request_id,
        phone=phone,
        raw_message=raw_message,
        channel=channel,
        lead_id=lead_id,
        lead_name=lead_name,
        inbound_message_id=resolved_inbound_id,
        inbound_wamid=resolved_inbound_id,
        message_id=resolved_inbound_id,
        normalized_message="",
        rewritten_query="",
        query_embedding=[],
        intent="UNKNOWN",
        intent_path="",
        intent_confidence=0.0,
        canonical_intent="",
        business_intent="",
        informational_intent="",
        conversation_stage="discovery",
        conversation_state="NEW",
        funnel_stage="discovery",
        dialogue_phase=None,
        faq_mode=None,
        faq_answer=None,
        faq_intent_key=None,
        planner_route=None,
        planner_reason=None,
        planner_confidence=0.0,
        rag_context="",
        rag_score=0.0,
        rag_chunks=[],
        rag_metrics={},
        rag_confidence="low",
        memory_context="",
        short_term_history=[],
        conversation_summary="",
        episodic_context="",
        crm_context="",
        system_prompt="",
        prompt_version="",
        llm_model="",
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        llm_latency_ms=0,
        llm_retry_count=0,
        response="",
        hit_type="LLM",
        sentiment="neutral",
        validation_passed=False,
        validation_reason="",
        quality_score=0.0,
        quality_passed=False,
        quality_reason="",
        grounding_passed=True,
        grounding_ratio=1.0,
        customer_response_valid=False,
        failed_checks=[],
        cta_type="none",
        target_word_count=80,
        handoff_triggered=False,
        handoff_reason=None,
        is_rate_limited=False,
        is_injection=False,
        is_oos=False,
        early_exit=False,
        early_exit_reason="",
        total_latency_ms=0,
        step_latencies={},
        token_budget={"collection": "faq"},
        ab_prompt_variant="A",
        memory={},
        retrieval_context="",
        quality={},
        next_action="",
        retrieval_attempts=0,
        progressive_retrieval_count=0,
        wants_consultation=False,
        consultation_requested_this_turn=False,
        pending_cta_type=None,
        pending_cta_topic=None,
        pending_cta_payload=None,
        affirmation_resolution=None,
        sales_intent=None,
        sales_intent_confidence=0.0,
        handoff_eligible=False,
        handoff_action_required=False,
        knowledge_required=True,
        retrieval_required=True,
        grounding_required=True,
        rag_required=False,
        rag_satisfied=False,
        evidence_sufficient=False,
        notification_eligible=False,
        notification_suppressed_reason=None,
        response_generation_attempt=0,
        deadline_remaining_ms=10000,
        current_user_query=raw_message,
        evidence_ids=[],
        retrieved_evidence=[],
        retrieval_candidate_ids=[],
        reranked_candidate_ids=[],
        selected_evidence_ids=[],
        generation_context_ids=[],
        required_answer_slots=[],
        atomic_queries=[],
        evidence_consistency_passed=True,
        provenance_passed=True,
        canonical_faq_id=None,
        canonical_answer=None,
        canonical_facts=[],
        is_canonical_hit=False,
        allowed_collections=[],
        required_facts=[],
        forbidden_topics=[],
        resolved_query={},
        query_plan={},
        answer_type="DETAIL",
        is_static_fallback=False,
        slot_coverage_score=1.0,
        grounded=True,
        grounding_score=1.0,
        # Explicit typed state values
        response_mode=ResponseMode.RAG_SINGLE.value,
        retrieval_status=RetrievalStatus.NOT_STARTED.value,
        retrieval_relevance_score=0.0,
        retrieval_relevance_confidence=0.0,
        evidence_status=EvidenceStatus.PENDING.value,
        evidence_support_score=0.0,
        evidence_confidence=0.0,
        coverage_status=CoverageStatus.PENDING.value,
        coverage_score=0.0,
        coverage_confidence=0.0,
        grounding_status=GroundingStatus.PENDING.value,
        grounding_confidence=0.0,
        answer_validation_status=AnswerValidationStatus.PENDING.value,
        answer_validation_score=0.0,
        answer_validation_confidence=0.0,
        validation_status=ValidationStatus.PENDING.value,
        quality_status=QualityStatus.PENDING.value,
        generation_status=GenerationStatus.PENDING.value,
        planned_answer_source=AnswerSource.PENDING.value,
        answer_source=AnswerSource.PENDING.value,
        answer_status=AnswerStatus.PENDING.value,
        answer_polarity=AnswerPolarity.NOT_APPLICABLE.value,
        final_confidence=0.0,
        final_response="",
        final_customer_answer="",
        final_response_contract=None,
        raw_query=raw_message,
        normalized_query="",
        semantic_query="",
        requirements=[],
        requirement_results=[],
        missing_requirements=[],
        fulfilled_requirements=[],
        requested_requirements=[],
        retrieval_latency_ms=0,
        generation_latency_ms=0,
        generation_error=None,
        generation_error_type=None,
        fallback_used=False,
        fallback_reason=None,
        is_code_error=False,
        candidate_count=0,
        selected_evidence_count=0,
        generation_context_count=0,
        generation_skipped=False,
        source_support_status=EvidenceStatus.PENDING.value,
        query_expansions=[],
    )
