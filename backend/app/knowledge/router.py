"""
router.py — Intelligent Retrieval Router & Intent Precedence Engine

Determines collection routing, intent precedence, and intent match scoring.
Enforces strict intent precedence hierarchy:
  1. OOD / General Knowledge
  2. Technical Concepts (SQL, Python, Power BI, etc.)
  3. Course Catalog & Curriculum
  4. Project Lists & Capstones
  5. Enrollment & Fees
  6. Support (Location, Company, Consultation)
  7. General Conversational
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class RetrievalRouter:
    """
    Intelligent Retrieval Router with strict Intent Precedence.
    """

    def __init__(self) -> None:
        pass

    # Fine-grained intent path → collections mapping
    HIERARCHICAL_COLLECTION_MAP: Dict[str, List[str]] = {
        # ORGANIZATION & INSTITUTIONAL FAQS (Authoritative Golden Path)
        "ORGANIZATION.overview": ["organization", "faq"],
        "ORGANIZATION.business_model": ["organization", "faq"],
        "ORGANIZATION.differentiator": ["organization", "faq"],
        "ORGANIZATION.philosophy": ["organization", "faq"],

        # TECHNICAL
        "TECHNICAL.sql": ["organization", "faq"],
        "TECHNICAL.python": ["organization", "faq"],
        "TECHNICAL.power_bi": ["organization", "faq"],
        "TECHNICAL.statistics": ["organization", "faq"],
        "TECHNICAL.machine_learning": ["organization", "faq"],
        "TECHNICAL.generative_ai": ["organization", "faq"],
        "TECHNICAL.data_engineering": ["organization", "faq"],
        "TECHNICAL.ml_application": ["faq", "organization"],
        
        # EDUCATION / DOMAIN & BUSINESS APPLICATIONS
        "EDUCATION.data_analytics_application": ["faq", "organization"],
        "EDUCATION.business_intelligence": ["organization", "faq"],
        "EDUCATION.data_analytics": ["organization", "faq"],
        "EDUCATION.data_engineering": ["organization", "faq"],
        "EDUCATION.generative_ai": ["organization", "faq"],
        "EDUCATION.machine_learning": ["organization", "faq"],
        
        # COURSE
        "COURSE.catalog": ["organization", "faq"],
        "COURSE.comparison": ["organization", "faq"],
        "COURSE.skill_gap": ["organization", "faq"],
        "COURSE.curriculum": ["organization", "faq"],
        "COURSE.curriculum_phase1": ["organization", "faq"],
        "COURSE.curriculum_phase2": ["organization", "faq"],
        "COURSE.curriculum_phase3": ["organization", "faq"],
        "COURSE.curriculum_synthesis": ["organization", "faq"],
        "COURSE.duration": ["organization", "faq"],
        "COURSE.prerequisites": ["organization", "faq"],
        "COURSE.learning_path": ["organization", "faq"],
        "COURSE.mentors": ["organization", "faq"],
        "COURSE.value_proposition": ["organization", "faq"],
        "COURSE.pre_enrollment_doubt": ["organization", "faq"],
        "COURSE.mode": ["organization", "faq"],
        "COURSE.format": ["organization", "faq"],
        
        # CAREER
        "CAREER.course_recommendation": ["organization", "faq"],
        "CAREER.transition": ["faq", "organization"],
        "CAREER.salary": ["faq", "organization"],
        "CAREER.placement": ["faq", "organization"],
        "CAREER.industry": ["faq", "organization"],
        "CAREER.success_stories": ["faq", "organization"],
        
        # PROJECT
        "PROJECT.practical_examples": ["faq", "organization"],
        "PROJECT.industry_orientation": ["faq", "organization"],
        "PROJECT.list": ["organization", "faq"],
        "PROJECT.complexity": ["organization", "faq"],
        "PROJECT.portfolio": ["organization", "faq"],
        
        # ENROLLMENT
        "ENROLLMENT.fees": ["faq", "organization"],
        "ENROLLMENT.batch_timing": ["faq", "organization"],
        "ENROLLMENT.registration": ["faq", "organization"],
        "ENROLLMENT.eligibility": ["faq", "organization"],
        
        # SUPPORT
        "SUPPORT.consultation": ["faq", "organization"],
        "SUPPORT.contact": ["organization", "faq"],
        "SUPPORT.callback": ["faq", "organization"],
        "SUPPORT.greeting": ["faq"],
        "SUPPORT.acknowledgement": [],
        "SUPPORT.company": ["organization", "faq"],
        "SUPPORT.identity": ["organization"],
        "SUPPORT.location": ["organization"],
        
        # GENERAL / OOD - DO NOT SEARCH DOMAIN CHUNKS
        "GENERAL.out_of_domain": [],
        "GENERAL.conversational": ["faq", "organization"],
        "IDENTITY": ["organization"],
        "ABOUT_BOT": ["organization"],
        "FOLLOW_UP_REFERENCE": ["organization", "faq"],
    }

    @staticmethod
    def classify_intent(query: str, intent_path: str = "") -> Tuple[str, str]:
        """
        Classify the intent and confidence of the query with strict precedence.
        Returns (intent, confidence) where confidence is 'high', 'medium', or 'low'.
        """
        # Prefer hierarchical intent path if provided
        if intent_path:
            from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
            if intent_path in RetrievalRouter.HIERARCHICAL_COLLECTION_MAP:
                return intent_path, "high"

        query_clean = query.lower().strip()

        # ── Precedence 1: Out-of-Domain Detection ─────────────────────────────
        if any(k in query_clean for k in ["virat kohli", "cricket", "weather in", "recipe", "capital of", "president of", "actor", "movie"]):
            return "GENERAL.out_of_domain", "high"

        # ── Precedence 2: Technical Concept Queries ───────────────────────────
        if re.search(r"\b(sql|mysql|join[s]?|select|group by|window function[s]?)\b", query_clean) and \
           any(k in query_clean for k in ["concept", "what is", "explain", "how does", "queries", "basics"]):
            return "TECHNICAL.sql", "high"

        if re.search(r"\b(python|pandas|numpy|dataframe|matplotlib)\b", query_clean) and \
           any(k in query_clean for k in ["concept", "what is", "explain", "basics", "syntax"]):
            return "TECHNICAL.python", "high"

        if re.search(r"\b(power bi|powerbi|dax|power query|tableau)\b", query_clean) and \
           any(k in query_clean for k in ["concept", "what is", "explain", "basics", "dashboard"]):
            return "TECHNICAL.power_bi", "high"

        # ── Precedence 3: Project Queries ─────────────────────────────────────
        if re.search(r"\b(project[s]?|capstone[s]?|case stud(y|ies)|portfolio)\b", query_clean):
            return "PROJECT.list", "high"

        # ── Precedence 4: Course Catalog & Curriculum ─────────────────────────
        if re.search(r"\b(curriculum|syllabus|modules?|topics? covered)\b", query_clean):
            return "COURSE.curriculum", "high"

        if re.search(r"\b(what (are the )?(courses|programs)|list (of )?(courses|programs)|programs currently ongoing|which courses)\b", query_clean):
            return "COURSE.catalog", "high"

        # ── Precedence 5: Enrollment & Fees ───────────────────────────────────
        if re.search(r"\b(fee[s]?|cost[s]?|pric(e|ing)|tuition|pay|payment|emi|instalment|installment)\b", query_clean):
            return "ENROLLMENT.fees", "high"

        # ── Precedence 6: Support (Location, Company, Consultation) ───────────
        if re.search(r"\b(where|location|located|address|city|office|headquarters|branch)\b", query_clean) and \
           any(k in query_clean for k in ["you", "company", "office", "organization", "analytics avenue", "situated", "based"]):
            return "SUPPORT.location", "high"

        if re.search(r"\b(who|about|analytics.?avenue|organization|mission|identity)\b", query_clean) and \
           not any(k in query_clean for k in ["course", "program", "project", "fee", "sql", "python"]):
            return "SUPPORT.company", "high"

        if re.search(r"\b(timing|timings|schedule|batch timing|weekend|weekday|batch start|when does it start)\b", query_clean):
            return "ENROLLMENT.batch_timing", "high"

        if re.search(r"\b(book|consult|slot|schedule|register|enroll|reserve|discussion)\b", query_clean):
            return "SUPPORT.consultation", "high"

        if re.search(r"^(hi|hello|hey|greetings|good.?morning|good.?afternoon)\b", query_clean):
            return "SUPPORT.greeting", "high"

        return "GENERAL.conversational", "low"

    @staticmethod
    def route_collection(
        source: str,
        query: str = "",
        intent_path: str = "",
    ) -> List[str]:
        """
        Decides which collections to retrieve from using strict intent precedence.
        """
        if source in ("email_generation", "email"):
            return ["email", "faq", "organization"]
        elif source in ("whatsapp_greeting", "whatsapp"):
            return ["whatsapp", "faq", "organization"]

        if not query:
            return ["organization", "faq"]

        # Check OOD
        q_lower = query.lower()
        if any(k in q_lower for k in ["virat kohli", "cricket", "weather in", "recipe", "capital of"]):
            logger.info(f"COLLECTION_ROUTER | OOD query '{query[:40]}...' -> returning []")
            return []

        intent, confidence = RetrievalRouter.classify_intent(query, intent_path)
        if intent in RetrievalRouter.HIERARCHICAL_COLLECTION_MAP:
            return RetrievalRouter.HIERARCHICAL_COLLECTION_MAP[intent]

        return ["organization", "faq"]

    @staticmethod
    def get_intent_match_score(chunk_metadata: Dict[str, Any], intent: str) -> float:
        """
        Score how well chunk metadata aligns with classified intent (0.0–1.0).
        """
        collection = chunk_metadata.get("collection", "")
        content_type = str(chunk_metadata.get("content_type", "")).lower()
        topic = str(chunk_metadata.get("topic", "")).lower()
        program = str(chunk_metadata.get("program_slug", chunk_metadata.get("program", ""))).lower()
        intent_lower = intent.lower()

        # Technical queries: match content_type=technical or matching topic
        if intent_lower.startswith("technical") or "technical" in intent_lower:
            tech_key = intent_lower.split(".")[-1]
            if content_type == "technical" or tech_key in topic:
                return 1.0
            if "sql" in tech_key and "sql" in topic:
                return 1.0
            if "python" in tech_key and "python" in topic:
                return 1.0
            if "power_bi" in tech_key and ("power_bi" in topic or "powerbi" in topic):
                return 1.0
            if collection == "organization" and content_type == "company":
                return 0.05  # Company overview chunks must NEVER match technical queries

        # Project queries: match content_type=project
        if "project" in intent_lower:
            if content_type in ("project", "projects") or "project" in topic:
                return 1.0
            if collection == "organization" and content_type == "company":
                return 0.10

        # Course catalog / curriculum
        if "catalog" in intent_lower:
            if content_type in ("course_catalog", "curriculum", "program_overview"):
                return 1.0
            if content_type == "company":
                return 0.40

        if "curriculum" in intent_lower:
            if content_type in ("curriculum", "syllabus", "module"):
                return 1.0

        # Location queries: match location metadata in organization collection
        if "location" in intent_lower:
            if "location" in topic or "contact" in topic or "office" in topic:
                return 1.0
            if collection == "organization":
                return 0.80

        # Fees queries
        if "fee" in intent_lower:
            if content_type == "fees" or "fee" in topic or "emi" in topic:
                return 1.0

        # Company overview queries
        if "company" in intent_lower:
            if collection == "organization" and content_type in ("company", "overview"):
                return 1.0

        return 0.40


_router_instance: Optional[RetrievalRouter] = None


def get_retrieval_router() -> RetrievalRouter:
    global _router_instance
    if _router_instance is None:
        _router_instance = RetrievalRouter()
    return _router_instance
