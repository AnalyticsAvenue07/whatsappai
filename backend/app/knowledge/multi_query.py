"""
multi_query.py — Rule-Based Multi-Query Expansion & Multi-Entity Decomposition

Generates deterministic query reformulations and decomposes multi-entity/compound queries
into tracked atomic slots with explicit completeness requirements.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional
from app.knowledge.entity_normalizer import EntityNormalizer

logger = logging.getLogger(__name__)

# Domain synonym table — pure semantic synonyms only (NO injected city/price facts)
_SYNONYM_MAP = {
    "fee": ["cost", "price", "payment plan"],
    "fees": ["cost", "price", "payment plan", "tuition"],
    "emi": ["installment", "payment options"],
    "scholarship": ["discount", "fee waiver"],
    "course": ["program", "training", "curriculum"],
    "program": ["course", "training", "track"],
    "curriculum": ["syllabus", "modules", "course content"],
    "syllabus": ["curriculum", "modules", "topics covered"],
    "duration": ["timeline", "how long", "length"],
    "placement": ["job support", "career assistance", "hiring"],
    "salary": ["compensation", "package", "ctc"],
    "transition": ["switch", "career change", "move"],
    "project": ["capstone", "case study", "practical application"],
    "projects": ["capstones", "case studies", "practical applications"],
    "certification": ["certificate", "credential"],
}

_STOP_WORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "i", "me", "my", "we", "us", "you", "your", "it", "its",
    "this", "that", "these", "those", "there", "here",
    "and", "or", "but", "for", "of", "in", "on", "at", "to", "by",
    "with", "from", "about", "like", "into", "can", "do", "does",
    "what", "when", "where", "how", "why", "who", "which",
    "please", "tell", "know", "want", "need", "would", "could", "will",
}


class MultiQueryExpander:
    """
    Expands a single retrieval query into multiple reformulations.
    Deterministic. <1ms per call. No entity hallucination.
    """

    def expand(self, query: str, n: int = 2) -> List[str]:
        n = max(1, min(n, 3))
        if n == 1:
            return [query]

        results: List[str] = [query]
        seen: set = {query.lower().strip()}

        # Synonym expansion
        syn_query = self._synonym_expand(query)
        norm = syn_query.lower().strip()
        if norm != query.lower().strip() and norm not in seen:
            results.append(syn_query)
            seen.add(norm)

        # Noun-phrase sub-query
        if len(results) < n:
            np_query = self._noun_phrase_query(query)
            norm = np_query.lower().strip() if np_query else ""
            if np_query and norm not in seen and len(np_query) >= 6:
                results.append(np_query)
                seen.add(norm)

        return results[:n]

    def _synonym_expand(self, query: str) -> str:
        extra_terms: List[str] = []
        q_lower = query.lower()
        for word in q_lower.split():
            clean_word = re.sub(r"[^a-z]", "", word)
            if clean_word in _SYNONYM_MAP and clean_word not in _STOP_WORDS:
                for syn in _SYNONYM_MAP[clean_word][:2]:
                    if syn not in q_lower:
                        extra_terms.append(syn)

        if extra_terms:
            return query + " " + " ".join(extra_terms[:2])
        return query

    def _noun_phrase_query(self, query: str) -> str:
        q = re.sub(
            r"^(what|how|where|when|is|are|can|does|do|tell me|explain|please)\s+",
            "",
            query.lower().strip(),
        )
        q = re.sub(r"[?!.,]+$", "", q).strip()
        tokens = [t for t in q.split() if t not in _STOP_WORDS and len(t) > 2]
        if not tokens:
            return ""
        return " ".join(tokens[:5])


_expander = None


def get_multi_query_expander() -> MultiQueryExpander:
    global _expander
    if _expander is None:
        _expander = MultiQueryExpander()
    return _expander


def get_subquery_intent(sub_query: str, default_intent: str = "") -> str:
    """
    Deterministically determines the fine-grained intent path for a sub-query.
    """
    sub_lower = sub_query.lower()

    if any(k in sub_lower for k in ["virat kohli", "cricket", "weather in", "recipe"]):
        return "GENERAL.out_of_domain"

    # Specific Domain / Technical / Sales Intents (Check First)
    if any(k in sub_lower for k in ["consultant", "schedule a call", "speak to", "talk with", "callback", "book a consultation", "arrange a call"]):
        return "SUPPORT.consultation"

    if any(k in sub_lower for k in ["career gap", "gap in career", "break in career", "restart career"]):
        return "COURSE.career_fit"

    if any(k in sub_lower for k in ["why should i join", "why join", "why choose", "what makes you different", "why analytics avenue", "benefits of joining"]):
        return "COURSE.value_proposition"

    if any(k in sub_lower for k in ["ml application", "machine learning application", "machine learning use case", "applied machine learning"]):
        return "TECHNICAL.ml_application"

    if any(k in sub_lower for k in ["mentor", "mentors", "instructor", "instructors", "faculty", "trainer", "who teaches", "who is teaching"]):
        return "COURSE.mentors"

    if any(k in sub_lower for k in ["resume", "linkedin", "profile guidance", "profile review", "mock interview", "interview prep", "career support"]):
        return "COURSE.career_support"

    if "sql" in sub_lower and any(k in sub_lower for k in ["concept", "what is", "explain", "basics", "queries"]):
        return "TECHNICAL.sql"
    if "python" in sub_lower and any(k in sub_lower for k in ["concept", "what is", "explain", "basics"]):
        return "TECHNICAL.python"
    if ("power bi" in sub_lower or "powerbi" in sub_lower) and any(k in sub_lower for k in ["concept", "what is", "explain", "basics"]):
        return "TECHNICAL.power_bi"

    if "project" in sub_lower or "capstone" in sub_lower or "portfolio" in sub_lower:
        return "PROJECT.list"

    if any(k in sub_lower for k in ["online or offline", "online", "offline", "learning mode", "delivery mode", "class timing", "schedule", "recorded session", "recordings"]):
        return "COURSE.mode"

    if any(k in sub_lower for k in ["how to join", "procedure to join", "procedure", "admission process", "enrollment process", "steps to join", "how can i apply", "how do i enroll"]):
        return "ENROLLMENT.process"

    if any(k in sub_lower for k in ["who can join", "eligib", "qualification", "prerequisite", "beginner", "non-tech", "fresher"]):
        return "ENROLLMENT.eligibility"

    if any(k in sub_lower for k in ["career transition", "career switch", "transistion", "transition"]):
        return "CAREER.transition"

    if any(k in sub_lower for k in ["salary", "package", "ctc", "lpa", "compensation", "income", "earn"]):
        return "CAREER.salary"

    if any(k in sub_lower for k in ["placement", "job call", "job assistance", "placement support", "placement opportunities"]):
        return "PLACEMENT.support"

    if any(k in sub_lower for k in ["curriculum", "syllabus", "module", "modules", "topics covered", "cirriculum", "curriculam"]):
        return "COURSE.curriculum"

    if any(k in sub_lower for k in ["fee", "fees", "cost", "price", "emi", "tuition"]):
        return "ENROLLMENT.fees"

    if any(k in sub_lower for k in ["where", "location", "located", "office", "address", "city"]):
        return "SUPPORT.location"

    if any(k in sub_lower for k in ["organization", "organisation", "company", "who is", "about you", "mission", "brand"]):
        return "SUPPORT.company"

    # If default_intent is specific and valid, preserve it
    if default_intent and not default_intent.startswith("GENERAL.") and default_intent != "COURSE.catalog":
        return default_intent

    if any(k in sub_lower for k in ["course", "courses", "program", "programs", "catalog", "offerings", "ongoing"]):
        return "COURSE.catalog"

    return default_intent or "COURSE.catalog"


def extract_and_strip_persona(query: str) -> Tuple[str, Optional[str]]:
    """
    Extracts persona background clauses from user questions.
    Returns (stripped_query, persona_clause).
    Example:
      'I am from finance background what kind of projects and placement that you will give'
      -> ('what kind of projects and placement that you will give', 'finance background')
    """
    if not query:
        return query, None

    persona_patterns = [
        r"(?i)\b(?:i\s+am|i'm|im|myself|coming)\s+(?:from|having|with|a)?\s*(?:(?:a|an)?\s*(?:non-tech|non\s+tech|finance|commerce|mechanical|civil|electrical|arts|science|sales|marketing|operations|hr|bpo|freshers?|beginner|experienced|it)\s*(?:background|graduate|engineer|professional|domain|experience|field)?)\b",
        r"(?i)\b(?:as\s+a\s+(?:fresher|beginner|non-tech|non\s+tech|working\s+professional|graduate|career\s+switcher))\b",
        r"(?i)\b(?:having\s+\d+\+?\s+years?\s+(?:of\s+)?experience\s+(?:in\s+[\w\s]+)?)\b",
    ]

    matched_persona = None
    stripped = query

    for pat in persona_patterns:
        m = re.search(pat, stripped)
        if m:
            matched_persona = m.group(0).strip()
            stripped = stripped[:m.start()] + " " + stripped[m.end():]
            break

    stripped = re.sub(r"^[,\s;]+", "", stripped)
    stripped = re.sub(r"\s+", " ", stripped).strip()

    if len(stripped.split()) < 2:
        return query, matched_persona

    return stripped, matched_persona


def split_multi_intent_query(query: str) -> List[str]:
    """
    Split a compound or multi-entity query into distinct semantic sub-queries.
    Example: 'Explain the courses and curriculum in Machine Learning and Generative AI'
    -> ['Machine Learning course', 'Machine Learning curriculum', 'Generative AI course', 'Generative AI curriculum']
    """
    if not query:
        return []

    clean_query, _ = extract_and_strip_persona(query)
    text = " ".join(clean_query.split())
    q_lower = text.lower()

    # Special handling for multi-program compound queries (Bug 6 & 8)
    has_ml = bool(re.search(r"\b(machine learning|ml)\b", q_lower))
    has_genai = bool(re.search(r"\b(generative ai|gen\s*ai|genai)\b", q_lower))
    has_da = bool(re.search(r"\b(data analytics)\b", q_lower))
    has_de = bool(re.search(r"\b(data engineering)\b", q_lower))
    has_curr = bool(re.search(r"\b(curriculum|syllabus|modules?|what all will you teach|teach|learn|topics?|cirriculum)\b", q_lower))
    has_proj = bool(re.search(r"\b(projects?|capstones?)\b", q_lower))
    has_placement = bool(re.search(r"\b(placements?|jobs?|career\s+transition|career\s+switch|hiring|opportunities)\b", q_lower))
    has_course = bool(re.search(r"\b(courses?|programs?|training|bootcamp|classes?)\b", q_lower))
    has_org = bool(re.search(r"\b(company|organization|analytics avenue|brand|institute|academy|about you|who are you)\b", q_lower))
    has_fee = bool(re.search(r"\b(fees?|cost|pricing|charges?|tuition|installment|emi)\b", q_lower))
    has_mode = bool(re.search(r"\b(online|offline|mode|timing|schedule|weekend|weekday|recorded|recordings?|live)\b", q_lower))
    has_process = bool(re.search(r"\b(how to join|procedure|process|enroll|admission|apply|register|steps?)\b", q_lower))
    has_eligibility = bool(re.search(r"\b(eligib|who can join|qualification|prerequisites?|beginner|freshers?|background)\b", q_lower))

    # Projects + Placement compound queries (T2)
    if has_proj and has_placement and ("and" in q_lower or "&" in q_lower or "," in q_lower or "what kind of" in q_lower):
        prog = "Machine Learning" if has_ml else ("Generative AI" if has_genai else ("Data Analytics" if has_da else ("Data Engineering" if has_de else "Analytics Avenue")))
        return [
            f"{prog} practical industry projects and domains",
            f"{prog} career transition and placement support"
        ]

    # Curriculum + Mode compound queries
    if has_curr and has_mode and ("and" in q_lower or "&" in q_lower or "," in q_lower):
        prog = "Machine Learning" if has_ml else ("Generative AI" if has_genai else ("Data Analytics" if has_da else ("Data Engineering" if has_de else "Analytics Avenue program")))
        return [
            f"{prog} curriculum and topics taught",
            f"{prog} learning mode online or offline"
        ]

    if (has_curr or has_course) and has_proj and ("and" in q_lower or "&" in q_lower or "," in q_lower):
        prog = "Machine Learning" if has_ml else ("Generative AI" if has_genai else ("Data Analytics" if has_da else "Analytics Avenue"))
        return [
            f"{prog} curriculum and syllabus",
            f"{prog} industry capstone projects"
        ]

    if has_org and (has_course or has_curr) and ("and" in q_lower or "&" in q_lower or "," in q_lower):
        return [
            "Analytics Avenue organization overview and mission",
            "Analytics Avenue course catalog and learning programs"
        ]

    has_salary = bool(
        re.search(r"\b(salary|package|ctc|lpa|compensation|income|earnings?)\b", q_lower)
        or re.search(r"\b(how\s+much\s+)?(can|will)\s+i\s+(earn|make)\b", q_lower)
    )
    if has_fee and has_salary and ("and" in q_lower or "&" in q_lower or "," in q_lower):
        prog = "Machine Learning" if has_ml else ("Generative AI" if has_genai else ("Data Analytics" if has_da else ("Data Engineering" if has_de else "Analytics Avenue program")))
        return [
            f"{prog} fee structure and payment options",
            f"{prog} expected salary and compensation"
        ]

    if has_fee and (has_curr or has_course) and ("and" in q_lower or "&" in q_lower or "," in q_lower):
        prog = "Machine Learning" if has_ml else ("Generative AI" if has_genai else ("Data Analytics" if has_da else ("Data Engineering" if has_de else "Analytics Avenue program")))
        return [
            f"{prog} curriculum and courses",
            f"{prog} fee structure and payment options"
        ]

    if has_ml and has_genai:
        if has_curr and has_course:
            # Bug 6: Four explicit atomic requirements
            return [
                "Machine Learning course",
                "Machine Learning curriculum",
                "Generative AI course",
                "Generative AI curriculum"
            ]
        elif has_curr:
            return [
                "Machine Learning curriculum",
                "Generative AI curriculum"
            ]
        elif has_course:
            return [
                "Machine Learning course",
                "Generative AI course"
            ]
        else:
            return [
                "Machine Learning course overview",
                "Generative AI course overview"
            ]

    if has_da and has_de:
        if has_curr and has_course:
            return [
                "Data Analytics course",
                "Data Analytics curriculum",
                "Data Engineering course",
                "Data Engineering curriculum"
            ]
        elif has_curr:
            return [
                "Data Analytics curriculum",
                "Data Engineering curriculum"
            ]
        else:
            return [
                "Data Analytics course",
                "Data Engineering course"
            ]

    # Split by transition conjunctions (Fix 6)
    split_regex = re.compile(r"\b(?:and\s+(?:also|what|how|where|when|why|is|are|will|can|could|do|does|tell\s+me|then)|and\s+then|and\s+also|as\s+well\s+as|then)\b|[?;]+", re.IGNORECASE)
    raw_parts = split_regex.split(text)

    parts = []
    for part in raw_parts:
        part_clean = part.strip()
        if part_clean and len(part_clean.split()) >= 2:
            parts.append(part_clean)

    return parts if parts else [query]


def decompose_to_atomic_slots(query: str, intent_path: str = "") -> List[Dict[str, Any]]:
    """
    Decomposes multi-intent or multi-program queries into atomic queries with tracked required slots,
    query types (e.g. LIST_ALL), content types, programs, and completeness requirements.
    """
    sub_queries = split_multi_intent_query(query)
    atomic_records = []

    # Check if query requests "ALL" entities
    q_lower_full = query.lower()
    is_list_all = bool(re.search(r"\b(all|all the|list of all|every|complete list)\b", q_lower_full))

    for idx, sub_q in enumerate(sub_queries):
        sub_lower = sub_q.lower()
        sub_intent = get_subquery_intent(sub_q, default_intent=intent_path)
        prog_slug = EntityNormalizer.normalize_program(sub_q) or "all"

        query_type = "factual"
        content_type = "faq"
        completeness_required = False
        slots = []

        if "project" in sub_lower or sub_intent.startswith("PROJECT"):
            query_type = "LIST_ALL" if is_list_all or "projects" in sub_lower else "list"
            content_type = "project"
            completeness_required = (query_type == "LIST_ALL")
            slots = ["project_name", "domain", "skills", "description"]
        elif "curriculum" in sub_lower or "syllabus" in sub_lower or sub_intent == "COURSE.curriculum":
            query_type = "curriculum"
            content_type = "curriculum"
            completeness_required = True
            slots = ["curriculum_modules", "topics", "tools"]
        elif "mode" in sub_lower or "online" in sub_lower or "offline" in sub_lower or sub_intent == "COURSE.mode":
            query_type = "course_mode"
            content_type = "course"
            completeness_required = True
            slots = ["delivery_mode", "live_sessions", "recordings_access", "schedule"]
        elif "procedure" in sub_lower or "join" in sub_lower or sub_intent == "ENROLLMENT.process":
            query_type = "enrollment_process"
            content_type = "faq"
            completeness_required = True
            slots = ["registration", "consultation", "data_prescription", "enrollment_steps"]
        elif "eligib" in sub_lower or sub_intent == "ENROLLMENT.eligibility":
            query_type = "eligibility"
            content_type = "faq"
            slots = ["target_audience", "prerequisites", "beginner_friendly"]
        elif sub_intent == "CAREER.transition":
            query_type = "career_transition"
            content_type = "faq"
            slots = ["transition_framework", "domain_projects", "certifications", "job_readiness"]
        elif sub_intent == "PLACEMENT.support":
            query_type = "placement_support"
            content_type = "organization"
            slots = ["placement_modes", "organic_job_calls", "project_acquisition", "referral_network"]
        elif "course" in sub_lower or "program" in sub_lower or sub_intent == "COURSE.catalog":
            query_type = "LIST_ALL" if is_list_all else "catalog"
            content_type = "course_catalog"
            completeness_required = is_list_all
            slots = ["program_name", "duration", "mode", "key_skills", "curriculum_modules"]
        elif "fee" in sub_lower or sub_intent == "ENROLLMENT.fees":
            query_type = "fees"
            content_type = "fees"
            slots = ["fee_structure", "fees_and_emi", "emi_options", "consultation_link"]
        elif "location" in sub_lower or "where" in sub_lower or sub_intent == "SUPPORT.location":
            query_type = "location"
            content_type = "location"
            slots = ["headquarters", "registered_office", "operating_mode"]
        elif sub_intent.startswith("TECHNICAL"):
            query_type = "technical_concept"
            content_type = "technical"
            slots = ["concept_definition", "core_mechanisms", "key_components"]
        elif "organization" in sub_lower or "company" in sub_lower or sub_intent == "SUPPORT.company":
            query_type = "company_overview"
            content_type = "company"
            slots = ["identity", "mission", "segments"]
        else:
            slots = ["overview"]

        atomic_records.append({
            "atomic_query_id": f"q_{idx+1}",
            "question": sub_q,
            "program": prog_slug,
            "program_slug": prog_slug,
            "intent_path": sub_intent,
            "query_type": query_type,
            "content_type": content_type,
            "completeness_required": completeness_required,
            "required_slots": slots,
            "retrieval_status": "pending",
            "answer_status": "pending",
            "evidence_ids": [],
            "evidence_count": 0,
        })

    return atomic_records