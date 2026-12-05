"""
semantic_query_understanding.py — Intent-aware query enhancement layer.

Preserves original query words and expands with pure semantic synonyms based on
classified intent (e.g. COURSE.skill_gap → additional skills, learning outcomes).

CRITICAL PRODUCTION GUARDRAIL:
MUST NOT inject unsupported factual entities (e.g. city names, company locations, fees)
into the user's search query, as doing so biases and pollutes retrieval embeddings.
"""

from __future__ import annotations

import logging
import re
from typing import Dict, List, Optional, Set

logger = logging.getLogger(__name__)

# Intent path → pure semantic expansion terms (appended, never replacing original words; NO factual entities injected)
_INTENT_EXPANSIONS: Dict[str, List[str]] = {
    "COURSE.skill_gap": [
        "additional skills", "learning outcomes", "upskilling",
    ],
    "COURSE.curriculum": [
        "syllabus", "modules", "topics covered", "course content",
    ],
    "COURSE.catalog": [
        "available programs", "course catalog", "programs offered",
    ],
    "COURSE.comparison": [
        "difference between programs", "which program suits", "compare courses",
    ],
    "COURSE.duration": [
        "program duration", "weekly workload", "batch schedule",
    ],
    "COURSE.prerequisites": [
        "background required", "prerequisites", "eligibility criteria", "who can join",
    ],
    "COURSE.learning_path": [
        "learning roadmap", "step by step", "beginner to advanced",
    ],
    "CAREER.transition": [
        "career transition roadmap", "career switch support",
    ],
    "CAREER.salary": [
        "compensation", "salary expectations", "career growth",
    ],
    "CAREER.placement": [
        "placement assistance", "career support",
    ],
    "CAREER.referral": [
        "referral program", "professional networking", "community referral",
    ],
    "CAREER.industry": [
        "industries served", "sector coverage", "domain applications",
    ],
    "CAREER.success_stories": [
        "alumni outcomes", "learner success", "graduate outcomes",
    ],
    "PROJECT.list": [
        "capstone projects", "case studies", "practical projects",
    ],
    "PROJECT.complexity": [
        "capstone scope", "project deliverables",
    ],
    "PROJECT.portfolio": [
        "portfolio deliverables", "capstone work",
    ],
    "ENROLLMENT.fees": [
        "program fee", "tuition cost", "EMI installment options",
    ],
    "ENROLLMENT.batch_timing": [
        "next batch start", "batch schedule", "class timing",
    ],
    "ENROLLMENT.registration": [
        "enrollment process", "how to register", "apply join",
    ],
    "ENROLLMENT.eligibility": [
        "eligibility criteria", "admission requirements", "who can join",
    ],
    "CAREER.course_recommendation": [
        "which course to choose", "suitable track", "program recommendation",
    ],
    "SUPPORT.company": [
        "organization overview", "about the company", "mission", "identity",
    ],
    "SUPPORT.location": [
        "office location", "office address", "headquarters",
    ],
    "COURSE.career_fit": [
        "career gap support", "career restart guidance",
    ],
    "COURSE.value_proposition": [
        "program value", "learning advantages", "key benefits",
    ],
    "COURSE.mode": [
        "recorded sessions", "live sessions", "access recordings",
    ],
    "TECHNICAL.ml_application": [
        "industrial machine learning", "practical applications",
    ],
    "COURSE.mentors": [
        "industry mentors", "expert faculty", "1:1 guidance",
    ],
    "COURSE.career_support": [
        "resume building", "LinkedIn profile guidance", "mock interviews", "career assistance",
    ],
}


# Intent path → Anchor regex patterns required to justify intent-specific expansion
_INTENT_ANCHORS: Dict[str, str] = {
    "CAREER.referral": r"\b(referral|refferal|referals?|refferals?|refer)\b",
    "CAREER.transition": r"\b(switch|transition|career change|move to|from .{2,20} to|career gap|restart)\b",
    "CAREER.salary": r"\b(salary|package|ctc|lpa|compensation|pay|earn|hike|income)\b",
    "CAREER.placement": r"\b(placement|job support|hiring|get a job|job guarantee|career support)\b",
    "COURSE.value_proposition": r"\b(why (join|choose)|benefit|different|unique|sets you apart|help me grow|grow in my career)\b",
    "COURSE.skill_gap": r"\b(additional|skills?|beyond|learn|already know|useful|worth|upskill|outcomes|benefit)\b",
    "COURSE.career_fit": r"\b(gap|restart|break|suitable|background|non.?it|switch|transition)\b",
    "COURSE.curriculum": r"\b(curriculum|syllabus|module|phase|learn|teach|topics|content)\b",
    "TECHNICAL.sql": r"\b(sql|query|database|join|table)\b",
    "TECHNICAL.python": r"\b(python|pandas|numpy|dataframe|script)\b",
    "TECHNICAL.power_bi": r"\b(power\s*bi|powerbi|dax|dashboard)\b",
    "TECHNICAL.machine_learning": r"\b(machine learning|ml|algorithm|supervised|unsupervised)\b",
    "SUPPORT.location": r"\b(where|location|address|office|branch|city|place|located|situated|chennai)\b",
    "ENROLLMENT.fees": r"\b(fee|fees|cost|pricing|price|emi|installment|scholarship|discount|payment)\b",
}


class SemanticQueryUnderstanding:
    """
    Enhances queries with intent-specific pure semantic terms while preserving
    all original query words and preventing factual entity hallucination.
    """

    @classmethod
    def enhance(
        cls,
        query: str,
        intent_path: str = "",
        active_topic: str = "",
    ) -> str:
        """
        Enhance query with semantic synonyms based on intent.
        Strictly preserves exact user intent and prevents injecting unrelated business terms.

        Args:
            query: Original or rewritten query (original words preserved).
            intent_path: Hierarchical intent path (e.g. "COURSE.skill_gap").
            active_topic: Active conversation topic for context injection.

        Returns:
            Enhanced query string with appended pure semantic terms.
        """
        if not query or not query.strip():
            return query

        q_lower = query.lower()

        # Controlled query expansion guardrails:
        # 1. If query is asking about Referral, do not expand with curriculum / modules / tools
        if "referral" in q_lower and intent_path.startswith("COURSE.curriculum"):
            return query

        # 2. If query is asking about Placement Guarantee, do not expand with generic interview prep / hiring partners
        if any(g in q_lower for g in ["guarantee", "guaranteed"]) and ("placement" in q_lower or "job" in q_lower):
            return query

        # 3. Intent anchor validation with normalized tokens
        from app.knowledge.resolved_query import WhatsAppNormalizer
        q_normalized = WhatsAppNormalizer.normalize(q_lower)
        anchor_pattern = _INTENT_ANCHORS.get(intent_path)
        if anchor_pattern and not re.search(anchor_pattern, q_normalized) and not re.search(anchor_pattern, q_lower):
            # Check if intent is high-confidence or explicit domain intent
            if intent_path in ("COURSE.curriculum", "COURSE.catalog", "SUPPORT.company") and len(q_normalized.split()) <= 6:
                expansions = _INTENT_EXPANSIONS.get(intent_path, [])
            else:
                logger.info(
                    f"EXPANSION_ANCHOR_SUPPRESSED | intent={intent_path} | reason=no_anchor_terms_in_query | "
                    f"query={query[:60]!r}"
                )
                expansions = []
        else:
            expansions = _INTENT_EXPANSIONS.get(intent_path, [])


        original_words = set(re.findall(r"\b\w+\b", q_lower))
        additions: List[str] = []

        # Intent-based expansion
        for term in expansions:
            term_words = term.lower().split()
            # Only add if term brings new semantic signal
            if not all(w in original_words for w in term_words if len(w) > 3):
                additions.append(term)

        # Fix #4b: Inject active_topic ONLY for very short contextual queries (< 4 words)
        # where the query has no standalone semantic content and the topic is a specific
        # non-generic conceptual term (not a catalog/course-list label that dilutes embeddings).
        # Never inject generic catalog labels like "programs offered" or "training programs"
        # onto conceptual or explanation queries — that harms embedding relevance.
        if active_topic and len(query.split()) < 4:
            topic_lower = active_topic.lower().strip()
            # Skip injection for generic catalog/listing labels and sensitive factual entities
            _GENERIC_CATALOG_LABELS = {
                "programs offered", "available courses", "training programs",
                "course catalog", "program list", "data analytics", "data engineering",
                "generative ai", "machine learning", "business intelligence",
            }
            topic_is_generic = (
                topic_lower in _GENERIC_CATALOG_LABELS
                or any(k in topic_lower for k in ["chennai", "bengaluru", "fee", "cost", "price"])
            )
            if not topic_is_generic and topic_lower not in query.lower():
                additions.insert(0, active_topic)

        if not additions:
            logger.debug(f"SEMANTIC_QU | no expansion | intent={intent_path}")
            return query

        # Preserve original query first, append capped expansions
        enhanced = query.strip()
        for addition in additions[:3]:  # Cap at 3 terms to avoid query bloat
            if addition.lower() not in enhanced.lower():
                enhanced = f"{enhanced} {addition}"

        logger.info(
            f"SEMANTIC_QU | intent={intent_path} | "
            f"original={query[:60]!r} | enhanced={enhanced[:80]!r}"
        )
        return enhanced.strip()

    @classmethod
    def get_expansion_terms(cls, intent_path: str) -> List[str]:
        """Return expansion terms for a given intent path."""
        return list(_INTENT_EXPANSIONS.get(intent_path, []))

    @classmethod
    def expand_synonyms(cls, query: str) -> str:
        """Expand general domain query terms with conservative synonyms."""
        if not query:
            return query
        q_lower = query.lower()
        expansions: List[str] = []
        if any(k in q_lower for k in ["salary", "hike", "compensation"]):
            if "ctc" not in q_lower:
                expansions.append("CTC")
            if "career" not in q_lower:
                expansions.append("career")
            if "growth" not in q_lower:
                expansions.append("growth")
        if any(k in q_lower for k in ["genai", "gen ai", "generative ai", "llm"]):
            if "rag" not in q_lower and "prompt" not in q_lower:
                expansions.append("LLM RAG Prompt Engineering Agentic AI")
        elif any(k in q_lower for k in ["machine learning", "ml course", "ml program"]):
            if "supervised" not in q_lower and "xgboost" not in q_lower:
                expansions.append("Supervised Unsupervised Machine Learning")
        elif any(k in q_lower for k in ["ai course", "ai program", "artificial intelligence", "ai training"]) or (re.search(r"\bai\b", q_lower) and "course" in q_lower):
            expansions.append("Machine Learning Generative AI")
        if any(k in q_lower for k in ["fee", "fees"]) and "cost" not in q_lower and "pricing" not in q_lower:
            expansions.append("cost pricing")
        if any(k in q_lower for k in ["placement", "job"]) and "career" not in q_lower:
            expansions.append("career support")
        if expansions:
            return f"{query} {' '.join(expansions)}".strip()
        return query
