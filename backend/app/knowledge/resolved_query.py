"""
resolved_query.py — Authoritative Query Contract, Normalization & Context Resolution Layer

Defines the single source of truth contract passed across all LangGraph nodes:
- AnswerType classification (YES_NO, COUNT, LIST, SUMMARY, etc.)
- WhatsApp spelling & typo normalization (carrer -> career, etc.)
- Conversational follow-up resolution (anaphora & elliptical references)
- Immutable collection routing and required/forbidden fact constraints
"""

import re
import logging
from enum import Enum
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple

logger = logging.getLogger(__name__)


class AnswerType(str, Enum):
    YES_NO = "YES_NO"
    COUNT = "COUNT"
    LIST = "LIST"
    DETAIL = "DETAIL"
    COMPARISON = "COMPARISON"
    SUMMARY = "SUMMARY"
    EXPLANATION = "EXPLANATION"
    DEFINITION = "DEFINITION"
    PROCEDURE = "PROCEDURE"
    ELIGIBILITY = "ELIGIBILITY"
    PRICE_FEE = "PRICE_FEE"
    PLACEMENT = "PLACEMENT"
    DURATION = "DURATION"
    CURRICULUM = "CURRICULUM"
    MENTOR = "MENTOR"
    CERTIFICATION = "CERTIFICATION"
    REFERRAL = "REFERRAL"
    PROJECTS = "PROJECTS"
    CAREER_SUPPORT = "CAREER_SUPPORT"
    MULTI_PART = "MULTI_PART"
    CLARIFICATION = "CLARIFICATION"
    UNKNOWN = "UNKNOWN"


class WhatsAppNormalizer:
    """Safely normalizes WhatsApp typos and abbreviations without mutating semantic intent."""

    TYPO_MAP = {
        r"\brefferal\b": "referral",
        r"\brefferals\b": "referrals",
        r"\breferal\b": "referral",
        r"\breferals\b": "referrals",
        r"\bcarrer\b": "career",
        r"\bcarrers\b": "careers",
        r"\bcarear\b": "career",
        r"\bcirriculum\b": "curriculum",
        r"\bcuriculum\b": "curriculum",
        r"\bcurriclm\b": "curriculum",
        r"\bcurriculam\b": "curriculum",
        r"\bcurricullum\b": "curriculum",
        r"\bsyabllus\b": "syllabus",
        r"\bsyllubus\b": "syllabus",
        r"\bsylabus\b": "syllabus",
        r"\bsyllabs\b": "syllabus",
        r"\bsyllubas\b": "syllabus",
        r"\bsyllubous\b": "syllabus",
        r"\bcertifcate\b": "certificate",
        r"\bcertificate\b": "certificate",
        r"\bcertificates\b": "certificates",
        r"\bcertif\b": "certificate",
        r"\bprogrm\b": "program",
        r"\bprogrms\b": "programs",
        r"\bprgrm\b": "program",
        r"\bcors\b": "course",
        r"\bcorse\b": "course",
        r"\bprojcts\b": "projects",
        r"\bprojct\b": "project",
        r"\bplcmnt\b": "placement",
        r"\bplacemnt\b": "placement",
        r"\bguarenteed\b": "guaranteed",
        r"\bguarentee\b": "guarantee",
        r"\bgarantee\b": "guarantee",
        r"\bgaranteed\b": "guaranteed",
        r"\bduraton\b": "duration",
        r"\bfeee?\b": "fees",
        r"\bfess\b": "fees",
        r"\binsterested\b": "interested",
        r"\bintrested\b": "interested",
        r"\btransistion\b": "transition",
        r"\btransision\b": "transition",
        r"\binstitue\b": "institute",
        r"\binstitue's\b": "institute's",
        r"\bedtechs\b": "edtech",
        r"\bda\b": "data analytics",
        r"\bde\b": "data engineering",
        r"\bgenai\b": "generative ai",
        r"\bgen ai\b": "generative ai",
        r"\bgen_ai\b": "generative ai",
        r"\bgenerativeai\b": "generative ai",
        r"\bpbi\b": "power bi",
        r"\bpowerbi\b": "power bi",
        r"\baa\b": "Analytics Avenue",
        r"\banalyticsavenue\b": "Analytics Avenue",
        r"\banalytic avenue\b": "Analytics Avenue",
        r"\bid\s+i\s+miss\b": "if i miss",
        r"\bid\s+i\s+cannot\b": "if i cannot",
        r"\bd\b": "the",
        r"\bgnai\b": "generative ai",
        r"\bgrntee\b": "guarantee",
        r"\bconsulation\b": "consultation",
        r"\bconsualtion\b": "consultation",
        r"\bconsultion\b": "consultation",
    }

    DOMAIN_LEXICON = {
        "consultation", "consultant", "referral", "referrals", "career", "careers",
        "curriculum", "syllabus", "certificate", "certificates", "certification",
        "program", "programs", "course", "courses", "projects", "project",
        "placement", "placements", "guaranteed", "guarantee", "duration",
        "fees", "fee", "institute", "edtech", "analytics", "engineering",
        "machine", "learning", "generative", "intelligence", "python", "sql",
        "mentor", "mentors", "internship", "admission", "enrollment", "eligible",
        "eligibility", "scholarship", "installment", "schedule", "workload",
        "recording", "recordings", "sessions", "session"
    }

    @staticmethod
    def _levenshtein(s1: str, s2: str) -> int:
        if len(s1) < len(s2):
            return WhatsAppNormalizer._levenshtein(s2, s1)
        if len(s2) == 0:
            return len(s1)
        previous_row = range(len(s2) + 1)
        for i, c1 in enumerate(s1):
            current_row = [i + 1]
            for j, c2 in enumerate(s2):
                insertions = previous_row[j + 1] + 1
                deletions = current_row[j] + 1
                substitutions = previous_row[j] + (c1 != c2)
                current_row.append(min(insertions, deletions, substitutions))
            previous_row = current_row
        return previous_row[-1]

    @classmethod
    def normalize(cls, text: str) -> str:
        if not text:
            return ""
        cleaned = text.strip()
        # Remove repeated punctuation
        cleaned = re.sub(r"[?!]{2,}", "?", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned)

        # Apply word-boundary typo replacements
        for pattern, replacement in cls.TYPO_MAP.items():
            cleaned = re.sub(pattern, replacement, cleaned, flags=re.IGNORECASE)

        # Generic safe typo normalization: check for distance match in domain lexicon
        tokens = cleaned.split()
        normalized_tokens = []
        for token in tokens:
            t_clean = re.sub(r"[^\w]", "", token.lower())
            if len(t_clean) >= 6 and t_clean not in cls.DOMAIN_LEXICON:
                max_dist = 2 if len(t_clean) >= 7 else 1
                matches = [dw for dw in cls.DOMAIN_LEXICON if abs(len(dw) - len(t_clean)) <= max_dist and cls._levenshtein(t_clean, dw) <= max_dist]
                if len(matches) == 1:
                    trailing = token[len(t_clean):] if token.lower().startswith(t_clean) else ""
                    normalized_tokens.append(matches[0] + trailing)
                    continue
            normalized_tokens.append(token)

        return " ".join(normalized_tokens).strip()



class ConversationResolver:
    """Resolves elliptical follow-up references using previous conversation state."""

    ELLIPTICAL_PATTERNS: List[Tuple[str, str, AnswerType]] = [
        (r"^(is\s+it\s+both|are\s+you\s+both)\??$", "ORGANIZATION.business_model", AnswerType.YES_NO),
        (r"^(what\s+makes\s+it\s+different|how\s+is\s+it\s+different|what\s+makes\s+you\s+different)\??$", "ORGANIZATION.differentiator", AnswerType.EXPLANATION),
        (r"^(how\s+is\s+that\s+applied|how\s+is\s+that\s+used|how\s+is\s+it\s+used\s+in\s+companies)\??$", "EDUCATION.data_analytics_application", AnswerType.EXPLANATION),
        (r"^(can\s+you\s+give\s+an\s+example|give\s+me\s+an\s+example|what\s+projects|what\s+kind\s+of\s+projects)\??$", "PROJECT.practical_examples", AnswerType.SUMMARY),
        (r"^(how\s+many|how\s+many\s+projects|how\s+many\s+total)\??$", "PROJECT.list", AnswerType.COUNT),
        (r"^(are\s+they\s+real(-|\s*)world|are\s+the\s+projects\s+real(-|\s*)world|is\s+it\s+real\s+industry)\??$", "PROJECT.industry_orientation", AnswerType.YES_NO),
        (r"^(where\s+are\s+you|where\s+is\s+the\s+office|what\s+location)\??$", "SUPPORT.location", AnswerType.DETAIL),
    ]

    @classmethod
    def resolve_followup(
        cls,
        normalized_query: str,
        history: Optional[List[Dict[str, Any]]] = None,
        last_topic: str = "",
        last_intent: str = ""
    ) -> Tuple[str, Optional[str], Optional[AnswerType]]:
        """Returns (standalone_query, resolved_intent, resolved_answer_type)."""
        q_lower = normalized_query.lower().strip()

        for pat, intent, ans_type in cls.ELLIPTICAL_PATTERNS:
            if re.search(pat, q_lower):
                if intent == "ORGANIZATION.business_model":
                    return "Is Analytics Avenue a training institute or an IT company?", intent, ans_type
                elif intent == "ORGANIZATION.differentiator":
                    return "What makes Analytics Avenue different from a regular EdTech company?", intent, ans_type
                elif intent == "EDUCATION.data_analytics_application":
                    return "How is Data Analytics actually used inside a company?", intent, ans_type
                elif intent == "PROJECT.practical_examples":
                    return "Can you give me an example of a practical problem I could actually work on?", intent, ans_type
                elif intent == "PROJECT.list" and ans_type == AnswerType.COUNT:
                    return "How many projects will I complete during the program?", intent, ans_type
                elif intent == "PROJECT.industry_orientation":
                    return "Are the projects based on real-world industry use cases?", intent, ans_type
                elif intent == "SUPPORT.location":
                    return "Where is Analytics Avenue located?", intent, ans_type

        # Check bare pronoun references for short, incomplete follow-ups only
        # Rule: Complete, self-contained questions must NEVER have an unrelated active topic appended
        has_substantive_noun = any(k in q_lower for k in [
            "salary", "placement", "fee", "fees", "cost", "price", "emi", "duration", "weeks", "months",
            "mentor", "mentors", "faculty", "trainer", "project", "projects", "capstone",
            "curriculum", "syllabus", "module", "topics", "certificate", "certification",
            "eligible", "eligibility", "location", "address", "office", "referral", "internship",
            "institute", "company", "organization", "training"
        ])
        words = q_lower.split()
        if not has_substantive_noun and len(words) <= 6 and last_topic:
            if re.search(r"\b(it|this|that|they|these)\b", q_lower):
                clean_top = last_topic.replace("_", " ")
                standalone = f"{normalized_query} regarding {clean_top}"
                return standalone, None, None

        return normalized_query, None, None


@dataclass
class ResolvedQuery:
    """
    Authoritative Request Semantic Contract Object.

    Once created by the semantic resolver, NO downstream node may silently
    reinterpret or overwrite semantic_intent.
    """
    raw_query: str = ""
    original_query: str = ""
    normalized_query: str = ""
    semantic_query: str = ""
    requirements: List[Dict[str, Any]] = field(default_factory=list)
    knowledge_query: bool = True
    semantic_intent: str = "COURSE.general_inquiry"
    intent_confidence: float = 0.95
    answer_type: AnswerType = AnswerType.DETAIL
    entities: List[str] = field(default_factory=list)
    attributes: List[str] = field(default_factory=list)
    required_slots: List[str] = field(default_factory=list)
    constraints: List[str] = field(default_factory=list)
    temporal_constraints: Dict[str, Any] = field(default_factory=lambda: {"is_current": True, "effective_year": "2026"})
    retrieval_query: str = ""
    retrieval_collections: List[str] = field(default_factory=lambda: ["organization", "faq"])
    canonical_source_id: Optional[str] = None
    source_authority_requirement: int = 50

    # Secondary metadata & convenience aliases
    topic: str = "general"
    entity: str = "Analytics Avenue"
    standalone_query: str = ""
    search_query: str = ""
    expanded_query: str = ""
    required_facts: List[str] = field(default_factory=list)
    forbidden_topics: List[str] = field(default_factory=list)
    canonical_faq_id: Optional[str] = None
    is_canonical_hit: bool = False
    canonical_answer: Optional[str] = None
    intent_domain: str = "COURSE"

    def __post_init__(self):
        if not self.raw_query:
            self.raw_query = self.original_query
        if not self.original_query:
            self.original_query = self.raw_query
        if not self.standalone_query:
            self.standalone_query = self.normalized_query
        if not self.semantic_query:
            self.semantic_query = self.standalone_query
        if not self.retrieval_query:
            self.retrieval_query = self.semantic_query or self.standalone_query
        if not self.search_query:
            self.search_query = self.retrieval_query
        if not self.expanded_query:
            self.expanded_query = f"{self.retrieval_query} Analytics Avenue"
        if not self.canonical_faq_id and self.canonical_source_id:
            self.canonical_faq_id = self.canonical_source_id
        elif not self.canonical_source_id and self.canonical_faq_id:
            self.canonical_source_id = self.canonical_faq_id

    # Backward compatibility properties
    @property
    def query(self) -> str:
        return self.original_query

    @property
    def intent(self) -> str:
        return self.semantic_intent

    @property
    def confidence(self) -> float:
        return self.intent_confidence

    @property
    def is_knowledge_query(self) -> bool:
        return self.knowledge_query

    @property
    def allowed_collections(self) -> List[str]:
        return self.retrieval_collections

    @property
    def extracted_entities(self) -> List[str]:
        return self.entities

    @property
    def requested_attributes(self) -> List[str]:
        return self.attributes

    @property
    def source_authority(self) -> int:
        return self.source_authority_requirement

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ResolvedQuery":
        """Deserializes a state dictionary into a strongly-typed ResolvedQuery instance."""
        if not data or not isinstance(data, dict):
            return cls()

        raw_ans = data.get("answer_type", AnswerType.DETAIL)
        if isinstance(raw_ans, AnswerType):
            ans_type = raw_ans
        elif isinstance(raw_ans, str):
            try:
                ans_type = AnswerType(raw_ans)
            except ValueError:
                ans_type = AnswerType.DETAIL
        else:
            ans_type = AnswerType.DETAIL

        orig_q = data.get("original_query") or data.get("query") or data.get("raw_query") or ""
        raw_q = data.get("raw_query") or orig_q
        norm_q = data.get("normalized_query") or orig_q
        sem_q = data.get("semantic_query") or data.get("retrieval_query") or norm_q
        knowledge_q = data.get("knowledge_query", data.get("is_knowledge_query", True))
        intent = data.get("semantic_intent") or data.get("intent") or "COURSE.general_inquiry"
        confidence = float(data.get("intent_confidence") if data.get("intent_confidence") is not None else data.get("confidence", 0.95))

        return cls(
            raw_query=raw_q,
            original_query=orig_q,
            normalized_query=norm_q,
            semantic_query=sem_q,
            requirements=data.get("requirements") or [],
            knowledge_query=bool(knowledge_q),
            semantic_intent=intent,
            intent_confidence=confidence,
            answer_type=ans_type,
            entities=data.get("entities") or data.get("extracted_entities") or [],
            attributes=data.get("attributes") or data.get("requested_attributes") or [],
            required_slots=data.get("required_slots") or [],
            constraints=data.get("constraints") or [],
            temporal_constraints=data.get("temporal_constraints") or {"is_current": True, "effective_year": "2026"},
            retrieval_query=data.get("retrieval_query") or sem_q or norm_q,
            retrieval_collections=data.get("retrieval_collections") or data.get("allowed_collections") or ["organization", "faq"],
            canonical_source_id=data.get("canonical_source_id") or data.get("canonical_faq_id"),
            source_authority_requirement=int(data.get("source_authority_requirement") if data.get("source_authority_requirement") is not None else data.get("source_authority", 50)),
            topic=data.get("topic", "general"),
            entity=data.get("entity", "Analytics Avenue"),
            standalone_query=data.get("standalone_query") or norm_q,
            search_query=data.get("search_query") or sem_q or norm_q,
            expanded_query=data.get("expanded_query") or f"{norm_q} Analytics Avenue",
            required_facts=data.get("required_facts") or [],
            forbidden_topics=data.get("forbidden_topics") or [],
            canonical_faq_id=data.get("canonical_faq_id") or data.get("canonical_source_id"),
            is_canonical_hit=bool(data.get("is_canonical_hit", False)),
            canonical_answer=data.get("canonical_answer"),
            intent_domain=data.get("intent_domain") or (intent.split(".", 1)[0] if "." in intent else "COURSE"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "raw_query": self.raw_query or self.original_query,
            "original_query": self.original_query,
            "query": self.original_query,
            "normalized_query": self.normalized_query,
            "semantic_query": self.semantic_query or self.standalone_query,
            "requirements": self.requirements,
            "knowledge_query": self.knowledge_query,
            "is_knowledge_query": self.knowledge_query,
            "semantic_intent": self.semantic_intent,
            "intent": self.semantic_intent,
            "intent_confidence": self.intent_confidence,
            "confidence": self.intent_confidence,
            "answer_type": self.answer_type.value if isinstance(self.answer_type, AnswerType) else str(self.answer_type),
            "entities": self.entities,
            "extracted_entities": self.entities,
            "attributes": self.attributes,
            "requested_attributes": self.attributes,
            "required_slots": self.required_slots,
            "constraints": self.constraints,
            "temporal_constraints": self.temporal_constraints,
            "retrieval_query": self.retrieval_query,
            "standalone_query": self.standalone_query,
            "search_query": self.search_query,
            "expanded_query": self.expanded_query,
            "retrieval_collections": self.retrieval_collections,
            "allowed_collections": self.retrieval_collections,
            "canonical_source_id": self.canonical_source_id,
            "canonical_faq_id": self.canonical_faq_id,
            "source_authority_requirement": self.source_authority_requirement,
            "source_authority": self.source_authority_requirement,
            "topic": self.topic,
            "entity": self.entity,
            "required_facts": self.required_facts,
            "forbidden_topics": self.forbidden_topics,
            "is_canonical_hit": self.is_canonical_hit,
            "canonical_answer": self.canonical_answer,
            "intent_domain": self.intent_domain,
        }


class QueryResolutionEngine:
    """Master Query Resolver unifying normalization, intent, answer-type, and routing."""

    @classmethod
    def classify_answer_type(cls, query: str, intent_path: str = "") -> AnswerType:
        q_lower = query.lower()

        # Referral questions
        if "referral" in q_lower:
            if re.search(r"^(is|are|do|does|can|will|should|has|have)\b", q_lower):
                return AnswerType.YES_NO
            return AnswerType.DEFINITION

        # Placement guarantee questions
        if ("placement" in q_lower or "job" in q_lower) and any(g in q_lower for g in ["guarantee", "guaranteed", "sure", "for sure", "promise"]):
            return AnswerType.YES_NO

        # Count questions
        if re.search(r"\b(how\s+many|number\s+of|count\s+of|total\s+number)\b", q_lower):
            return AnswerType.COUNT

        # Yes/No questions
        if re.search(r"^(is|are|do|does|can|will|should|has|have|was|were)\b", q_lower) and not re.search(r"\b(or|what|which)\b", q_lower):
            return AnswerType.YES_NO

        # Comparison questions
        if re.search(r"\b(versus|vs|difference\s+between|compare|different\s+from|or\s+an?\s+it\s+company)\b", q_lower):
            return AnswerType.COMPARISON

        # List questions
        if re.search(r"\b(list|what\s+are\s+the|which\s+all|all\s+the|topics\s+covered|name\s+the)\b", q_lower) and not re.search(r"\b(how\s+many)\b", q_lower):
            return AnswerType.LIST

        # Definition / Description (e.g., What is X?)
        if re.search(r"\b(what\s+is\s+the|what\s+is\s+a|what\s+is|what\s+are|define|meaning\s+of|what\s+does\s+.*\s+mean)\b", q_lower):
            return AnswerType.DEFINITION

        # Summary / Overview
        if re.search(r"\b(what\s+does|overview|summary|brief|tell\s+me\s+about)\b", q_lower):
            return AnswerType.SUMMARY

        # Explanation / How
        if re.search(r"\b(how\s+(is|do|does|can|to)|explain|why)\b", q_lower):
            return AnswerType.EXPLANATION

        # Procedure / Steps
        if re.search(r"\b(how\s+to\s+enroll|how\s+to\s+join|admission\s+process|steps\s+to)\b", q_lower):
            return AnswerType.PROCEDURE

        return AnswerType.DETAIL

    @classmethod
    def extract_question_features(cls, query: str, intent_path: str = "") -> Tuple[List[str], List[str], List[str], List[str]]:
        """
        Deterministic Question Completeness extraction (Component 10).
        Extracts entities, requested attributes, constraints, and required slots directly from the question.
        """
        q_lower = query.lower()
        entities = []
        attributes = []
        constraints = []
        required_slots = []

        # Entities
        if any(k in q_lower for k in ["data analytics", "analytics"]):
            entities.append("Data Analytics")
        if any(k in q_lower for k in ["generative ai", "gen ai", "genai", "llm"]):
            entities.append("Generative AI")
        if any(k in q_lower for k in ["machine learning", "ml"]):
            entities.append("Machine Learning")
        if any(k in q_lower for k in ["python", "sql", "power bi", "powerbi"]):
            entities.append("Technical Tools")
        if any(k in q_lower for k in ["finance", "bfsi", "banking", "financial", "revenue"]):
            entities.append("Finance & BFSI")
        if any(k in q_lower for k in ["real estate", "realty", "property"]):
            entities.append("Real Estate")
        if any(k in q_lower for k in ["healthcare", "hospital", "clinical", "medical"]):
            entities.append("Healthcare")
        if any(k in q_lower for k in ["manufacturing", "supply chain", "logistics", "inventory"]):
            entities.append("Supply Chain & Manufacturing")
        if any(k in q_lower for k in ["ecommerce", "e-commerce", "retail", "clv"]):
            entities.append("E-Commerce & Retail")
        if any(k in q_lower for k in ["analytics avenue", "company", "institute", "organization"]):
            entities.append("Analytics Avenue")
        if any(k in q_lower for k in ["student", "students", "learner", "learners", "freshers", "college"]):
            entities.append("Students")
        if "referral" in q_lower:
            entities.append("Referral Program")

        # Specific Question Attributes & Slots (derived directly from question words)
        if "referral" in q_lower:
            attributes.append("referral")
            required_slots.append("referral_program_definition")
        if ("placement" in q_lower or "job" in q_lower) and any(g in q_lower for g in ["guarantee", "guaranteed", "sure", "for sure", "promise"]):
            attributes.append("placement_guarantee")
            required_slots.append("placement_guarantee")
        elif any(k in q_lower for k in ["placement", "placements", "job support", "job assistance", "hiring", "interview prep", "salary package"]):
            attributes.append("placement")
            required_slots.append("placement_support")
        if any(k in q_lower for k in ["certificate", "certification", "certify", "certified"]):
            attributes.append("certification")
            required_slots.append("certification")
        if any(k in q_lower for k in ["eligible", "eligibility", "join", "enroll", "admission", "apply"]):
            attributes.append("eligibility")
            required_slots.append("eligibility_criteria")
        if any(k in q_lower for k in ["fee", "fees", "cost", "price", "emi", "installment"]):
            attributes.append("fees")
            required_slots.append("fee_structure")
        if any(k in q_lower for k in ["duration", "how long", "time", "hours", "schedule", "workload"]):
            attributes.append("duration")
            required_slots.append("duration_weeks")
        if any(k in q_lower for k in ["record", "recording", "recordings", "miss", "missed"]):
            attributes.append("recorded_sessions")
            required_slots.append("recorded_sessions")
        if any(k in q_lower for k in ["curriculum", "syllabus", "module", "topics", "learn"]):
            attributes.append("curriculum")
            required_slots.append("curriculum_overview")
        if any(k in q_lower for k in ["project", "projects", "capstone", "real world"]):
            attributes.append("projects")
            required_slots.append("real_world_projects")
        if any(k in q_lower for k in ["mentor", "mentors", "faculty", "trainer", "who teaches", "interact with mentor"]):
            attributes.append("mentors")
            required_slots.append("mentor_profiles")
        if any(k in q_lower for k in ["career gap", "gap in career", "break in career", "restart career", "gap of"]):
            attributes.append("career_fit")
            required_slots.append("career_gap_support")
            required_slots.append("background_transition")
            required_slots.append("career_fit_support")
        if any(k in q_lower for k in ["career transition", "career switch", "switch career"]):
            attributes.append("career_transition")
            required_slots.append("transition_support")
        if any(k in q_lower for k in ["fresher", "freshers", "new grad", "new grads", "beginner", "beginners"]):
            if any(h in q_lower for h in ["help", "support", "benefit", "value", "how", "what support"]):
                attributes.append("fresher_support")
                required_slots.append("fresher_support_and_roadmap")
        if "placement" in q_lower and any(p in q_lower for p in ["process", "support", "framework", "how", "explain", "model", "assistance"]):
            attributes.append("placement_process")
            required_slots.append("placement_process_framework")
        if any(k in q_lower for k in ["industry ready", "industry readiness", "benefit", "why join", "advantage"]):
            attributes.append("value_proposition")
            required_slots.append("industry_readiness_factors")

        # Constraints
        if any(k in q_lower for k in ["final year", "final semester"]):
            constraints.append("final_year")
        if any(k in q_lower for k in ["fresher", "freshers", "graduate", "graduates"]):
            constraints.append("fresher")
        if any(k in q_lower for k in ["weekend", "saturday", "sunday"]):
            constraints.append("weekend")
        if any(k in q_lower for k in ["non-tech", "non tech", "non-it", "non it", "mechanical", "civil"]):
            constraints.append("non_tech_background")
        # Extract query-derived domain slots for specific topics
        for domain_kw in ["bioinformatics", "biotechnology", "healthcare", "finance", "bfsi", "real estate", "supply chain", "manufacturing", "ecommerce", "retail", "telemetry", "greentech", "green tech", "automobile"]:
            if domain_kw in q_lower:
                slot_name = f"{domain_kw.replace(' ', '_')}_applications"
                if slot_name not in required_slots:
                    required_slots.append(slot_name)

        # Pull from INTENT_ONTOLOGY only if intent has high alignment with query
        try:
            from app.services.hierarchical_intent_classifier import INTENT_ONTOLOGY
            if intent_path in INTENT_ONTOLOGY and not any(k in q_lower for k in ["bioinformatics", "greentech", "green tech", "automobile"]):
                ont = INTENT_ONTOLOGY[intent_path]
                for s in ont.required_slots:
                    if s not in required_slots:
                        required_slots.append(s)
        except Exception:
            pass

        return entities, attributes, constraints, required_slots

    @classmethod
    def is_knowledge_shaped_query(cls, query: str) -> bool:
        """
        Determines whether a query is asking for information that could plausibly
        exist in the knowledge base (courses, analytics, mentors, projects, industries,
        tools, fees, eligibility, duration, schedule, career, applications, etc.).
        """
        if not query or not query.strip():
            return False

        q_clean = query.strip().lower()

        # Pure greeting / acknowledgement filter
        greeting_words = {"hi", "hello", "hey", "hola", "namaste", "good morning", "good afternoon", "good evening"}
        ack_words = {"thanks", "thank you", "ok", "okay", "got it", "noted", "understood", "sure", "cool", "fine"}

        if q_clean in greeting_words or q_clean in ack_words:
            return False
        if len(q_clean.split()) <= 2 and any(q_clean.startswith(w) for w in ["hi", "hello", "hey", "thanks", "ok"]):
            return False

        # Knowledge indicators
        knowledge_signals = [
            "what", "how", "why", "when", "where", "which", "who", "can", "is", "are", "do", "does", "will",
            "analytics", "data", "engineering", "ai", "genai", "generative", "machine learning", "ml",
            "course", "program", "curriculum", "syllabus", "module", "topic", "project", "capstone",
            "mentor", "faculty", "trainer", "instructor", "fee", "cost", "price", "emi", "installment",
            "duration", "time", "week", "month", "schedule", "batch", "live", "recording", "recorded",
            "placement", "job", "career", "salary", "interview", "hiring", "eligibility", "eligible",
            "fresher", "student", "final year", "background", "transition", "switch",
            "application", "practical", "industry", "sector", "domain", "work", "use",
            "institute", "company", "organization", "analytics avenue", "different", "benefit",
            "tool", "python", "sql", "power bi", "powerbi", "tableau", "excel", "spark", "rag",
            "contribute", "possible", "help", "opportunity", "scope", "role"
        ]

        if any(sig in q_clean for sig in knowledge_signals):
            return True

        # Any substantive multi-word query is knowledge-shaped
        if len(q_clean.split()) >= 3:
            return True

        return False

    @classmethod
    def extract_requirements(
        cls,
        query: str,
        intent_path: str = "",
        answer_type: AnswerType = AnswerType.DETAIL
    ) -> List[Dict[str, Any]]:
        """
        Converts every user question into a structured requirement model (Phase 5).
        Example:
          'What all will you teach and is this program online or offline?'
          -> [{'id': 'curriculum', 'type': 'DETAIL', 'required': True}, {'id': 'delivery_mode', 'type': 'DETAIL', 'required': True}]
        """
        norm_q = WhatsAppNormalizer.normalize(query)
        q_lower = norm_q.lower()
        reqs: List[Dict[str, Any]] = []

        has_curr = any(k in q_lower for k in ["curriculum", "syllabus", "teach", "learn", "topics", "modules", "what will you teach", "what all will you teach", "cirriculum"])
        has_mode = any(k in q_lower for k in ["online", "offline", "classroom", "mode", "hybrid", "schedule", "timing", "recorded", "recording"])
        has_fee = any(k in q_lower for k in ["fee", "fees", "cost", "price", "emi", "installment", "pay"])
        has_duration = any(k in q_lower for k in ["duration", "how long", "timeline", "months", "weeks", "hours", "length"])
        has_projects = any(k in q_lower for k in ["project", "projects", "capstone", "capstones"])
        has_placement = any(k in q_lower for k in ["placement", "job", "career support", "hiring", "guarantee"])
        has_identity = any(k in q_lower for k in ["who are you", "who is this", "tell me about yourself", "about analytics avenue", "what is this company", "about your brand", "your brand"])
        has_bot = any(k in q_lower for k in ["are you ai", "are you an ai", "are you a bot", "is this ai", "are you human"])
        has_transition = any(k in q_lower for k in ["transition", "transistion", "switch", "career gap", "non-it", "non it", "background", "switch to"])
        has_process = any(k in q_lower for k in ["how to join", "procedure to join", "procedure", "admission process", "enrollment process", "steps to join", "how can i apply", "how do i enroll", "how to enroll"])
        has_eligibility = any(k in q_lower for k in ["who can join", "eligib", "qualification", "prerequisite", "beginner", "non-tech", "freshers", "fresher"])
        has_consultation = any(k in q_lower for k in ["why attend", "need to attend", "why should i attend", "why consultation", "attend the consultation", "attend the consulation"])

        def _get_granular_fee_requirements() -> List[Dict[str, Any]]:
            fee_reqs: List[Dict[str, Any]] = []
            has_generic_fee = any(k in q_lower for k in [
                "fee", "fees", "cost", "price", "pricing", "tuition", "charge", "charges", "pay"
            ])
            if has_generic_fee or intent_path == "ENROLLMENT.fees":
                fee_reqs.append({"id": "fees", "type": "PRICE_FEE", "required": True, "description": "Program fee structure"})
                fee_reqs.append({"id": "fee_structure", "type": "PRICE_FEE", "required": True, "description": "Course fee structure details"})

            if re.search(r"\bemi\b", q_lower):
                fee_reqs.append({"id": "emi_options", "type": "DETAIL", "required": True, "description": "Monthly EMI financing and installment options"})

            if re.search(r"\b(installment|instalment)s?\b", q_lower):
                fee_reqs.append({"id": "installment_terms", "type": "DETAIL", "required": True, "description": "Installment schedule and payment terms"})

            if re.search(r"\b(gst|tax|taxes|taxation)\b", q_lower):
                fee_reqs.append({"id": "gst_clarification", "type": "DETAIL", "required": True, "description": "GST tax clarification and tax breakup"})
                fee_reqs.append({"id": "tax_breakup", "type": "DETAIL", "required": True, "description": "Tax breakup details"})

            if re.search(r"\bscholarship[s]?\b", q_lower):
                fee_reqs.append({"id": "scholarship_policy", "type": "DETAIL", "required": True, "description": "Scholarship eligibility and criteria"})

            if re.search(r"\b(discount|early[\s\-]?bird|concession)s?\b", q_lower):
                fee_reqs.append({"id": "fee_concession", "type": "DETAIL", "required": True, "description": "Fee concession, discount, or early-bird rebate"})
                fee_reqs.append({"id": "discount_policy", "type": "DETAIL", "required": True, "description": "Discount and concession policy"})

            if re.search(r"\b(upfront|advance|registration\s+(payment|fee))\b", q_lower):
                fee_reqs.append({"id": "registration_payment", "type": "DETAIL", "required": True, "description": "Upfront registration payment"})
                fee_reqs.append({"id": "enrollment_advance", "type": "DETAIL", "required": True, "description": "Enrollment advance deposit"})

            if re.search(r"\b(payment\s+options?|payment\s+modes?|upi|card|net\s*banking)\b", q_lower):
                fee_reqs.append({"id": "payment_modes", "type": "DETAIL", "required": True, "description": "Accepted payment options and modes"})

            if not fee_reqs:
                fee_reqs.append({"id": "fees", "type": "PRICE_FEE", "required": True, "description": "Program fee structure"})
                fee_reqs.append({"id": "fee_structure", "type": "PRICE_FEE", "required": True, "description": "Program fee structure"})

            return fee_reqs

        # Multi-part question combinations
        if has_fee and has_duration:
            reqs.extend(_get_granular_fee_requirements())
            reqs.append({"id": "duration", "type": "DURATION", "required": True, "description": "Course duration and timeline"})
            return reqs

        if has_curr and has_projects:
            reqs.append({"id": "curriculum", "type": "DETAIL", "required": True, "description": "Curriculum topics and syllabus"})
            reqs.append({"id": "projects", "type": "LIST", "required": True, "description": "Capstone projects and industry domains"})
            return reqs

        if has_curr and has_mode:
            reqs.append({"id": "curriculum", "type": "DETAIL", "required": True, "description": "Curriculum topics and syllabus"})
            reqs.append({"id": "delivery_mode", "type": "DETAIL", "required": True, "description": "Online or offline learning mode"})
            return reqs

        if has_fee and has_curr:
            reqs.extend(_get_granular_fee_requirements())
            reqs.append({"id": "curriculum", "type": "DETAIL", "required": True, "description": "Curriculum topics and syllabus"})
            return reqs

        # Single requirement paths
        if has_process or intent_path == "ENROLLMENT.process":
            reqs.append({"id": "enrollment_process", "type": "DETAIL", "required": True, "description": "Structured enrollment and admission procedure steps"})
            return reqs

        if has_eligibility or intent_path == "ENROLLMENT.eligibility":
            reqs.append({"id": "program_eligibility", "type": "DETAIL", "required": True, "description": "Program eligibility criteria and beginner prerequisites"})
            return reqs

        if has_consultation or (intent_path == "SUPPORT.consultation" and any(k in q_lower for k in ["why", "need", "attend", "what happens"])):
            reqs.append({"id": "consultation_details", "type": "DETAIL", "required": True, "description": "Purpose and benefits of 1-on-1 consultation session"})
            return reqs

        if has_fee or intent_path == "ENROLLMENT.fees":
            return _get_granular_fee_requirements()

        if has_duration or intent_path == "COURSE.duration":
            reqs.append({"id": "duration", "type": "DURATION", "required": True, "description": "Course duration and timeline"})
            return reqs

        if has_projects or intent_path == "PROJECT.list":
            reqs.append({"id": "projects", "type": "LIST", "required": True, "description": "Capstone projects and domains"})
            return reqs

        if has_curr or intent_path == "COURSE.curriculum":
            reqs.append({"id": "curriculum", "type": "DETAIL", "required": True, "description": "Program syllabus modules and curriculum"})
            return reqs

        if has_transition or intent_path == "CAREER.transition":
            reqs.append({"id": "career_transition_support", "type": "DETAIL", "required": True, "description": "Career transition guidance and support"})
            return reqs

        if has_placement or intent_path == "CAREER.placement":
            reqs.append({"id": "placement_support_details", "type": "DETAIL", "required": True, "description": "Placement assistance and hiring support"})
            return reqs

        if has_bot:
            reqs.append({"id": "ai_assistant_identity_confirmation", "type": "YES_NO", "required": True, "description": "AI assistant identity confirmation"})
            return reqs

        if has_identity or intent_path in ("SUPPORT.company", "GENERAL.broad_query"):
            reqs.append({"id": "organization_identity_overview", "type": "DETAIL", "required": True, "description": "Analytics Avenue organization overview"})
            return reqs

        if has_mode or intent_path == "COURSE.mode":
            reqs.append({"id": "delivery_mode", "type": "DETAIL", "required": True, "description": "Online or offline learning mode"})
            return reqs

        # Default single factual requirement
        reqs.append({
            "id": "factual_details",
            "type": answer_type.value if isinstance(answer_type, AnswerType) else "DETAIL",
            "required": True,
            "description": "Factual response to user question"
        })
        return reqs

    @classmethod
    def build_semantic_query(
        cls,
        normalized_query: str,
        intent_path: str = "",
        requirements: Optional[List[Dict[str, Any]]] = None
    ) -> str:
        """
        Builds an enhanced semantic query tailored for hybrid retrieval (Phase 11).
        Example:
          'What are the curriculum covered in generative ai?'
          -> 'What are the Generative AI curriculum syllabus modules topics covered?'
        """
        q_clean = normalized_query.strip()
        q_lower = q_clean.lower()

        if "generative ai" in q_lower or "gen ai" in q_lower or "genai" in q_lower:
            if "curriculum" in q_lower or "syllabus" in q_lower or "teach" in q_lower or "module" in q_lower:
                return "Generative AI curriculum syllabus modules topics covered LLMs Prompt Engineering RAG LangChain Analytics Avenue"
        if "data analytics" in q_lower or intent_path == "COURSE.curriculum":
            if "curriculum" in q_lower or "syllabus" in q_lower or "teach" in q_lower:
                return f"{q_clean} Python SQL Power BI Machine Learning curriculum syllabus Analytics Avenue"
        if "data engineering" in q_lower:
            return f"{q_clean} ETL Data Pipelines PySpark Databricks Airflow Data Warehouse Analytics Avenue"

        if "analytics avenue" not in q_lower and len(q_clean.split()) <= 4:
            return f"{q_clean} Analytics Avenue"
        return q_clean

    @classmethod
    def resolve(
        cls,
        raw_query: str,
        history: Optional[List[Dict[str, Any]]] = None,
        conversation_context: Optional[Dict[str, Any]] = None
    ) -> ResolvedQuery:
        """Constructs an authoritative ResolvedQuery object."""
        from app.services.hierarchical_intent_classifier import HierarchicalIntentClassifierV2
        from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine

        # 1. WhatsApp & typo normalization
        norm_q = WhatsAppNormalizer.normalize(raw_query)

        # 2. Contextual follow-up resolution
        last_topic = ""
        last_intent = ""
        if conversation_context:
            last_topic = conversation_context.get("active_topic") or conversation_context.get("current_program", "")
            last_intent = conversation_context.get("last_intent", "")

        standalone_q, follow_intent, follow_ans_type = ConversationResolver.resolve_followup(
            norm_q, history=history, last_topic=last_topic, last_intent=last_intent
        )

        # 2.5 Out-of-Domain & Canary Guard
        q_clean_lower = standalone_q.lower()
        if re.search(r"\b(who\s+is\s+(the\s+|your\s+)?ceo|annual\s+revenue|revenue\s+in\s+\d+|how\s+many\s+(total\s+)?(full[- ]time\s+)?employees|square\s+footage|exact\s+placement\s+percentage|virat\s+kohli|cricket|football|recipe|weather)\b", q_clean_lower):
            return ResolvedQuery(
                raw_query=raw_query,
                original_query=raw_query,
                normalized_query=norm_q,
                semantic_query=standalone_q,
                requirements=[{"id": "out_of_domain", "type": "UNKNOWN", "required": False}],
                knowledge_query=False,
                semantic_intent="GENERAL.out_of_domain" if any(w in q_clean_lower for w in ["virat kohli", "cricket", "football", "recipe", "weather"]) else "GENERAL.unsupported",
                intent_confidence=0.99,
                answer_type=AnswerType.UNKNOWN,
                entities=[],
                attributes=[],
                required_slots=[],
                constraints=[],
                temporal_constraints={"is_current": True},
                retrieval_query=standalone_q,
                retrieval_collections=[],
                canonical_source_id=None,
                source_authority_requirement=0,
                topic="unsupported",
                entity="none",
                standalone_query=standalone_q,
                search_query=standalone_q,
                expanded_query=standalone_q,
                required_facts=[],
                forbidden_topics=[],
                canonical_faq_id=None,
                is_canonical_hit=False,
                canonical_answer=None,
                intent_domain="GENERAL",
            )

        # 3. Authoritative Intent Classification
        if follow_intent:
            intent_path = follow_intent
            confidence = 0.98
        else:
            h_intent = HierarchicalIntentClassifierV2.classify(standalone_q)
            intent_path = h_intent.full_path
            confidence = h_intent.confidence

        # 4. Knowledge Query Detection
        is_knowledge = cls.is_knowledge_shaped_query(standalone_q)
        if intent_path == "GENERAL.conversational" and is_knowledge:
            logger.info(f"SEMANTIC_RESOLVER | query appears knowledge-oriented | promoted from GENERAL.conversational | text={standalone_q[:50]!r}")
            intent_path = "COURSE.general_inquiry"
            confidence = 0.40

        # 5. Canonical FAQ Fast-Path Resolution
        canonical_match = CanonicalFactResolutionEngine.match_canonical_faq(standalone_q, intent_path=intent_path)
        canonical_faq_id = None
        is_canonical_hit = False
        canonical_answer = None
        source_authority = 50
        required_facts: List[str] = []
        forbidden_topics: List[str] = []

        if canonical_match is not None:
            faq_entity, match_score = canonical_match
            if match_score >= 0.65:
                canonical_faq_id = faq_entity.faq_id
                is_canonical_hit = True
                canonical_answer = faq_entity.answer
                source_authority = faq_entity.source_authority
                required_facts = faq_entity.required_facts
                forbidden_topics = faq_entity.forbidden_facts

        # 6. Answer-Type Classification
        if follow_ans_type:
            answer_type = follow_ans_type
        else:
            answer_type = cls.classify_answer_type(standalone_q, intent_path=intent_path)

        # 7. Immutable Collection Routing
        retrieval_collections = ["organization", "faq"]
        if intent_path.startswith("ORGANIZATION."):
            retrieval_collections = ["organization", "faq"]
            if not forbidden_topics:
                forbidden_topics = ["tuition_breakdown"]
        elif intent_path.startswith("SUPPORT.location"):
            retrieval_collections = ["organization", "faq"]
        else:
            retrieval_collections = ["organization", "faq"]

        # 8. Extract Question Completeness Features & Structured Requirements
        entities, attributes, constraints, required_slots = cls.extract_question_features(standalone_q, intent_path=intent_path)
        requirements = cls.extract_requirements(standalone_q, intent_path=intent_path, answer_type=answer_type)
        intent_domain = intent_path.split(".", 1)[0] if "." in intent_path else "COURSE"

        # 9. Semantic Query & Search Expansion (Phase 11)
        semantic_query = cls.build_semantic_query(standalone_q, intent_path=intent_path, requirements=requirements)
        retrieval_query = semantic_query
        expanded_query = f"{semantic_query} Analytics Avenue" if "analytics avenue" not in semantic_query.lower() and len(semantic_query.split()) <= 3 else semantic_query

        topic = intent_path.split(".", 1)[-1] if "." in intent_path else "general"
        entity = entities[0] if entities else "Analytics Avenue"

        resolved = ResolvedQuery(
            raw_query=raw_query,
            original_query=raw_query,
            normalized_query=norm_q,
            semantic_query=semantic_query,
            requirements=requirements,
            knowledge_query=is_knowledge,
            semantic_intent=intent_path,
            intent_confidence=confidence,
            answer_type=answer_type,
            entities=entities,
            attributes=attributes,
            required_slots=required_slots,
            constraints=constraints,
            temporal_constraints={"is_current": True, "effective_year": "2026"},
            retrieval_query=retrieval_query,
            retrieval_collections=retrieval_collections,
            canonical_source_id=canonical_faq_id,
            source_authority_requirement=source_authority,
            topic=topic,
            entity=entity,
            standalone_query=standalone_q,
            search_query=retrieval_query,
            expanded_query=expanded_query,
            required_facts=required_facts,
            forbidden_topics=forbidden_topics,
            canonical_faq_id=canonical_faq_id,
            is_canonical_hit=is_canonical_hit,
            canonical_answer=canonical_answer,
            intent_domain=intent_domain,
        )

        logger.info(
            f"AUTHORITATIVE_SEMANTIC_CONTRACT_CREATED | intent={resolved.semantic_intent} | "
            f"confidence={resolved.intent_confidence:.2f} | knowledge_query={resolved.knowledge_query} | "
            f"answer_type={resolved.answer_type.value} | collections={resolved.retrieval_collections} | "
            f"canonical_hit={resolved.is_canonical_hit} | canonical_id={resolved.canonical_source_id} | "
            f"requirements_count={len(requirements)}"
        )
        return resolved


@dataclass
class RequirementItem:
    name: str
    type: str = "SLOT"
    required: bool = True
    fulfilled: bool = False
    evidence_id: Optional[str] = None
    evidence_text: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "required": self.required,
            "fulfilled": self.fulfilled,
            "evidence_id": self.evidence_id,
            "evidence_text": self.evidence_text,
        }


def extract_requirements(query: str, intent_path: str = "", answer_type: AnswerType = AnswerType.DETAIL) -> List[RequirementItem]:
    """Module-level function returning a list of RequirementItem dataclass objects."""
    raw_reqs = QueryResolutionEngine.extract_requirements(query, intent_path, answer_type)
    items = []
    for r in raw_reqs:
        if isinstance(r, dict):
            items.append(RequirementItem(
                name=r.get("id") or r.get("name") or "requirement",
                type=r.get("type", "SLOT"),
                required=r.get("required", True),
                fulfilled=r.get("fulfilled", False),
                evidence_id=r.get("evidence_id"),
                evidence_text=r.get("evidence_text"),
            ))
        elif isinstance(r, RequirementItem):
            items.append(r)
    return items


def build_semantic_query(raw_query: str, intent_path: str = "") -> str:
    """Module-level function building an enhanced semantic query."""
    return QueryResolutionEngine.build_semantic_query(raw_query, intent_path)


