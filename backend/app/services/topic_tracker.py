"""
topic_tracker.py — Conversation Topic Tracking

Maintains active topic across turns and expands short follow-up queries
(e.g. "What technologies?" → "What technologies in Generative AI Program?").
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Patterns that establish a new topic
_TOPIC_PATTERNS = [
    (r"\b(generative ai|gen\s*ai|llm|gpt|langchain|prompt engineering)\b", "Generative AI Program"),
    (r"\bdata engineer\w*\b", "Data Engineering Program"),
    (r"\bdata (analytics|analyst)\b", "Data Analytics Program"),
    (r"\b(machine learning|ai.?ml|artificial intelligence)\b", "AI/ML Program"),
    (r"\bpower ?bi\b", "Power BI Program"),
    (r"\bpython\b.*\b(course|program|training)\b", "Python for Data Science"),
    (r"\bsql\b.*\b(course|program|training)\b", "SQL for Analytics"),
    (r"\bplacement[s]?\b", "Placement Support"),
    (r"\bproject[s]?\b", "Course Projects"),
    (r"\bfee[s]?\b|\bcost\b|\bpricing\b", "Course Fees"),
]

# Short follow-up patterns that genuinely indicate an incomplete reference requiring previous topic context
_SHORT_FOLLOWUP_PATTERNS = [
    r"^(and\b|also\b|what about\b|how about\b|and what about\b|and how about\b)",
    r"^(tell me more about that\b|what about that\b|more on that\b|how does that work\b)",
]

_PRONOUN_PATTERNS = [
    (r"\bthis (course|program)\b", "topic"),
    (r"\bthat (course|program)\b", "topic"),
    (r"\bfor that\b", "for topic"),
    (r"\babout that\b", "about topic"),
    (r"\bon that\b", "on topic"),
    (r"\bwith that\b", "with topic"),
    (r"\bfor it\b", "for topic"),
    (r"\babout it\b", "about topic"),
    (r"\bin it\b", "in topic"),
    (r"\bof it\b", "of topic"),
    (r"\bit\b", "topic"),
    (r"\bthey\b", "topic"),
    (r"\bthem\b", "topic"),
]


def is_standalone_query(query: str) -> bool:
    """
    Determines if a query is a standalone question that requires no topic blending.
    Standalone queries have their own complete semantic context and should be
    retrieved purely on the current message without previous-topic contamination (H9).
    """
    if not query or not query.strip():
        return False
    q = query.strip().lower()

    # Check for elliptical / continuation starters that require previous turn context
    followup_starters = [
        "and ", "also ", "what about", "how about", "tell me more",
        "more about", "more on", "what of", "what else", "anything else",
        "then ", "so ", "okay and", "ok and"
    ]
    if any(q.startswith(s) for s in followup_starters):
        return False

    # Check for explicit course/domain entities
    domain_entities = [
        "data analytics", "data analyst", "data science", "generative ai", "gen ai",
        "data engineering", "data engineer", "machine learning", "business intelligence",
        "power bi", "python", "sql", "tableau", "analytics avenue", "chennai"
    ]
    has_domain_entity = any(entity in q for entity in domain_entities)

    # Check for pronoun/demonstrative references that point to an unstated antecedent
    has_pronoun_reference = bool(re.search(
        r"\b(this course|that course|this program|that program|about that|for that|with that|in it|for it|does it|is it|do it|teaches it|teach it|attend it|take it|learn it|help with|about it|of it)\b",
        q
    )) or (
        bool(re.search(r"\b(it|they|them|that|this)\b", q))
        and not has_domain_entity
    )
    if has_pronoun_reference:
        return False

    # Extreme fragments (1-2 words like "fees?", "duration?", "syllabus?", "placement?") are NOT standalone
    tokens = [t for t in re.findall(r"\w+", q) if len(t) > 0]
    if len(tokens) <= 2:
        return False

    # Explicit question structures or queries with sufficient tokens (>= 4 words)
    interrogatives = ["who", "what", "where", "when", "why", "how", "can", "could", "do", "does", "is", "are", "tell me", "explain"]
    has_question_starter = any(q.startswith(w) for w in interrogatives) or "?" in query

    if len(tokens) >= 4 or (has_question_starter and len(tokens) >= 3):
        return True

    return False


@dataclass
class TopicState:
    """Active conversation topic state with multi-entity tracking (Enhancement 2)."""
    active_topic: str = ""
    active_program: str = ""
    active_subject: str = ""
    active_topics: List[str] = field(default_factory=list)
    active_programs: List[str] = field(default_factory=list)
    topic_history: List[str] = field(default_factory=list)
    last_intent: str = ""
    awaiting_topic: str = ""


class ConversationTopicTracker:
    """
    Tracks conversation topics and expands short/contextual follow-up queries.
    State is persisted in lead.data["topic_tracker"].
    Supports multi-entity preservation for compound questions.
    """

    MAX_HISTORY = 5

    def __init__(self, lead_data: Optional[Dict[str, Any]] = None) -> None:
        self._state = self._load_state(lead_data or {})

    @staticmethod
    def _load_state(lead_data: Dict[str, Any]) -> TopicState:
        stored = lead_data.get("topic_tracker", {})
        active_top = stored.get("active_topic", "")
        active_prog = stored.get("active_program", "")
        active_tops = stored.get("active_topics", [active_top] if active_top else [])
        active_progs = stored.get("active_programs", [active_prog] if active_prog else [])
        return TopicState(
            active_topic=active_top,
            active_program=active_prog,
            active_subject=stored.get("active_subject", ""),
            active_topics=active_tops,
            active_programs=active_progs,
            topic_history=stored.get("topic_history", [])[-5:],
            last_intent=stored.get("last_intent", ""),
            awaiting_topic=stored.get("awaiting_topic", ""),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "active_topic": self._state.active_topic,
            "active_program": self._state.active_program,
            "active_subject": self._state.active_subject,
            "active_topics": self._state.active_topics,
            "active_programs": self._state.active_programs,
            "topic_history": self._state.topic_history[-self.MAX_HISTORY:],
            "last_intent": self._state.last_intent,
            "awaiting_topic": self._state.awaiting_topic,
        }

    @property
    def active_topic(self) -> str:
        return self._state.active_topic

    @property
    def active_program(self) -> str:
        return self._state.active_program

    @property
    def active_topics(self) -> List[str]:
        return self._state.active_topics

    @property
    def active_programs(self) -> List[str]:
        return self._state.active_programs

    def is_standalone(self, query: str) -> bool:
        """Expose standalone query check on the tracker."""
        return is_standalone_query(query)

    def update_topic(self, message: str, intent_path: str = "") -> str:
        """
        Detect and update active topic and program from message.
        Preserves multi-entity programs and topics for compound requests.
        Returns the primary detected/updated active topic.
        """
        msg_lower = message.lower()

        # Multi-Program tracking
        detected_programs = []
        if re.search(r"\bdata (analytics|analyst)\b", msg_lower):
            detected_programs.append("Data Analytics")
        if re.search(r"\b(generative ai|gen\s*ai|llm)\b", msg_lower):
            detected_programs.append("Generative AI")
        if re.search(r"\bdata engineer\w*\b", msg_lower):
            detected_programs.append("Data Engineering")
        if re.search(r"\b(machine learning|ai.?ml)\b", msg_lower):
            detected_programs.append("Machine Learning")
        if re.search(r"\b(business intelligence|bi|power\s*bi)\b", msg_lower):
            detected_programs.append("Business Intelligence")

        if detected_programs:
            self._state.active_programs = detected_programs
            self._state.active_program = detected_programs[0] if len(detected_programs) == 1 else " + ".join(detected_programs)

        # Subject tracking
        if re.search(r"\bsql\b", msg_lower):
            self._state.active_subject = "SQL"
        elif re.search(r"\bpython\b", msg_lower):
            self._state.active_subject = "Python"
        elif re.search(r"\bpower\s*bi\b", msg_lower):
            self._state.active_subject = "Power BI"

        detected_topics = []
        for pattern, topic in _TOPIC_PATTERNS:
            if re.search(pattern, msg_lower, re.IGNORECASE):
                if topic not in detected_topics:
                    detected_topics.append(topic)

        if detected_topics:
            self._state.active_topics = detected_topics
            primary_topic = detected_topics[0]
            self._set_topic(primary_topic)
            logger.info(f"TOPIC | updated active_topics={detected_topics} | primary={primary_topic!r}")
            return primary_topic

        # If standalone and no program/topic was mentioned, do NOT map generic intent to active topic
        if intent_path and not self.is_standalone(message):
            intent_topic_map = {
                "COURSE.skill_gap": "Course Skills & Learning Outcomes",
                "COURSE.curriculum": "Course Curriculum",
                "CAREER.transition": "Career Transition",
                "CAREER.salary": "Salary & Compensation",
                "CAREER.placement": "Placement Support",
                "PROJECT.list": "Course Projects",
                "ENROLLMENT.fees": "Course Fees",
            }
            mapped = intent_topic_map.get(intent_path)
            if mapped:
                self._state.active_topics = [mapped]
                self._set_topic(mapped)

        if intent_path:
            self._state.last_intent = intent_path

        return self._state.active_topic

    def _set_topic(self, topic: str) -> None:
        if topic != self._state.active_topic:
            if self._state.active_topic:
                self._state.topic_history.append(self._state.active_topic)
                self._state.topic_history = self._state.topic_history[-self.MAX_HISTORY:]
            self._state.active_topic = topic

    def expand_query(self, query: str) -> str:
        """
        Expand short follow-up queries using active topic context.
        Resolves pronouns and adds topic prefix for ambiguous short queries.
        Rewrites generic query detection so explicit domain terms are domain-specific.
        """
        if not query or not query.strip():
            return query

        query_clean = query.strip()
        query_lower = query_clean.lower()

        # Fix 7: If the query is a self-contained, standalone question, retrieve on current message only (H9)
        if self.is_standalone(query_clean):
            logger.info(f"TOPIC | expand_query | standalone_query | keeping original: {query_clean!r}")
            return query_clean
        
        # Check if query is a simple confirmation and we have an awaiting_topic
        confirmations = (
            "yes", "yep", "yeah", "okay", "ok", "sure", "fine", "cool", "awesome", "yup",
            "yew", "yea", "yesh", "yer", "yee", "yeh", "yaa", "yeaa", "yess", "yass"
        )
        if query_lower in confirmations and getattr(self._state, "awaiting_topic", ""):
            topic_queries = {
                "course_structure_duration": "tell me more about the course structure and duration",
                "projects": "tell me more about the course projects",
                "curriculum_module_by_module": "explain the curriculum module-by-module",
            }
            expanded = topic_queries.get(self._state.awaiting_topic, f"tell me more about {self._state.awaiting_topic}")
            logger.info(f"TOPIC | expand_query | confirmation mapping: original={query_clean!r} | expanded={expanded!r}")
            return expanded
        elif getattr(self._state, "awaiting_topic", ""):
            # User moved on to a new topic or asked a distinct question; clear stale awaiting_topic
            self._state.awaiting_topic = ""

        # Pronoun resolution (e.g. "fees for this course", "projects in that program", "EMI for that")
        target_entity = self._state.active_program or self._state.active_topic
        if target_entity:
            for pronoun_pat, rep_type in _PRONOUN_PATTERNS:
                if re.search(pronoun_pat, query_clean, re.IGNORECASE):
                    if rep_type == "for topic":
                        expanded = re.sub(pronoun_pat, f"for {target_entity}", query_clean, flags=re.IGNORECASE)
                    elif rep_type == "about topic":
                        expanded = re.sub(pronoun_pat, f"about {target_entity}", query_clean, flags=re.IGNORECASE)
                    elif rep_type == "on topic":
                        expanded = re.sub(pronoun_pat, f"on {target_entity}", query_clean, flags=re.IGNORECASE)
                    elif rep_type == "with topic":
                        expanded = re.sub(pronoun_pat, f"with {target_entity}", query_clean, flags=re.IGNORECASE)
                    elif rep_type == "in topic":
                        expanded = re.sub(pronoun_pat, f"in {target_entity}", query_clean, flags=re.IGNORECASE)
                    elif rep_type == "of topic":
                        expanded = re.sub(pronoun_pat, f"of {target_entity}", query_clean, flags=re.IGNORECASE)
                    else:
                        expanded = re.sub(pronoun_pat, target_entity, query_clean, flags=re.IGNORECASE)
                    logger.info(f"TOPIC | expand_query | pronoun expanded: original={query_clean!r} | expanded={expanded!r}")
                    return expanded

        # Elliptical aspect inquiry expansion (e.g. "What projects are included?", "What about the curriculum?")
        active_prog = self._state.active_program or (self._state.active_topic.replace(" Program", "") if "Program" in self._state.active_topic else "")
        if active_prog and not any(p.lower() in query_lower for p in ["data analytics", "generative ai", "data engineering", "machine learning", "power bi"]):
            aspect_terms = [
                "project", "projects", "curriculum", "syllabus", "duration", "mentor", "mentors",
                "mode", "learning mode", "format", "recording", "recordings", "emi", "fee", "fees",
                "cost", "discount", "scholarship", "placement", "placements", "eligibility", "timing", "timings", "schedule", "batch"
            ]
            fee_elliptical = any(k in query_lower for k in ["fee", "fees", "cost", "emi", "discount", "scholarship"]) and any(s in query_lower for s in ["what about", "how about", "and ", "what is", "how much", "any "])
            if any(k in query_lower for k in aspect_terms) or fee_elliptical:
                if len(query_clean.split()) <= 10:
                    expanded = f"{query_clean} in {active_prog}"
                    logger.info(f"TOPIC | expand_query | aspect expanded: original={query_clean!r} | expanded={expanded!r}")
                    return expanded

        words = query_clean.split()

        # Rule #6: Complete, self-contained questions must NEVER have active topic appended.
        has_followup_starter = any(
            re.search(pat, query_clean, re.IGNORECASE)
            for pat in _SHORT_FOLLOWUP_PATTERNS
        )

        # Domain terms that give the query its own explicit semantic focus
        domain_terms = [
            "placement", "preparation", "assistance", "opportunity", "opportunities", "job", "hiring", "salary",
            "fee", "fees", "cost", "pricing", "emi",
            "curriculum", "syllabus", "module", "phase", "learn", "teach", "topics",
            "project", "projects", "capstone", "portfolio",
            "mentor", "mentors", "faculty", "instructor", "trainer",
            "duration", "timing", "schedule", "batch", "offline", "online", "classroom",
            "admission", "enroll", "enrollment", "eligibility", "criteria",
            "sql", "python", "power bi", "powerbi", "machine learning", "gen ai", "genai",
            "generative ai", "data analytics", "data engineering", "company", "location", "address",
            "who", "what", "where", "why", "when", "how", "can", "could", "is", "are"
        ]
        has_explicit_domain = any(t in query_lower for t in domain_terms)

        # If the query has substantive length (>= 4 words) or explicit domain keywords and is not an explicit elliptical starter, it is self-contained
        if (len(words) >= 4 or has_explicit_domain) and not has_followup_starter:
            logger.debug(f"TOPIC | expand_query | self_contained_query | keeping original: {query_clean!r}")
            return query_clean

        if not self._state.active_topic:
            return query_clean

        if len(words) > 3 and not has_followup_starter:
            return query_clean

        topic = self._state.active_topic
        if not topic or not isinstance(topic, str) or not topic.strip():
            return query_clean

        # If topic keywords are already present in query, do not append
        topic_words = set(re.findall(r"\b\w{3,}\b", topic.lower()))
        query_words = set(re.findall(r"\b\w{3,}\b", query_lower))
        if topic_words and (topic_words & query_words):
            return query_clean

        # For very short unresolved follow-up fragments (<= 3 words, e.g. "And fees?", "What about that?"), provide context cleanly
        clean_topic_name = topic.replace(" Program", "").replace(" Support", "").replace(" Fees", "").replace(" Projects", "")
        expanded = f"{query_clean} for {clean_topic_name}"
        logger.info(
            f"TOPIC | expand_query | incomplete_followup_expanded | original={query_clean!r} | "
            f"expanded={expanded!r} | topic={topic!r}"
        )
        return expanded

    def get_topic_continuity_score(self, chunk_text: str) -> float:
        """
        Score how well a retrieved chunk aligns with active topic (0.0–1.0).
        Used in metadata scoring during retrieval.
        """
        if not self._state.active_topic:
            return 0.5

        topic_tokens = set(re.findall(r"\b\w{3,}\b", self._state.active_topic.lower()))
        chunk_tokens = set(re.findall(r"\b\w{3,}\b", chunk_text.lower()))

        if not topic_tokens:
            return 0.5

        overlap = len(topic_tokens & chunk_tokens) / len(topic_tokens)
        return min(1.0, 0.3 + overlap * 0.7)


def get_topic_tracker(lead: Any) -> ConversationTopicTracker:
    """Factory: create topic tracker from lead object."""
    lead_data = getattr(lead, "data", None) or {}
    return ConversationTopicTracker(lead_data)
