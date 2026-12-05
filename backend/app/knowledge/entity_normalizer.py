"""
entity_normalizer.py — Knowledge & Entity Normalization Layer

Provides canonical entity mapping for programs, topics, tools, projects, and locations.
Ensures that variations across queries, documents, and conversation history
(e.g., "Data Analytics", "DA Program", "Data Analysis") resolve to unified canonical identifiers.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# ── Program Aliases ──────────────────────────────────────────────────────────
_PROGRAM_ALIASES: Dict[str, str] = {
    # Data Analytics
    "data analytics": "data_analytics",
    "data analytics program": "data_analytics",
    "data analytics course": "data_analytics",
    "data analytics training": "data_analytics",
    "data analysis": "data_analytics",
    "data analyst": "data_analytics",
    "data analyst program": "data_analytics",
    "da program": "data_analytics",
    "da course": "data_analytics",
    "da": "data_analytics",
    "analytics program": "data_analytics",
    "analytics course": "data_analytics",
    "power bi program": "data_analytics",
    "tableau program": "data_analytics",
    "business intelligence": "data_analytics",
    "business analytics": "data_analytics",
    
    # Data Engineering & GenAI
    "data engineering": "data_engineering_genai",
    "data engineering program": "data_engineering_genai",
    "data engineering course": "data_engineering_genai",
    "data engineering and generative ai": "data_engineering_genai",
    "data engineering generative ai": "data_engineering_genai",
    "data engineering genai": "data_engineering_genai",
    "data engineer": "data_engineering_genai",
    "data engineer program": "data_engineering_genai",
    "de program": "data_engineering_genai",
    "de course": "data_engineering_genai",
    "de": "data_engineering_genai",
    "big data program": "data_engineering_genai",
    "etl program": "data_engineering_genai",
    "pyspark program": "data_engineering_genai",
    
    # Generative AI
    "generative ai": "generative_ai",
    "generative ai program": "generative_ai",
    "generative ai course": "generative_ai",
    "gen ai": "generative_ai",
    "gen ai program": "generative_ai",
    "gen ai course": "generative_ai",
    "genai": "generative_ai",
    "genai program": "generative_ai",
    "genai course": "generative_ai",
    "generative artificial intelligence": "generative_ai",
    "llm program": "generative_ai",
    "llm course": "generative_ai",
    "rag program": "generative_ai",
    "agentic ai program": "generative_ai",
    "agentic ai": "generative_ai",
    
    # AI & Machine Learning
    "machine learning": "machine_learning",
    "machine learning program": "machine_learning",
    "machine learning course": "machine_learning",
    "ai and machine learning": "machine_learning",
    "ai machine learning": "machine_learning",
    "ai and ml": "machine_learning",
    "ai ml": "machine_learning",
    "ml program": "machine_learning",
    "ml course": "machine_learning",
    "ml": "machine_learning",
    "ai & ml": "machine_learning",
    "ai & ml program": "machine_learning",
    "artificial intelligence & machine learning": "machine_learning",
    "artificial intelligence and machine learning": "machine_learning",
    "deep learning program": "machine_learning",
    
    # Flagship Dual Program
    "data engineering + generative ai": "data_engineering_genai",
    "data engineering + gen ai": "data_engineering_genai",
    "data engineering gen ai": "data_engineering_genai",
    "de + genai": "data_engineering_genai",
    "flagship program": "data_engineering_genai",
    "flagship course": "data_engineering_genai",
}

# ── Technical Topic Aliases ──────────────────────────────────────────────────
_TOPIC_ALIASES: Dict[str, str] = {
    # SQL
    "sql": "sql",
    "mysql": "sql",
    "structured query language": "sql",
    "queries": "sql",
    "database queries": "sql",
    "joins": "sql",
    "window functions": "sql",
    
    # Python
    "python": "python",
    "pandas": "python",
    "numpy": "python",
    "matplotlib": "python",
    "seaborn": "python",
    
    # Power BI
    "power bi": "power_bi",
    "powerbi": "power_bi",
    "dax": "power_bi",
    "power query": "power_bi",
    "dashboards": "power_bi",
    "tableau": "power_bi",
    
    # Data Engineering Technologies
    "spark": "data_engineering_tech",
    "pyspark": "data_engineering_tech",
    "apache spark": "data_engineering_tech",
    "databricks": "data_engineering_tech",
    "etl": "data_engineering_tech",
    "data pipeline": "data_engineering_tech",
    "kafka": "data_engineering_tech",
    "snowflake": "data_engineering_tech",
    "bigquery": "data_engineering_tech",
    
    # Machine Learning Concepts
    "supervised learning": "machine_learning_concept",
    "unsupervised learning": "machine_learning_concept",
    "classification": "machine_learning_concept",
    "regression": "machine_learning_concept",
    "clustering": "machine_learning_concept",
    "scikit-learn": "machine_learning_concept",
    "scikit": "machine_learning_concept",
    
    # Generative AI Concepts
    "prompt engineering": "genai_concept",
    "rag": "genai_concept",
    "retrieval augmented generation": "genai_concept",
    "langchain": "genai_concept",
    "llamaindex": "genai_concept",
    "vector database": "genai_concept",
    "vector db": "genai_concept",
    "faiss": "genai_concept",
    "chromadb": "genai_concept",
    "fine-tuning": "genai_concept",
    "autonomous agents": "genai_concept",
    "agentic ai": "genai_concept",
}

# ── Location Concept Aliases ─────────────────────────────────────────────────
_LOCATION_CONCEPT_ALIASES: Dict[str, str] = {
    "headquarters": "headquarters",
    "head office": "headquarters",
    "hq": "headquarters",
    "main office": "headquarters",
    "registered office": "registered_office",
    "registered address": "registered_office",
    "corporate office": "registered_office",
    "office address": "office_address",
    "physical address": "office_address",
    "where are you located": "location_query",
    "where is your company located": "location_query",
    "where is your office": "location_query",
    "office location": "location_query",
    "company location": "location_query",
    "city": "city",
    "chennai office": "chennai_office",
    "meetup location": "meetup_location",
}

# ── Canonical Program Metadata ───────────────────────────────────────────────
CANONICAL_PROGRAMS: Dict[str, Dict[str, Any]] = {
    "data_analytics": {
        "slug": "data_analytics",
        "name": "Data Analytics Program",
        "label": "Popular",
        "duration": "3–4 months (12–16 weeks)",
        "mode": "Live Online + Recordings (Nationwide) | Monthly Meetups in Chennai",
        "audience": "Freshers, working professionals, non-IT background, career switchers",
        "key_skills": ["Python", "SQL", "Power BI", "Tableau", "Statistics & Probability", "Excel", "EDA", "Business Intelligence"],
        "project_count": 6,
        "is_current": True,
        "status": "active",
        "certification": "Analytics Avenue Certified Data Analyst",
    },
    "data_engineering_genai": {
        "slug": "data_engineering_genai",
        "name": "Data Engineering + Generative AI Program",
        "label": "Flagship",
        "duration": "16 weeks (4 months)",
        "mode": "Live Online — Weekly Saturday sessions + Recordings | Monthly Meetups in Chennai",
        "audience": "Freshers, working professionals, IT & non-IT professionals, career switchers",
        "key_skills": ["Python", "SQL", "Apache Spark / PySpark", "Databricks", "Cloud Warehouses (Snowflake/BigQuery)", "Generative AI", "LangChain", "RAG & Vector DBs", "Agentic AI", "ETL Pipelines"],
        "project_count": 6,
        "is_current": True,
        "status": "active",
        "certification": "Analytics Avenue Certified Data Engineer + GenAI Developer",
    },
    "generative_ai": {
        "slug": "generative_ai",
        "name": "Generative AI Program",
        "label": "Trending",
        "duration": "2–3 months (8–12 weeks)",
        "mode": "Live Online — Interactive Saturday Sessions",
        "audience": "Software engineers, data professionals, IT professionals, freshers",
        "key_skills": ["LLM Architecture (GPT, Gemini, Claude, Llama)", "Prompt Engineering", "LangChain & LlamaIndex", "RAG & Vector Databases", "Agentic AI Workflows", "Open-Source Fine-Tuning (PEFT/LoRA)", "Model Deployment"],
        "project_count": 3,
        "is_current": True,
        "status": "active",
        "certification": "Analytics Avenue Certified GenAI Developer",
    },
    "machine_learning": {
        "slug": "machine_learning",
        "name": "AI & Machine Learning Program",
        "label": "Core",
        "duration": "3–4 months (12–16 weeks)",
        "mode": "Live Online + Hands-on Labs",
        "audience": "Data aspirants, software developers, STEM graduates, career switchers",
        "key_skills": ["Supervised & Unsupervised ML", "Python (Scikit-Learn, NumPy, Pandas)", "Feature Engineering", "Model Evaluation & Hyperparameter Tuning", "Deep Learning Fundamentals (PyTorch/TensorFlow)", "NLP", "MLOps"],
        "project_count": 3,
        "is_current": True,
        "status": "active",
        "certification": "Analytics Avenue Certified AI & ML Professional",
    },
}


class EntityNormalizer:
    """
    Centralized entity normalizer.
    Resolves freeform natural language text to deterministic canonical identifiers.
    """

    @classmethod
    def normalize_program(cls, text: str) -> Optional[str]:
        """
        Extract and normalize program slug from query or metadata string.
        Returns canonical program slug (e.g., 'data_analytics') or None if not detected.
        """
        if not text:
            return None

        clean_text = text.lower().strip()
        clean_no_punct = re.sub(r"[^\w\s\+]", " ", clean_text)
        clean_no_punct = re.sub(r"\s+", " ", clean_no_punct).strip()

        # Direct alias lookup
        if clean_no_punct in _PROGRAM_ALIASES:
            return _PROGRAM_ALIASES[clean_no_punct]

        # Multi-word regex matching (longest match first)
        sorted_aliases = sorted(_PROGRAM_ALIASES.keys(), key=len, reverse=True)
        for alias in sorted_aliases:
            pattern = r"\b" + re.escape(alias) + r"\b"
            if re.search(pattern, clean_no_punct):
                return _PROGRAM_ALIASES[alias]

        return None

    @classmethod
    def normalize_topic(cls, text: str) -> Optional[str]:
        """Normalize technical topic or concept identifier."""
        if not text:
            return None
        clean_text = text.lower().strip()
        clean_no_punct = re.sub(r"[^\w\s]", " ", clean_text)
        clean_no_punct = re.sub(r"\s+", " ", clean_no_punct).strip()

        if clean_no_punct in _TOPIC_ALIASES:
            return _TOPIC_ALIASES[clean_no_punct]

        for alias, canonical in _TOPIC_ALIASES.items():
            if re.search(r"\b" + re.escape(alias) + r"\b", clean_no_punct):
                return canonical

        return None

    @classmethod
    def normalize_location_concept(cls, text: str) -> str:
        """Map location query phrasing to standard location semantic concept."""
        if not text:
            return "general"
        clean = text.lower().strip()
        for alias, concept in _LOCATION_CONCEPT_ALIASES.items():
            if alias in clean:
                return concept
        return "general"

    @classmethod
    def normalize_query_text(cls, text: str) -> str:
        """
        Normalizes shorthand, abbreviations, and common typos in user query text.
        Preserves original text meaning while correcting common spelling variations.
        """
        if not text:
            return ""
        norm = text.strip()
        # Common shorthand and typo normalization
        replacements = [
            (r"\brefferal\b", "referral"),
            (r"\brefferals\b", "referrals"),
            (r"\breferal\b", "referral"),
            (r"\breferals\b", "referrals"),
            (r"\bcarrer\b", "career"),
            (r"\bcarrers\b", "careers"),
            (r"\bcarear\b", "career"),
            (r"\bcirriculum\b", "curriculum"),
            (r"\bcuriculum\b", "curriculum"),
            (r"\bcurriclm\b", "curriculum"),
            (r"\bsylabus\b", "syllabus"),
            (r"\bsyllabs\b", "syllabus"),
            (r"\bcertifcate\b", "certificate"),
            (r"\bcertificate\b", "certificate"),
            (r"\bcertificates\b", "certificates"),
            (r"\bcertif\b", "certificate"),
            (r"\bplcmnt\b", "placement"),
            (r"\bplacemnt\b", "placement"),
            (r"\bguarenteed\b", "guaranteed"),
            (r"\bguarentee\b", "guarantee"),
            (r"\bgarantee\b", "guarantee"),
            (r"\bgaranteed\b", "guaranteed"),
            (r"\bprogrm\b", "program"),
            (r"\bprogrms\b", "programs"),
            (r"\bprgrm\b", "program"),
            (r"\bcorse\b", "course"),
            (r"\bcors\b", "course"),
            (r"\bfeee?\b", "fees"),
            (r"\bfess\b", "fees"),
            (r"\bfee structure\b", "fees structure"),
            (r"\binstitue\b", "institute"),
            (r"\binstitue's\b", "institute's"),
            (r"\bedtechs\b", "edtech"),
            (r"\bduraton\b", "duration"),
            (r"\bgen ai\b", "generative ai"),
            (r"\bgenai\b", "generative ai"),
            (r"\bml\b", "machine learning"),
            (r"\bda\b", "data analytics"),
            (r"\bde\b", "data engineering"),
            (r"\bpowerbi\b", "power bi"),
            (r"\bpbi\b", "power bi"),
        ]
        for pat, rep in replacements:
            norm = re.sub(pat, rep, norm, flags=re.IGNORECASE)
        return norm

    @classmethod
    def extract_entities(cls, text: str) -> Dict[str, List[str]]:
        """
        Extracts canonical program entities, tools, and technical concepts from text.
        """
        if not text:
            return {"programs": [], "topics": [], "all": []}
        
        found_programs: List[str] = []
        found_topics: List[str] = []
        
        prog = cls.normalize_program(text)
        if prog:
            found_programs.append(prog)
            
        topic = cls.normalize_topic(text)
        if topic:
            found_topics.append(topic)

        all_entities = list(dict.fromkeys(found_programs + found_topics))
        return {
            "programs": found_programs,
            "topics": found_topics,
            "all": all_entities
        }

    @classmethod
    def get_canonical_program_info(cls, program_slug: str) -> Optional[Dict[str, Any]]:
        """Retrieve authoritative metadata dictionary for canonical program slug."""
        return CANONICAL_PROGRAMS.get(program_slug)

    @classmethod
    def get_all_canonical_programs(cls) -> List[Dict[str, Any]]:
        """Retrieve all currently active canonical programs."""
        return [p for p in CANONICAL_PROGRAMS.values() if p.get("is_current")]
