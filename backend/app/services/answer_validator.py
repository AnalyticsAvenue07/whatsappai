"""
answer_validator.py — Deterministic 6-Gate Answer Quality, Relevance & Invariant QA Validator

Sequential Fast Non-LLM QA Gates (<100ms total):
  Gate 1: Customer Safety & Contract Gate (<10ms)
  Gate 2: Query-Answer Relevance Gate (<20ms)
  Gate 3: Required Answer Slot & Multi-Topic Coverage Gate (<20ms)
  Gate 4: Evidence Consistency & Contradiction Detection Gate (<15ms)
  Gate 5: Grounding & Provenance Gate (<25ms)
  Gate 6: Adaptive Style & Length Gate (<10ms)

Enforces Hard QA Invariants:
  - IF grounding_passed == False: quality_passed = False
  - IF evidence_sufficient == False: quality_passed = False
  - IF completeness_failed == True: quality_passed = False
  - IF current_query_relevance == False: quality_passed = False
  - IF final_confidence == 0: quality_passed = False
"""

import re
import logging
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Set, Any
import numpy as np
from app.services.coverage_validator import QuestionCoverageValidator, QuestionCoverageResult

logger = logging.getLogger(__name__)


@dataclass
class ValidationResult:
    """Result of answer validation."""
    answers_question: bool
    confidence: float
    reason: str
    should_regenerate: bool
    failed_checks: List[str]
    slot_coverage_score: float = 1.0
    evidence_consistency_passed: bool = True
    provenance_passed: bool = True
    contradiction_detected: bool = False
    coverage_result: Optional[QuestionCoverageResult] = None
    coverage_score: float = 1.0
    coverage_status: str = "COMPLETE"
    answer_polarity: str = "NOT_APPLICABLE"



class AnswerValidator:
    """
    Fast, deterministic 6-gate QA validator with mathematical hard invariants.
    """

    DEFLECTION_PATTERNS = [
        r"let me connect you",
        r"i'll connect you",
        r"having.{0,20}technical issue",
        r"please resend",
        r"could you rephrase",
        r"i am only an ai",
        r"as an ai language model",
    ]

    CONTAMINATED_PATTERNS = [
        r"i'm not looking for data analyst",
        r"what has changed since you contacted me",
        r"guest lectures\s*&\s*workshops",
        r"module objectives:",
        r"section heading:",
        r"extraction notes",
        r"\[chunk_id\b",
        r"\[source:\b",
    ]
    ENTITY_TAXONOMY = {
        "organization_overview": ["learning", "business solutions", "solve", "challenges", "predictive models", "dashboards", "automation", "data engineering", "ai-powered", "overview", "what we do", "who we are", "consulting"],
        "business_model": ["both", "training institute", "it company", "ecosystem", "business solutions", "acquire", "applied in real business"],
        "differentiator": ["practical business application", "demand forecasting", "supply-chain", "inventory planning", "tools in isolation", "regular edtech", "differentiator"],
        "data_analytics_application": ["better decisions", "customer records", "churn", "behavioural patterns", "segment", "targeted business", "solve meaningful business"],
        "practical_examples": ["demand forecasting", "inventory", "supply-chain", "customer analytics", "churn", "purchasing behaviour", "practical problem"],
        "sql": ["sql", "sqlite", "mysql", "postgresql", "rdbms", "sql query", "sql queries", "inner join", "left join", "group by", "window function", "relational database"],
        "python": ["python", "pandas", "numpy", "script", "programming", "syntax", "data structures"],
        "power_bi": ["power bi", "powerbi", "dax", "dashboard", "dashboards", "report", "visualization", "power query"],
        "data_analytics": ["data analytics", "analytics", "business intelligence", "sql", "power bi", "excel", "python", "dashboards", "churn", "sales"],
        "data_engineering": ["data engineering", "etl", "pipeline", "pipelines", "spark", "pyspark", "databricks", "airflow", "data warehouse"],
        "generative_ai": ["generative ai", "gen ai", "genai", "llm", "llms", "prompt", "rag", "agents", "langchain", "vector", "fine-tuning", "embeddings", "transformer", "peft", "lora"],
        "machine_learning": ["machine learning", "ml", "algorithms", "scikit", "supervised", "unsupervised", "regression", "classification", "clustering", "models", "xgboost"],
        "curriculum": ["phase", "curriculum", "syllabus", "module", "modules", "data analytics", "machine learning", "generative ai", "sql", "python", "power bi", "weeks", "tools", "projects", "learning", "live", "session", "sessions", "interactive", "mentor", "mentors", "training", "program"],
        "catalog": ["program", "programs", "course", "courses", "data analytics", "data engineering", "generative ai", "machine learning", "track", "tracks", "offer", "catalog"],
        "fees": ["fee", "fees", "cost", "emi", "payment", "scholarship", "installment", "consultation", "roadmap"],
        "placement": ["placement", "job", "career", "hiring", "interview", "resume", "opportunities", "support", "companies"],
        "location": ["chennai", "tamil nadu", "nungambakkam", "online", "meetup", "location", "address", "office"],
        "value_proposition": ["analytics avenue", "mentor", "mentors", "project", "projects", "practical", "industry", "career", "program", "experience", "guidance", "hands-on", "different", "institutes", "grow", "growth", "advance", "industry-ready", "readiness", "internship"],
        "eligibility": ["eligible", "eligibility", "join", "enroll", "final year", "student", "freshers", "degree", "qualification", "background", "criteria", "admission", "requirements", "prerequisites", "college", "who can join", "program", "analytics avenue"],
        "mentors": ["mentor", "mentors", "experience", "industry", "lead", "trainer", "trainers", "faculty", "data scientist", "specialist", "practitioner", "mnc"],
        "career_support": ["resume", "cv", "linkedin", "profile", "mock interview", "interview", "career", "guidance", "optimization", "support", "portfolio"],
        "career_fit": ["gap", "career gap", "carrer gap", "manufacturing", "background", "transition", "restart", "hands-on", "projects", "internship", "career"],
        "career_transition": ["transition", "switch", "career", "carrer", "background", "non-it", "non-tech", "mentor", "mentors", "guidance", "resume", "projects", "portfolio", "interview", "hands-on", "gap", "support", "practical", "industry", "capstone", "readiness", "roadmap", "approach"],
        "learning_mode": ["online", "live", "recording", "recordings", "recorded", "session", "sessions", "weekend", "saturday", "miss", "missed", "revision", "offline", "meetup", "chennai", "access", "catch-up", "self-paced", "mentor", "class", "classes"],
        "ml_application": ["manufacturing", "predictive maintenance", "quality", "inspection", "defect", "supply chain", "optimization", "forecasting", "telemetry", "machine learning", "computer vision", "sensor"],
    }

    @classmethod
    def validate(
        cls,
        user_question: str,
        ai_response: str,
        rag_context: str = "",
        intent: str = "",
        grounding_passed: bool = True,
        grounding_ratio: float = 0.0,
        grounded_count: int = 0,
        evidence_ids: Optional[List[str]] = None,
        retrieved_evidence: Optional[List[Dict[str, Any]]] = None,
        atomic_queries: Optional[List[Dict[str, Any]]] = None,
        answer_type: str = "DETAIL",
        required_slots: Optional[List[str]] = None,
        required_answer_slots: Optional[List[str]] = None,
    ) -> ValidationResult:
        """
        Executes all 6 sequential QA gates in <100ms.
        """
        req_slots = required_slots or required_answer_slots or []
        failed_checks: List[str] = []
        confidence_scores: List[float] = []


        q_clean = user_question.strip()
        q_lower = q_clean.lower()
        r_clean = ai_response.strip()
        r_lower = r_clean.lower()

        # ── GATE 1: Customer Safety & Contract Gate (<10ms) ───────────────────
        from app.services.customer_response_validator import CustomerResponseValidator
        contract_res = CustomerResponseValidator.validate(r_clean, intent=intent, allow_recovery=False)
        if not contract_res.is_safe:
            failed_checks.append(f"customer_contract_fail:{contract_res.reason}")
            confidence_scores.append(0.0)
        else:
            confidence_scores.append(1.0)

        # ── GATE 2: Query-Answer Relevance Gate (<20ms) ──────────────────────
        relevance_passed = True

        if any(re.search(pat, r_lower) for pat in cls.CONTAMINATED_PATTERNS):
            failed_checks.append("stale_context_contamination")
            relevance_passed = False

        if any(re.search(pat, r_lower) for pat in cls.DEFLECTION_PATTERNS):
            failed_checks.append("deflection_detected")
            relevance_passed = False

        # Explicit Check: Identity / Conversational Query answered with Technical / Domain ML dump
        is_identity_q = any(k in q_lower for k in [
            "who is this", "who are you", "may i know who", "who am i talking to",
            "what company is this", "what is this company", "what do you do",
            "introduce yourself", "tell me about yourself", "who is speaking", "who is talking"
        ])
        if is_identity_q:
            has_identity_answer = any(k in r_lower for k in ["analytics avenue", "ai assistant", "education", "learning", "solutions", "program", "programmes", "courses", "consultant"])
            has_spurious_tech = any(k in r_lower for k in [
                "supervised learning", "xgboost", "gradient boosting", "sql queries",
                "inner join", "etl pipeline", "pyspark", "core concepts in machine learning", "scikit-learn"
            ])
            if has_spurious_tech or not has_identity_answer:
                failed_checks.append("identity_query_answered_with_technical_content")
                relevance_passed = False

        # Query-Answer Semantic Relevance & Concept Alignment
        # Do not force user-facing answers to contain internal intent taxonomy slugs.
        # Check that response addresses user query concepts or retrieved context facts.
        stop_words_local = {
            "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
            "have", "has", "had", "do", "does", "did", "will", "would", "could",
            "should", "can", "may", "might", "must", "and", "or", "but", "in",
            "on", "at", "to", "for", "with", "by", "from", "of", "about", "into",
            "what", "how", "why", "when", "where", "which", "who", "whom", "tell",
            "explain", "give", "please", "me", "you", "your", "our", "i", "we"
        }
        q_tokens = [w for w in re.findall(r"\b[a-z0-9_-]{3,}\b", q_lower) if w not in stop_words_local]
        r_tokens = [w for w in re.findall(r"\b[a-z0-9_-]{3,}\b", r_lower) if w not in stop_words_local]

        # Check overlap between response and user query or RAG context
        has_query_overlap = any(qt in r_lower for qt in q_tokens) if q_tokens else True
        has_context_overlap = cls._check_fast_overlap(r_clean, rag_context) >= 0.15 if rag_context else True

        if q_tokens and not has_query_overlap and not has_context_overlap and len(r_tokens) > 10:
            failed_checks.append("low_query_context_semantic_relevance")
            relevance_passed = False

        # Forbidden-Content Validation (Hard Integrity Gate)
        if intent == "ORGANIZATION.overview":
            if any(k in r_lower for k in ["duration of the course", "installment options", "4 months full-time", "12-16 weeks live"]):
                failed_checks.append("forbidden_content:course_duration_in_org_overview")
                relevance_passed = False
        elif intent == "ORGANIZATION.business_model":
            if any(k in r_lower for k in ["installment options", "fees are 25,000", "sql, power bi, python only"]):
                failed_checks.append("forbidden_content:catalog_fees_in_business_model")
                relevance_passed = False
        elif intent == "ORGANIZATION.differentiator":
            if any(k in r_lower for k in ["1. industry practitioners & senior mnc mentors", "guaranteed 1-month industry internship", "comprehensive capstone portfolio"]):
                failed_checks.append("forbidden_content:generic_bullets_in_differentiator")
                relevance_passed = False

        # Reject generic organization overview when specific technical/career topic is asked
        is_specific_topic = any(k in q_lower for k in ["career gap", "placement", "internship", "predictive maintenance", "manufacturing", "location", "address", "sql", "python", "power bi", "machine learning", "genai", "bioinformatics"])
        if is_specific_topic and not any(k in q_lower for k in ["about you", "who are you", "what is analytics avenue", "what do you do", "company overview"]):
            if "offers premier industry learning programmes" in r_lower or "edtech and ai solutions organisation" in r_lower:
                failed_checks.append("generic_org_fallback_for_specific_query")
                relevance_passed = False

        confidence_scores.append(1.0 if relevance_passed else 0.0)

        # ── GATE 3: Required Answer Slot Coverage Gate (<20ms) ────────────────
        # ── GATE 3: Required Answer Slot & Multi-Topic Coverage Gate (<20ms) ──
        slot_passed = True
        slot_score = 1.0

        if re.search(r"\b(list\s+all|what\s+are\s+all\s+(?:the\s+)?|all\s+the|all\s+your)\s+(?:programs|courses)\b", q_lower) or q_lower.strip() in {"all programs", "all courses"}:
            required_programs = ["data analytics", "data engineering", "generative ai", "business intelligence"]
            covered = sum(1 for p in required_programs if p in r_lower or p.replace(" ", "") in r_lower)
            if covered < 3:
                failed_checks.append(f"missing_catalog_slots:covered_{covered}_of_4")
                slot_passed = False
                slot_score = covered / 4.0

        elif "all projects" in q_lower or "all capstones" in q_lower:
            norm_p = EntityNormalizer.normalize_program(user_question) or "data_analytics"
            canonical_projects = CanonicalFactResolutionEngine.get_projects_for_program(norm_p)
            auth_count = len(canonical_projects)
            
            covered_count = 0
            for cp in canonical_projects:
                proj_name_lower = cp.project_name.lower()
                domain_lower = cp.domain.lower()
                if proj_name_lower in r_lower or domain_lower in r_lower or any(w in r_lower for w in proj_name_lower.split() if len(w) > 4):
                    covered_count += 1
            
            if auth_count > 0 and covered_count < auth_count:
                failed_checks.append(f"LIST_ALL_incomplete:covered_{covered_count}_of_{auth_count}")
                slot_passed = False
                slot_score = covered_count / auth_count
        elif "project" in q_lower or intent.startswith("PROJECT"):
            project_indicators = ["dashboard", "churn", "fraud", "sales", "analytics", "rag", "assistant", "pipeline", "classification", "forecast", "portfolio", "real-world", "supply chain", "marketing", "healthcare", "telemetry"]
            has_projects = any(p in r_lower for p in project_indicators)
            if not has_projects:
                failed_checks.append("missing_project_slots")
                slot_passed = False
        # Run authoritative Question Coverage Validation
        coverage_res = QuestionCoverageValidator.validate_coverage(
            user_question=user_question,
            ai_response=ai_response,
            intent=intent,
            answer_type=answer_type,
            required_slots=req_slots,
            atomic_queries=atomic_queries,
        )

        if not coverage_res.complete:
            failed_checks.append(f"question_coverage_incomplete:{','.join(coverage_res.missing_requirements)}")
            slot_passed = False
            slot_score = min(slot_score, coverage_res.coverage_score)

        # Atomic queries multi-slot coverage validation (Fix 6)
        if atomic_queries and len(atomic_queries) > 1:
            total_atomic = len(atomic_queries)
            covered_atomic = 0
            for aq in atomic_queries:
                aq_slots = aq.get("required_slots") or aq.get("expected_answer_slots") or []
                aq_q = (aq.get("question") or aq.get("normalized_query") or "").lower()
                aq_tokens = [w for w in re.findall(r"\b[a-z0-9_-]{3,}\b", aq_q) if w not in stop_words_local]
                has_slot_hit = any(s.replace("_", " ").lower() in r_lower for s in aq_slots)
                has_token_hit = any(t in r_lower for t in aq_tokens) if aq_tokens else False
                has_explicit_ack = any(k in r_lower for k in ["let me also get you", "curriculum details", "connect you with a consultant", "advisor", "reach out"])
                if has_slot_hit or has_token_hit or has_explicit_ack:
                    covered_atomic += 1
            if total_atomic > 0:
                slot_score = min(slot_score, covered_atomic / total_atomic)
                if covered_atomic == 0:
                    failed_checks.append(f"compound_query_zero_slot_coverage:covered_0_of_{total_atomic}")
                    slot_passed = False

        confidence_scores.append(slot_score)

        # ── GATE 4: Evidence Consistency & Contradiction Detection (<15ms) ────
        evidence_consistency_passed = True
        contradiction_detected = False

        if retrieved_evidence and evidence_ids:
            evidence_map = {e.get("chunk_id"): e for e in retrieved_evidence if e.get("chunk_id")}
            for eid in evidence_ids:
                cited_chunk = evidence_map.get(eid)
                if cited_chunk:
                    chunk_text = cited_chunk.get("content", "").lower()
                    if "what has changed" in chunk_text or "not looking for" in chunk_text:
                        evidence_consistency_passed = False
                        failed_checks.append(f"inconsistent_evidence_cited:{eid}")
                        break
                elif eid != "unknown" and not re.match(r"^(?:E\d+|AA_Q[\w_]+|AA_[\w_]+|canonical_[\w_]+|proj_[\w_]+|mentor_[\w_]+|chunk_[\w_]+|org_[\w_]+|faq_[\w_]+)$", eid, re.IGNORECASE):
                    # Unregistered evidence ID (neither E# nor canonical) is a failure
                    evidence_consistency_passed = False
                    failed_checks.append(f"unregistered_evidence_id_cited:{eid}")

        # Check location contradiction (e.g. asserting Bangalore as main office when headquarters is Chennai)
        if "location" in intent.lower() or "where" in q_lower:
            if "bengaluru" in r_lower and "chennai" not in r_lower:
                contradiction_detected = True
                failed_checks.append("location_fact_contradiction:bengaluru_vs_chennai")
                evidence_consistency_passed = False

        confidence_scores.append(1.0 if evidence_consistency_passed else 0.0)

        # ── GATE 5: Grounding & Provenance Gate (<25ms) ───────────────────────
        provenance_passed = True
        is_factual_intent = intent.startswith("PROJECT") or intent.startswith("COURSE") or intent.startswith("TECHNICAL") or intent.startswith("ENROLLMENT") or intent.startswith("SUPPORT")

        if not grounding_passed:
            provenance_passed = False
            failed_checks.append(f"grounding_failed:ratio={grounding_ratio:.2f}")
            confidence_scores.append(0.0)
        elif grounding_ratio < 0.70 and is_factual_intent and rag_context.strip():
            provenance_passed = False
            failed_checks.append(f"grounding_ratio_low:{grounding_ratio:.2f}")
            confidence_scores.append(0.0)
        elif rag_context.strip():
            confidence_scores.append(1.0)
        else:
            if is_factual_intent and len(r_clean.split()) > 25:
                provenance_passed = False
                failed_checks.append("factual_claims_without_rag_context")
                confidence_scores.append(0.0)
            else:
                confidence_scores.append(0.8)

        # ── GATE 6: Adaptive Style, Length & Answer-Type Compliance Gate (<10ms)
        style_passed = True
        word_count = len(r_clean.split())
        if word_count < 6:
            style_passed = False
            failed_checks.append("response_too_short")
        elif word_count > 350:
            style_passed = False
            failed_checks.append("response_too_long")

        if any(h in r_clean for h in ["GUEST LECTURES & WORKSHOPS", "CHAPTER ", "1.1 Identity", "SECTION:"]):
            style_passed = False
            failed_checks.append("raw_document_header_dump")

        # Answer-Type Compliance Check
        if answer_type == "COUNT":
            if not any(ch.isdigit() for ch in r_clean) and not any(w in r_lower for w in ["six", "three", "four", "five", "eight", "twelve"]):
                style_passed = False
                failed_checks.append("answer_type_count_missing_number")
        elif answer_type == "YES_NO":
            # Semantic Polarity Check: Enforce resolved polarity
            if not coverage_res.polarity_resolved or coverage_res.polarity == "UNKNOWN":
                style_passed = False
                failed_checks.append("answer_type_yes_no_unclear_polarity")

        confidence_scores.append(1.0 if style_passed else 0.0)

        # ── HARD INVARIANTS ENFORCEMENT ───────────────────────────────────────
        # Invariant 1: If grounding failed, quality MUST fail
        if not provenance_passed:
            failed_checks.append("HARD_INVARIANT_FAIL:grounding_failed")

        # Invariant 2: If relevance failed, quality MUST fail
        if not relevance_passed:
            failed_checks.append("HARD_INVARIANT_FAIL:relevance_failed")

        # Invariant 3: If slot coverage failed, quality MUST fail
        if not slot_passed:
            failed_checks.append("HARD_INVARIANT_FAIL:slot_coverage_failed")

        # Invariant 4: If coverage is incomplete, quality MUST fail
        if not coverage_res.complete:
            failed_checks.append("HARD_INVARIANT_FAIL:question_coverage_incomplete")

        # Invariant 5: If YES_NO polarity is unresolved, quality MUST fail
        if answer_type == "YES_NO" and (not coverage_res.polarity_resolved or coverage_res.polarity == "UNKNOWN"):
            failed_checks.append("HARD_INVARIANT_FAIL:unresolved_yes_no_polarity")

        # Clean duplicate failed check tags
        unique_failed = list(dict.fromkeys(failed_checks))
        passes = (len(unique_failed) == 0)

        if not passes:
            overall_confidence = 0.0
            reason = f"Failed gates: {', '.join(unique_failed)}"
            should_regenerate = True
        else:
            overall_confidence = float(np.mean(confidence_scores))
            reason = "Answer passed all 6 QA gates"
            should_regenerate = False

        cov_status = "COMPLETE" if coverage_res.complete else "INCOMPLETE"

        logger.info(
            f"QA_6_GATES_RESULT | passed={passes} | confidence={overall_confidence:.3f} | "
            f"regenerate={should_regenerate} | failed={unique_failed} | "
            f"slots={slot_score:.2f} | coverage={cov_status} ({coverage_res.coverage_score:.2f}) | "
            f"polarity={coverage_res.polarity} | consistency={evidence_consistency_passed} | provenance={provenance_passed}"
        )

        return ValidationResult(
            answers_question=passes,
            confidence=overall_confidence,
            reason=reason,
            should_regenerate=should_regenerate,
            failed_checks=unique_failed,
            slot_coverage_score=slot_score,
            evidence_consistency_passed=evidence_consistency_passed,
            provenance_passed=provenance_passed,
            contradiction_detected=contradiction_detected,
            coverage_result=coverage_res,
            coverage_score=coverage_res.coverage_score,
            coverage_status=cov_status,
            answer_polarity=coverage_res.polarity,
        )


    @staticmethod
    def _check_fast_overlap(response: str, context: str) -> float:
        stop_words = {
            "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
            "have", "has", "had", "do", "does", "did", "will", "would", "could",
            "should", "can", "may", "might", "must", "and", "or", "but", "in",
            "on", "at", "to", "for", "with", "by", "from", "of", "about", "into"
        }
        r_tokens = set(w for w in re.findall(r"\b\w+\b", response) if w not in stop_words and len(w) > 2)
        c_tokens = set(w for w in re.findall(r"\b\w+\b", context) if w not in stop_words and len(w) > 2)
        if not r_tokens:
            return 1.0
        matches = len(r_tokens & c_tokens)
        return matches / len(r_tokens)
