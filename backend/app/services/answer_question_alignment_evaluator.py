"""
answer_question_alignment_evaluator.py — Question-Answer Alignment Evaluation Gate

Evaluates semantic and informational alignment between the user's question and the generated answer.
Enforces Phase 11 QA constraints:
Detects and rejects:
1. Grounded but wrong answer (e.g., answering with company overview to a mentor roster question)
2. Grounded but incomplete answer (e.g., answering "online or offline" question without learning format)
3. Correct source but wrong requested information
4. Generic answer or consultant deflection to a specific factual question (e.g., "A consultant will contact you" for "Who can join?")
"""

import re
import logging
from enum import Enum
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple

logger = logging.getLogger(__name__)


class AlignmentFailureType(str, Enum):
    NONE = "NONE"
    DEFLECTION_DETECTED = "DEFLECTION_DETECTED"
    WRONG_ENTITY_TOPIC = "WRONG_ENTITY_TOPIC"
    MISSING_CRITICAL_SLOT = "MISSING_CRITICAL_SLOT"
    EVASIVE_ANSWER = "EVASIVE_ANSWER"
    UNRESOLVED_POLARITY = "UNRESOLVED_POLARITY"


@dataclass
class AlignmentResult:
    """Authoritative result of question-answer alignment evaluation."""
    passed: bool
    alignment_score: float
    failure_type: str = AlignmentFailureType.NONE.value
    reason: str = "Response is properly aligned with user question"
    missing_elements: List[str] = field(default_factory=list)
    question_intent: str = ""
    detected_deflection: bool = False


class AnswerQuestionAlignmentEvaluator:
    """
    Question-Answer Alignment Evaluator.
    Prevents false QA passes where an answer is factually grounded in some retrieved document
    but completely fails to answer the user's specific question.
    """

    _GENERIC_DEFLECTION_PATTERNS = [
        r"\b(a senior consultant from analytics avenue will reach out to you directly shortly)\b",
        r"\b(our consultant will be happy to help you with this personally)\b",
        r"\b(please contact us to know more|reach out to our admissions team)\b",
    ]

    @classmethod
    def evaluate(
        cls,
        user_question: str,
        ai_response: str,
        intent_path: str = "",
        answer_type: str = "DETAIL",
    ) -> AlignmentResult:
        """
        Evaluates question-answer alignment.
        Returns AlignmentResult indicating pass/fail, alignment_score, and reason.
        """
        if not ai_response or not ai_response.strip():
            return AlignmentResult(
                passed=False,
                alignment_score=0.0,
                failure_type=AlignmentFailureType.EVASIVE_ANSWER.value,
                reason="Empty response cannot answer user question",
                missing_elements=["response_text"],
                question_intent=intent_path,
            )

        q_lower = user_question.lower().strip()
        r_lower = ai_response.lower().strip()

        # Check if response is purely a canned deflection
        is_pure_deflection = any(re.search(p, r_lower) for p in cls._GENERIC_DEFLECTION_PATTERNS)
        has_substantive_content = len(r_lower.split()) > 25

        # ── 1. ELIGIBILITY / WHO CAN JOIN ALIGNMENT ──────────────────────────
        # Question: "Who can join the program?"
        # Answer must specify eligibility (graduates, freshers, working professionals, non-tech, etc.)
        # Deflecting to "consultant will contact you" MUST fail!
        if (
            intent_path in ("ENROLLMENT.eligibility", "COURSE.prerequisites")
            or any(k in q_lower for k in ["who can join", "who is eligible", "eligibility criteria", "who is this course for", "can i join"])
        ):
            has_elig_facts = any(k in r_lower for k in [
                "anyone", "any graduate", "any degree", "freshers", "working professionals",
                "non-tech", "non-it", "stem", "arts", "commerce", "career switch", "transition",
                "no coding background", "no prerequisites", "eligible", "open to"
            ])
            if not has_elig_facts:
                reason = "Question asks 'Who can join?' but answer fails to state eligibility criteria or deflects to consultant."
                logger.warning(f"ALIGNMENT_FAILURE | intent={intent_path} | reason={reason}")
                return AlignmentResult(
                    passed=False,
                    alignment_score=0.15,
                    failure_type=AlignmentFailureType.DEFLECTION_DETECTED.value if is_pure_deflection else AlignmentFailureType.WRONG_ENTITY_TOPIC.value,
                    reason=reason,
                    missing_elements=["eligibility_criteria", "target_audience_definition"],
                    question_intent=intent_path,
                    detected_deflection=is_pure_deflection,
                )

        # ── 2. MENTORS / FACULTY ALIGNMENT ───────────────────────────────────
        # Question: "Who are the mentors?", "What mentors do you have?"
        # Answer must describe mentors (names, credentials, 5+ to 9+ years, senior MNC data scientists).
        # Answering with generic company overview ("Analytics Avenue is an EdTech company") MUST fail!
        if (
            intent_path == "COURSE.mentors"
            or any(k in q_lower for k in ["who are the mentors", "who are all the mentors", "what mentors do you have", "what mentors", "faculty details", "who teaches"])
        ):
            has_mentor_details = any(k in r_lower for k in [
                "subramani", "deepak", "prasanna", "nishanth", "bala", "kishore", "rizwan",
                "senior mnc", "data scientists", "5+ to 9+", "industry practitioners", "lead data scientist",
                "working in top tech", "experienced industry mentors", "faculty"
            ])
            # Check if answer is only about company overview
            is_only_company_overview = (
                any(k in r_lower for k in ["analytics avenue is an edtech", "analytics avenue is a premier", "we are an edtech"])
                and not has_mentor_details
            )
            if not has_mentor_details or is_only_company_overview:
                reason = "Question asks about mentors, but answer provides generic organization overview or deflects without mentor details."
                logger.warning(f"ALIGNMENT_FAILURE | intent={intent_path} | reason={reason}")
                return AlignmentResult(
                    passed=False,
                    alignment_score=0.20,
                    failure_type=AlignmentFailureType.WRONG_ENTITY_TOPIC.value,
                    reason=reason,
                    missing_elements=["mentor_profiles", "faculty_industry_experience"],
                    question_intent=intent_path,
                    detected_deflection=is_pure_deflection,
                )

        # ── 3. FEE / PRICING ALIGNMENT ───────────────────────────────────────
        # Question: "What is the fee?"
        # Answer must state fee policy (₹45,000, EMI options, scholarships).
        # Merely stating "a consultant will discuss fee" without baseline numbers MUST fail!
        if (
            intent_path in ("ENROLLMENT.fees", "COURSE.fees")
            or (any(k in q_lower for k in ["what is the fee", "how much is the fee", "course fee", "cost of the course", "tuition fee"]) and not any(k in q_lower for k in ["syllabus", "curriculum"]))
        ):
            has_fee_data = bool(re.search(r"\b(45000|45,000|fees?|pricing|inr|rs\.?|₹|emi|scholarships?)\b", r_lower))
            if not has_fee_data:
                reason = "Question asks about fees, but answer does not provide authoritative fee structure or EMI details."
                logger.warning(f"ALIGNMENT_FAILURE | intent={intent_path} | reason={reason}")
                return AlignmentResult(
                    passed=False,
                    alignment_score=0.20,
                    failure_type=AlignmentFailureType.DEFLECTION_DETECTED.value if is_pure_deflection else AlignmentFailureType.MISSING_CRITICAL_SLOT.value,
                    reason=reason,
                    missing_elements=["fee_structure", "emi_options"],
                    question_intent=intent_path,
                    detected_deflection=is_pure_deflection,
                )

        # ── 4. ONLINE OR OFFLINE / DELIVERY MODE ALIGNMENT ───────────────────
        # Question includes "is this program online or offline"
        # Answer must state learning delivery format!
        if any(k in q_lower for k in ["online or offline", "online / offline", "online/offline", "mode of classes", "learning mode"]):
            has_mode_answer = any(k in r_lower for k in [
                "online", "offline", "live interactive", "live saturday", "weekend", "classroom", "virtual"
            ])
            if not has_mode_answer:
                reason = "Question explicitly asks whether program is online or offline, but answer does not specify the delivery format."
                logger.warning(f"ALIGNMENT_FAILURE | intent={intent_path} | reason={reason}")
                return AlignmentResult(
                    passed=False,
                    alignment_score=0.40,
                    failure_type=AlignmentFailureType.MISSING_CRITICAL_SLOT.value,
                    reason=reason,
                    missing_elements=["delivery_mode_clarification"],
                    question_intent=intent_path,
                )

        # ── 5. CURRICULUM TOPICS ALIGNMENT ───────────────────────────────────
        # Question: "What all will you teach?", "What is the curriculum covered in Gen AI?"
        if any(k in q_lower for k in ["what all will you teach", "curriculum covered in gen ai", "what is covered in gen ai", "gen ai curriculum"]):
            if "gen ai" in q_lower:
                has_genai_topics = any(k in r_lower for k in [
                    "transformer", "prompt engineering", "rag", "langchain", "langgraph",
                    "fine-tuning", "peft", "lora", "vector database", "agentic", "llm", "large language model"
                ])
                if not has_genai_topics:
                    reason = "Question asks for Gen AI curriculum topics, but answer lacks Gen AI technical components."
                    logger.warning(f"ALIGNMENT_FAILURE | intent={intent_path} | reason={reason}")
                    return AlignmentResult(
                        passed=False,
                        alignment_score=0.35,
                        failure_type=AlignmentFailureType.MISSING_CRITICAL_SLOT.value,
                        reason=reason,
                        missing_elements=["gen_ai_curriculum_topics"],
                        question_intent=intent_path,
                    )

        # ── 6. PROCEDURE TO JOIN ALIGNMENT ───────────────────────────────────
        # Question: "What is the procedure to join the program?"
        if any(k in q_lower for k in ["procedure to join", "process to join", "steps to join", "how to join the program"]):
            has_join_steps = any(k in r_lower for k in [
                "consultation", "counselor", "apply", "application", "screening",
                "enrollment", "registration", "book a call", "steps", "procedure"
            ])
            if not has_join_steps:
                reason = "Question asks for enrollment procedure, but answer lacks procedural joining steps."
                logger.warning(f"ALIGNMENT_FAILURE | intent={intent_path} | reason={reason}")
                return AlignmentResult(
                    passed=False,
                    alignment_score=0.35,
                    failure_type=AlignmentFailureType.MISSING_CRITICAL_SLOT.value,
                    reason=reason,
                    missing_elements=["enrollment_steps"],
                    question_intent=intent_path,
                )

        # ── 7. WHY ATTEND CONSULTATION ALIGNMENT ─────────────────────────────
        # Question: "May I know why I should attend the consultation?"
        if any(k in q_lower for k in ["why i should attend the consultation", "why attend the consultation", "why should i attend consultation", "why do i need to attend the consultation"]):
            has_consultation_reason = any(k in r_lower for k in [
                "profile evaluation", "career roadmap", "readiness", "guidance",
                "recommend", "discuss your goals", "personalized", "align", "counseling"
            ])
            if not has_consultation_reason:
                reason = "Question asks why the user should attend the consultation, but answer does not explain consultation benefits."
                logger.warning(f"ALIGNMENT_FAILURE | intent={intent_path} | reason={reason}")
                return AlignmentResult(
                    passed=False,
                    alignment_score=0.35,
                    failure_type=AlignmentFailureType.MISSING_CRITICAL_SLOT.value,
                    reason=reason,
                    missing_elements=["consultation_benefits"],
                    question_intent=intent_path,
                )

        # ── 8. AI ASSISTANT IDENTITY ALIGNMENT ───────────────────────────────
        # Question: "Are you an AI assistant?"
        if any(k in q_lower for k in ["are you an ai assistant", "are you an ai", "are you ai", "are you a bot", "is this an ai"]):
            has_identity_confirmation = any(k in r_lower for k in [
                "yes, i am", "i am an ai", "i am avy", "ai assistant", "ai-powered assistant", "analytics avenue's ai"
            ])
            if not has_identity_confirmation:
                reason = "Question asks if the assistant is an AI, but answer fails to confirm AI identity."
                logger.warning(f"ALIGNMENT_FAILURE | intent={intent_path} | reason={reason}")
                return AlignmentResult(
                    passed=False,
                    alignment_score=0.30,
                    failure_type=AlignmentFailureType.EVASIVE_ANSWER.value,
                    reason=reason,
                    missing_elements=["ai_identity_confirmation"],
                    question_intent=intent_path,
                )

        # ── 9. DOMAIN BACKGROUND + PROJECTS + PLACEMENT COMPOUND ALIGNMENT ────
        # Phase 8/13 production correctness fix.
        # Query: "I am from finance background what kind of projects and placement will you give?"
        # The answer MUST contain BOTH:
        #   (a) project-related content (capstone, domain projects, finance projects, etc.)
        #   (b) placement-related content (placement support, resume, interview, referral, etc.)
        # An answer containing ONLY career-transition generic content MUST FAIL.
        _q_has_domain_bg = any(k in q_lower for k in [
            "finance background", "banking background", "mechanical background", "civil background",
            "from finance", "from banking", "from mechanical", "from civil", "from non-it",
            "finance professional", "finance student",
        ])
        _q_asks_projects = any(k in q_lower for k in ["project", "projects", "capstone", "portfolio"])
        _q_asks_placement = any(k in q_lower for k in ["placement", "placements", "job", "hiring"])

        if _q_has_domain_bg and _q_asks_projects and _q_asks_placement:
            _r_has_projects = any(k in r_lower for k in [
                "project", "projects", "capstone", "portfolio", "case study", "real-world project",
                "industry project", "bfsi", "finance project", "credit risk", "fraud detection",
                "revenue analysis", "market analysis",
            ])
            _r_has_placement = any(k in r_lower for k in [
                "placement", "resume", "linkedin", "mock interview", "referral", "hiring",
                "job readiness", "career support", "interview", "job call", "placement channel",
            ])
            missing_reqs = []
            if not _r_has_projects:
                missing_reqs.append("finance_domain_projects")
            if not _r_has_placement:
                missing_reqs.append("placement_support_details")
            if missing_reqs:
                reason = (
                    f"Question asks about BOTH projects (finance background) AND placement support, "
                    f"but answer is missing: {', '.join(missing_reqs)}. "
                    f"An answer covering only career-transition framework without addressing both "
                    f"explicit requirements fails question-answer alignment."
                )
                logger.warning(
                    f"ALIGNMENT_FAILURE | COMPOUND_REQUIREMENT_MISSING | "
                    f"intent={intent_path} | missing={missing_reqs} | reason={reason}"
                )
                return AlignmentResult(
                    passed=False,
                    alignment_score=0.35,
                    failure_type=AlignmentFailureType.MISSING_CRITICAL_SLOT.value,
                    reason=reason,
                    missing_elements=missing_reqs,
                    question_intent=intent_path,
                    detected_deflection=False,
                )

        # ── 10. GENERAL COMPOUND REQUIREMENT COVERAGE ─────────────────────────
        # If the question asks about BOTH projects AND placement (without domain bg),
        # both must appear in the answer.
        elif _q_asks_projects and _q_asks_placement:
            _r_has_projects = any(k in r_lower for k in [
                "project", "projects", "capstone", "portfolio", "case study",
            ])
            _r_has_placement = any(k in r_lower for k in [
                "placement", "resume", "mock interview", "referral", "hiring",
                "job readiness", "career support", "interview",
            ])
            missing_reqs = []
            if not _r_has_projects:
                missing_reqs.append("projects")
            if not _r_has_placement:
                missing_reqs.append("placement_support")
            if missing_reqs:
                reason = (
                    f"Compound question requests both projects and placement support, "
                    f"but answer is missing: {', '.join(missing_reqs)}."
                )
                logger.warning(
                    f"ALIGNMENT_FAILURE | COMPOUND_COVERAGE_INCOMPLETE | "
                    f"missing={missing_reqs} | intent={intent_path}"
                )
                return AlignmentResult(
                    passed=False,
                    alignment_score=0.45,
                    failure_type=AlignmentFailureType.MISSING_CRITICAL_SLOT.value,
                    reason=reason,
                    missing_elements=missing_reqs,
                    question_intent=intent_path,
                    detected_deflection=False,
                )

        # Default: question-answer alignment passed
        return AlignmentResult(
            passed=True,
            alignment_score=1.0,
            failure_type=AlignmentFailureType.NONE.value,
            reason="Response directly and accurately answers the requested topic.",
            missing_elements=[],
            question_intent=intent_path,
            detected_deflection=False,
        )

