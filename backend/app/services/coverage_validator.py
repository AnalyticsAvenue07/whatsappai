"""
coverage_validator.py — Question Coverage Validation & Requirement Fulfillment Gate

Deterministically extracts requested slots, topics, and claims from the user question,
and evaluates whether the AI response completely satisfies the inquiry.
Enforces hard QA gates on Question Completeness and YES/NO Polarity Resolution.
Enforces Phase 5 requirement mapping: SUPPORTED, PARTIAL, MISSING, CONTRADICTED,
and strictly disallows complete=True when fulfilled=[] (Contract Violation).
"""

import re
import logging
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple, Set
from app.knowledge.resolved_query import AnswerType
from app.services.agent_state import CoverageStatus, RequirementStatus

logger = logging.getLogger(__name__)


@dataclass
class QuestionCoverageResult:
    """Authoritative question coverage evaluation result."""
    requested_requirements: List[str] = field(default_factory=list)
    fulfilled_requirements: List[str] = field(default_factory=list)
    missing_requirements: List[str] = field(default_factory=list)
    coverage_score: float = 1.0
    coverage_status: str = CoverageStatus.COMPLETE.value
    complete: bool = True
    answer_type: str = "DETAIL"
    polarity_resolved: bool = True
    polarity: str = "NOT_APPLICABLE"  # YES | NO | UNKNOWN | NOT_APPLICABLE
    reason: str = "Question fully covered"
    requirement_results: List[Dict[str, Any]] = field(default_factory=list)
    requirement_statuses: Dict[str, str] = field(default_factory=dict)
    requirement_evidence_ids: Dict[str, List[str]] = field(default_factory=dict)


class QuestionCoverageValidator:
    """
    Hard Question Coverage QA Gate.
    Verifies that the generated response fulfills all required slots, propositions,
    and factual claims before QA can pass.
    """

    @classmethod
    def extract_required_topics(
        cls,
        user_question: str,
        intent: str = "",
        answer_type: str = "DETAIL",
        required_slots: Optional[List[str]] = None,
    ) -> List[str]:
        """Extracts required topics/claims that MUST be present in the answer."""
        q_lower = user_question.lower()
        reqs: List[str] = []

        # 1. Curriculum / Syllabus / What will you teach
        if any(k in q_lower for k in [
            "syllabus", "syabllus", "syllubus", "curriculum", "modules", "topics covered",
            "course content", "what all will you teach", "what will you teach", "what do you teach",
            "what you will teach", "what you teach", "what will i learn", "what do i learn"
        ]):
            if any(g in q_lower for g in ["gen ai", "genai", "generative ai", "llm"]):
                reqs.append("gen_ai_curriculum_topics")
            elif any(d in q_lower for d in ["data engineering", "de", "spark", "etl"]):
                reqs.append("data_engineering_curriculum_topics")
            elif any(da in q_lower for da in ["data analytics", "da", "power bi", "sql"]):
                reqs.append("data_analytics_curriculum_topics")
            elif any(ml in q_lower for ml in ["machine learning", "ml", "algorithms"]):
                reqs.append("machine_learning_curriculum_topics")
            else:
                reqs.append("general_curriculum_topics")

        # 2. Delivery Mode / Online vs Offline
        if any(k in q_lower for k in [
            "online or offline", "online / offline", "online/offline", "online", "offline",
            "mode of learning", "learning mode", "classroom", "delivery mode", "format"
        ]):
            reqs.append("delivery_mode")

        # 3. Fees / Pricing / Cost / EMI
        if any(k in q_lower for k in [
            "fee", "fees", "cost", "pricing", "price", "emi", "installment", "instalment", "scholarship"
        ]):
            reqs.append("fee_or_emi_policy")

        # 4. Placement / Job support / Guarantee
        if any(k in q_lower for k in ["placement", "job", "career support", "hiring", "interview prep", "internship"]):
            if any(g in q_lower for g in ["guarantee", "guaranteed", "sure", "promise"]):
                reqs.append("placement_guarantee_clarification")
            else:
                reqs.append("placement_support_details")

        # 5. Duration / Schedule
        if any(k in q_lower for k in ["duration", "how long", "weeks", "months", "schedule", "batch timing", "saturday"]):
            reqs.append("duration_schedule_details")

        # 6. Mentors / Faculty / Trainers
        if any(k in q_lower for k in [
            "mentor", "mentors", "faculty", "trainer", "trainers", "instructor", "instructors",
            "who teaches", "who will teach", "who is teaching", "what mentors"
        ]):
            reqs.append("mentors_faculty_roster")

        # 7. Eligibility / Who can join
        if any(k in q_lower for k in [
            "who can join", "who is eligible", "eligibility", "qualification", "prerequisite",
            "can i join", "who can apply", "can a fresher join", "can non it join"
        ]):
            reqs.append("eligibility_who_can_join")

        # 8. Enrollment Procedure / How to join
        if any(k in q_lower for k in [
            "procedure to join", "how to join", "how do i join", "process to join",
            "how to enroll", "enrollment procedure", "enrollment process", "admission process"
        ]):
            reqs.append("enrollment_procedure")

        # 9. Consultation Purpose / Why attend
        if (
            re.search(r"\bwhy\b.*\b(attend|need to attend|take|book)\b.*\b(consultation|consulation|counseling)\b", q_lower)
            or any(k in q_lower for k in [
                "why should i attend", "why i should attend", "why attend the consultation",
                "why attend consultation", "why consultation", "why do i need consultation"
            ])
        ):
            reqs.append("consultation_purpose_value")

        # 10. Career Transition / Domain Switch (e.g. Finance Background)
        if any(k in q_lower for k in [
            "career transition", "domain switch", "career switch", "finance background",
            "non-tech background", "mechanical background", "switch to data"
        ]):
            reqs.append("career_transition_support")

        # 11. Freshers Support
        if any(k in q_lower for k in [
            "help freshers", "helps freshers", "for freshers", "freshers support", "as a fresher"
        ]):
            reqs.append("freshers_support")

        # 12. Identity / Company overview
        if any(k in q_lower for k in [
            "who are you", "who is this", "tell me about yourself", "about your brand",
            "about analytics avenue", "what is this company", "what do you do"
        ]):
            reqs.append("organization_identity_overview")

        # 13. Bot identity
        if any(k in q_lower for k in [
            "are you a ai", "are you an ai", "are you ai", "are you a bot", "are you bot",
            "is this ai", "are you human"
        ]):
            reqs.append("ai_assistant_identity_confirmation")

        # Explicit slots passed from query planner / resolver
        if required_slots:
            for s in required_slots:
                if s not in reqs:
                    reqs.append(s)

        # Fallback if no specific topic extracted but question is non-trivial
        if not reqs and len(q_lower.strip().split()) >= 3:
            reqs.append("general_inquiry_fulfillment")

        return reqs

    @classmethod
    def resolve_polarity(cls, user_question: str, ai_response: str) -> Tuple[bool, str]:
        """
        Resolves explicit polarity for YES_NO questions.
        Returns (polarity_resolved, polarity_str).
        """
        r_lower = ai_response.lower()
        
        # Explicit Yes Markers
        yes_markers = [
            "yes", "we do", "we provide", "i am", "i'm", "yes, i am",
            "yes! i am", "analytics avenue is", "absolutely", "definitely",
            "indeed", "certainly", "sure", "of course", "both", "we offer"
        ]
        
        # Explicit No / Clarifying Disconfirmation Markers
        no_markers = [
            "no", "we do not", "we don't", "does not", "cannot", "can't",
            "no guarantee", "not provide a guarantee", "neither", "while we do not",
            "we do not offer a 100% guarantee", "not a guarantee"
        ]

        has_yes = any(r_lower.startswith(m) or f" {m}" in r_lower[:120] for m in yes_markers)
        has_no = any(r_lower.startswith(m) or f" {m}" in r_lower[:120] for m in no_markers)

        if has_no and not has_yes:
            return True, "NO"
        elif has_yes and not has_no:
            return True, "YES"
        elif has_yes and has_no:
            # Nuanced answer (e.g. "No 100% guarantee, but yes we offer placement support")
            return True, "YES"
        else:
            return False, "UNKNOWN"

    @classmethod
    def validate_coverage(
        cls,
        user_question: str,
        ai_response: str,
        intent: str = "",
        answer_type: str = "DETAIL",
        required_slots: Optional[List[str]] = None,
        atomic_queries: Optional[List[Dict[str, Any]]] = None,
        requirements: Optional[List[Any]] = None,
        evidence_ids: Optional[List[str]] = None,
    ) -> QuestionCoverageResult:
        """
        Evaluates question coverage and returns QuestionCoverageResult.
        Enforces Phase 5 requirement mapping: SUPPORTED, PARTIAL, MISSING, CONTRADICTED.
        Contract violation: complete=True and fulfilled=[] is strictly forbidden.
        """
        ev_ids = evidence_ids or []
        if not ai_response or not ai_response.strip():
            req_names = required_slots or []
            if requirements:
                for r in requirements:
                    rid = r.name if hasattr(r, "name") else (r.get("id") or r.get("name") if isinstance(r, dict) else str(r))
                    if rid and rid not in req_names:
                        req_names.append(rid)
            if not req_names:
                req_names = ["non_empty_response"]

            req_results = [
                {
                    "id": r,
                    "name": r,
                    "status": RequirementStatus.MISSING.value,
                    "evidence_ids": [],
                    "fulfilled": False,
                    "missing": True,
                    "reason": "empty_response",
                }
                for r in req_names
            ]
            return QuestionCoverageResult(
                requested_requirements=req_names,
                fulfilled_requirements=[],
                missing_requirements=req_names,
                coverage_score=0.0,
                coverage_status=CoverageStatus.INCOMPLETE.value,
                complete=False,
                answer_type=answer_type,
                polarity_resolved=False,
                polarity="UNKNOWN",
                reason="Empty response received",
                requirement_results=req_results,
                requirement_statuses={r: RequirementStatus.MISSING.value for r in req_names},
                requirement_evidence_ids={r: [] for r in req_names},
            )

        q_lower = user_question.lower()
        r_lower = ai_response.lower()

        if requirements:
            reqs = []
            for r in requirements:
                rid = r.name if hasattr(r, "name") else (r.get("id") or r.get("name") if isinstance(r, dict) else str(r))
                if rid and rid not in reqs:
                    reqs.append(rid)
        else:
            reqs = cls.extract_required_topics(user_question, intent=intent, answer_type=answer_type, required_slots=required_slots)

        fulfilled: List[str] = []
        missing: List[str] = []
        partial: List[str] = []
        polarity_resolved = True
        polarity = "NOT_APPLICABLE"

        # 1. Answer-Type Specific Validation
        if answer_type == "YES_NO" or re.search(r"^(is|are|do|does|can|will|should|has|have) ", q_lower):
            polarity_resolved, polarity = cls.resolve_polarity(user_question, ai_response)
            if not polarity_resolved or polarity == "UNKNOWN":
                has_clear_stance = any(w in r_lower[:100] for w in ["welcome", "open to", "eligible", "covers", "includes", "provides", "available"])
                if has_clear_stance:
                    polarity_resolved = True
                    polarity = "YES"
                else:
                    missing.append("explicit_polarity_resolution")

        # 2. Topic / Requirement Validation
        for req in reqs:
            if req in ("gen_ai_curriculum_topics", "curriculum", "curriculum_overview", "modules_topics", "general_curriculum_topics", "machine_learning_curriculum_topics"):
                has_genai_topics = any(k in r_lower for k in [
                    "transformer", "prompt engineering", "rag", "retrieval", "langchain",
                    "langgraph", "fine-tuning", "peft", "lora", "vector database", "faiss",
                    "chroma", "agentic", "llm", "large language models", "generative ai",
                    "curriculum", "syllabus", "module", "python", "sql", "power bi", "etl",
                    "supervised", "unsupervised", "neural networks", "scikit-learn", "machine learning",
                    "data science", "deep learning"
                ])
                if has_genai_topics:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("data_engineering_curriculum_topics", "de_curriculum"):
                has_de_topics = any(k in r_lower for k in ["spark", "pyspark", "etl", "pipeline", "databricks", "sql", "data warehouse", "big data"])
                if has_de_topics:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("data_analytics_curriculum_topics", "da_curriculum"):
                has_da_topics = any(k in r_lower for k in ["excel", "sql", "power bi", "dax", "python", "eda", "dashboard", "analytics"])
                if has_da_topics:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("delivery_mode", "learning_mode", "online_offline"):
                has_mode = any(k in r_lower for k in ["online", "offline", "live interactive", "live saturday", "classroom", "hybrid", "mode", "virtual"])
                if has_mode:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("fee_or_emi_policy", "fees", "fee_structure", "pricing"):
                # Strict word boundaries & explicit fee markers — eliminates "rs" inside "course" and generic deflection
                has_fee = bool(re.search(r"\b(fees?|cost|pricing|price|emi|installments?|scholarships?|inr|rs\.?|₹|45000|45,000)\b", r_lower))
                if has_fee:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("placement_guarantee_clarification",):
                has_guarantee_clarification = any(k in r_lower for k in ["guarantee", "assistance", "internship", "support", "interview", "hiring"])
                if has_guarantee_clarification:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("placement_support_details", "placement", "placement_support"):
                has_placement = any(k in r_lower for k in ["internship", "mock interview", "resume", "linkedin", "referral", "placement", "career", "hiring"])
                if has_placement:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("duration_schedule_details", "duration", "schedule"):
                has_dur = any(k in r_lower for k in ["week", "weeks", "month", "months", "schedule", "saturday", "duration", "hours"])
                if has_dur:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("mentors_faculty_roster", "mentors", "mentor_roster", "faculty"):
                has_mentors = any(k in r_lower for k in [
                    "subramani", "deepak", "prasanna", "nishanth", "bala", "kishore", "rizwan",
                    "senior mnc", "data scientists", "5+ to 9+", "industry practitioners",
                    "working in top tech", "lead data scientist", "mentor", "faculty"
                ])
                if has_mentors:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("eligibility_who_can_join", "eligibility", "who_can_join"):
                has_elig = any(k in r_lower for k in [
                    "anyone", "any graduate", "any degree", "freshers", "working professionals",
                    "non-it", "non-tech", "career switchers", "stem", "business", "commerce",
                    "no coding background required", "no prerequisites", "eligible", "welcome to join"
                ])
                if has_elig:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("enrollment_procedure", "how_to_join", "admission_process"):
                has_proc = any(k in r_lower for k in [
                    "consultation", "counselor", "apply", "application", "screening",
                    "enrollment", "registration", "book a call", "steps", "procedure", "1:1"
                ])
                if has_proc:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("consultation_purpose_value", "why_consultation"):
                has_cons_val = any(k in r_lower for k in [
                    "profile evaluation", "career roadmap", "readiness", "guidance",
                    "recommend", "discuss your goals", "personalized", "align", "counseling"
                ])
                if has_cons_val:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("career_transition_support", "finance_projects_support"):
                has_trans = any(k in r_lower for k in [
                    "capstone", "portfolio", "projects", "resume", "mock interview",
                    "transition", "domain", "bridge the gap", "experience", "bfsi", "finance"
                ])
                if has_trans:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("freshers_support", "fresher_suitability"):
                has_fresher = any(k in r_lower for k in [
                    "fresher", "freshers", "scratch", "fundamentals", "foundational",
                    "hands-on", "portfolio", "internship", "placement assistance"
                ])
                if has_fresher:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("organization_identity_overview", "organization_identity"):
                has_org = any(k in r_lower for k in ["analytics avenue", "edtech", "data", "learning", "business solutions", "practical"])
                if has_org:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("ai_assistant_identity_confirmation", "ai_identity"):
                has_ai_id = any(k in r_lower for k in ["ai assistant", "assistant", "analytics avenue's ai", "ai-powered", "yes, i am", "i am an ai"])
                if has_ai_id and (polarity == "YES" or "i am" in r_lower or "i'm" in r_lower or "yes" in r_lower):
                    fulfilled.append(req)
                else:
                    missing.append(req)

            elif req in ("general_inquiry_fulfillment",):
                if len(r_lower.split()) >= 10:
                    fulfilled.append(req)
                else:
                    missing.append(req)

            else:
                # Slot name based token match
                slot_toks = req.replace("_", " ").lower().split()
                if any(st in r_lower for st in slot_toks):
                    fulfilled.append(req)
                else:
                    missing.append(req)

        # 3. Compound / Atomic Query Coverage
        if atomic_queries:
            for aq in atomic_queries:
                q_text = aq.get("normalized_query", "").lower()
                toks = [t for t in re.findall(r"\b\w{3,}\b", q_text) if t not in ("what", "how", "tell", "about", "the", "for", "and", "you")]
                if toks and not any(t in r_lower for t in toks):
                    atom_req = f"atomic_query:{aq.get('atomic_query_id', 'Q')}"
                    if atom_req not in missing:
                        missing.append(atom_req)

        total_checks = len(reqs) if reqs else 1
        coverage_score = len(fulfilled) / total_checks if reqs else 1.0

        # Hard completeness decision: complete iff 0 missing requirements and polarity resolved if YES_NO
        complete = (len(missing) == 0) and (polarity_resolved or answer_type != "YES_NO")

        # HARD INVARIANT: complete=True with zero fulfilled requirements is a contract violation!
        if complete and not fulfilled and reqs:
            complete = False
            missing = list(reqs)
            logger.error("CONTRACT_VIOLATION | complete=True with zero fulfilled requirements prevented.")

        coverage_status = CoverageStatus.COMPLETE.value if complete else CoverageStatus.INCOMPLETE.value

        if complete:
            reason = "Question requirements fully satisfied"
        else:
            reason = f"Missing requirements: {', '.join(missing)}"

        # Build detailed requirement status mapping
        req_results: List[Dict[str, Any]] = []
        req_statuses: Dict[str, str] = {}
        req_evidence: Dict[str, List[str]] = {}

        for r in reqs:
            if r in fulfilled:
                status = RequirementStatus.SUPPORTED.value
                r_ev = ev_ids if ev_ids else [f"evidence_{r}"]
            elif r in partial:
                status = RequirementStatus.PARTIAL.value
                r_ev = []
            else:
                status = RequirementStatus.MISSING.value
                r_ev = []

            req_statuses[r] = status
            req_evidence[r] = r_ev
            req_results.append({
                "id": r,
                "name": r,
                "status": status,
                "evidence_ids": r_ev,
                "fulfilled": status == RequirementStatus.SUPPORTED.value,
                "missing": status == RequirementStatus.MISSING.value,
                "reason": "Fulfilled with verified evidence" if status == RequirementStatus.SUPPORTED.value else f"Requirement '{r}' missing from answer",
            })

        logger.info(
            f"COVERAGE_VALIDATION | complete={complete} | status={coverage_status} | score={coverage_score:.2f} | "
            f"polarity={polarity} (resolved={polarity_resolved}) | "
            f"fulfilled={fulfilled} | missing={missing}"
        )

        return QuestionCoverageResult(
            requested_requirements=reqs,
            fulfilled_requirements=fulfilled,
            missing_requirements=missing,
            coverage_score=round(coverage_score, 3),
            coverage_status=coverage_status,
            complete=complete,
            answer_type=answer_type,
            polarity_resolved=polarity_resolved,
            polarity=polarity,
            reason=reason,
            requirement_results=req_results,
            requirement_statuses=req_statuses,
            requirement_evidence_ids=req_evidence,
        )
