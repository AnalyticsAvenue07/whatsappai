import logging
import re
import os
import hashlib
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from app.knowledge.metadata import ChunkMetadata
from app.knowledge.entity_normalizer import EntityNormalizer

logger = logging.getLogger(__name__)


class SemanticChunker:
    """
    Splits parsed documents into semantic chunks with rich metadata tagging
    and contextual semantic headers for embedding enrichment.
    """

    TOPIC_CONFIGS = {
        "python": {
            "patterns": [r"\bpython\b", r"\bpip\b", r"\bdict\b", r"\blist comprehension\b"],
            "keywords": ["python", "programming", "coding", "syntax", "oop", "basics"],
            "technologies": ["Python"],
            "course_module": "module_1_python",
            "difficulty": "beginner"
        },
        "sql": {
            "patterns": [r"\bsql\b", r"\bmysql\b", r"\bjoin\b", r"\bselect\b", r"\bqueries\b", r"\bquerying\b"],
            "keywords": ["sql", "database", "query", "rdbms", "tables", "indexing"],
            "technologies": ["SQL", "MySQL"],
            "course_module": "module_2_sql",
            "difficulty": "beginner"
        },
        "power_bi": {
            "patterns": [r"\bpower bi\b", r"\bpowerbi\b", r"\bdax\b", r"\bpower query\b"],
            "keywords": ["power bi", "dax", "power query", "dashboards", "business intelligence"],
            "technologies": ["Power BI", "DAX"],
            "course_module": "module_3_power_bi",
            "difficulty": "beginner"
        },
        "spark": {
            "patterns": [r"\bspark\b", r"\bpyspark\b", r"\bapache spark\b"],
            "keywords": ["spark", "pyspark", "distributed computing", "big data", "rdd"],
            "technologies": ["Spark", "PySpark"],
            "course_module": "module_3_data_engineering",
            "difficulty": "intermediate"
        },
        "databricks": {
            "patterns": [r"\bdatabricks\b"],
            "keywords": ["databricks", "lakehouse", "delta lake", "spark workspace"],
            "technologies": ["Databricks", "Spark"],
            "course_module": "module_3_data_engineering",
            "difficulty": "intermediate"
        },
        "machine_learning": {
            "patterns": [r"\bmachine learning\b", r"\bml\b", r"\bscikit-learn\b", r"\bclassification\b", r"\bregression\b"],
            "keywords": ["machine learning", "ml", "algorithms", "scikit-learn", "supervised", "unsupervised"],
            "technologies": ["Machine Learning", "Scikit-Learn"],
            "course_module": "module_4_machine_learning",
            "difficulty": "intermediate"
        },
        "deep_learning": {
            "patterns": [r"\bdeep learning\b", r"\bdl\b", r"\bpytorch\b", r"\btensorflow\b", r"\bneural network\b"],
            "keywords": ["deep learning", "dl", "neural networks", "backpropagation", "weights"],
            "technologies": ["Deep Learning", "PyTorch", "TensorFlow"],
            "course_module": "module_4_machine_learning",
            "difficulty": "advanced"
        },
        "generative_ai": {
            "patterns": [r"\bgenerative ai\b", r"\bgenai\b", r"\bgen ai\b", r"\bllm\b", r"\bgpt\b", r"\btransformer\b", r"\bfine-tuning\b"],
            "keywords": ["generative ai", "genai", "llm", "gpt", "transformers", "fine-tuning", "rag"],
            "technologies": ["Generative AI", "LLMs", "Transformers"],
            "course_module": "module_5_generative_ai",
            "difficulty": "advanced"
        },
        "prompt_engineering": {
            "patterns": [r"\bprompt engineering\b", r"\bprompts\b", r"\bsystem prompt\b"],
            "keywords": ["prompt engineering", "few-shot", "zero-shot", "prompting"],
            "technologies": ["Generative AI"],
            "course_module": "module_5_generative_ai",
            "difficulty": "intermediate"
        },
        "langchain": {
            "patterns": [r"\blangchain\b"],
            "keywords": ["langchain", "chains", "agents", "memory", "prompts"],
            "technologies": ["LangChain", "Python"],
            "course_module": "module_5_generative_ai",
            "difficulty": "intermediate"
        },
        "langgraph": {
            "patterns": [r"\blanggraph\b"],
            "keywords": ["langgraph", "graphs", "nodes", "edges", "stateful agents"],
            "technologies": ["LangGraph", "LangChain", "Python"],
            "course_module": "module_5_generative_ai",
            "difficulty": "advanced"
        },
        "vector_databases": {
            "patterns": [r"\bvector database\b", r"\bvector stores?\b", r"\bfaiss\b", r"\bchroma\b"],
            "keywords": ["vector database", "vector store", "embeddings", "similarity search", "chroma", "faiss"],
            "technologies": ["FAISS", "Chroma"],
            "course_module": "module_5_generative_ai",
            "difficulty": "intermediate"
        },
        "rag": {
            "patterns": [r"\brag\b", r"\bretrieval-augmented generation\b", r"\bretrieval augmented generation\b"],
            "keywords": ["rag", "retrieval-augmented generation", "document retrieval", "grounded answers"],
            "technologies": ["RAG", "Vector Databases"],
            "course_module": "module_5_generative_ai",
            "difficulty": "intermediate"
        },
        "projects": {
            "patterns": [r"\bprojects?\b", r"\bcapstone\b", r"\bportfolio\b", r"\bindustrial poc\b"],
            "keywords": ["projects", "resume", "portfolio", "github", "capstone", "industry", "deployment", "real world"],
            "technologies": ["Python", "SQL", "Power BI"],
            "course_module": "projects",
            "difficulty": "intermediate"
        },
        "location": {
            "patterns": [r"\blocation\b", r"\baddress\b", r"\bheadquarters\b", r"\bchennai\b", r"\bmeetup\b"],
            "keywords": ["location", "address", "chennai", "registered office", "headquarters", "meetup"],
            "technologies": [],
            "course_module": "company_info",
            "difficulty": "general"
        },
        "fees": {
            "patterns": [r"\bfee[s]?\b", r"\bcost\b", r"\bemi\b", r"\bpayment\b", r"\bscholarship\b"],
            "keywords": ["fees", "cost", "emi", "scholarship", "pricing", "installments"],
            "technologies": [],
            "course_module": "admissions",
            "difficulty": "general"
        }
    }

    def __init__(self, chunk_size: int = 500, chunk_overlap: int = 50) -> None:
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    @staticmethod
    def build_contextual_header(program: str, content_type: str, topic: str, heading: str = "") -> str:
        """
        Builds a compact semantic header prepended to the chunk embedding text
        to ensure dense vectors capture structural context without polluting customer display.
        """
        parts = []
        if program and program != "all":
            parts.append(f"Program: {program.replace('_', ' ').title()}")
        if content_type:
            parts.append(f"Content-Type: {content_type.replace('_', ' ').title()}")
        if topic and topic != "general":
            parts.append(f"Topic: {topic.replace('_', ' ').title()}")
        if heading:
            parts.append(f"Section: {heading.strip()}")
        return " | ".join(parts) if parts else ""

    @staticmethod
    def _split_into_semantic_chunks(text: str, max_words: int = 180, overlap_words: int = 25) -> List[str]:
        """
        Splits text into semantic chunks on natural sentence boundaries with ~10-15% overlap.
        Preserves atomic FAQ Q&A pairs and avoids arbitrary token/character cuts.
        """
        text = text.strip()
        words = text.split()
        if len(words) <= max_words:
            return [text]

        # Check if text is a structured FAQ Q&A pair (keep atomic)
        if text.startswith("Topic / Inquiry:") or text.startswith("Question:"):
            return [text]

        # Split on sentence terminals or newlines
        sentence_candidates = re.split(r"(?<=[.!?])\s+|\n+", text)
        sentences = [s.strip() for s in sentence_candidates if s.strip()]

        if not sentences:
            return [text]

        chunks = []
        current_chunk_sentences = []
        current_word_count = 0

        for sentence in sentences:
            s_words = len(sentence.split())
            if current_word_count + s_words > max_words and current_chunk_sentences:
                chunk_str = " ".join(current_chunk_sentences).strip()
                if chunk_str:
                    chunks.append(chunk_str)
                # Keep overlap sentences from the end of current_chunk_sentences
                overlap_sentences = []
                overlap_count = 0
                for prev_s in reversed(current_chunk_sentences):
                    prev_s_words = len(prev_s.split())
                    if overlap_count + prev_s_words <= overlap_words:
                        overlap_sentences.insert(0, prev_s)
                        overlap_count += prev_s_words
                    else:
                        break
                current_chunk_sentences = overlap_sentences + [sentence]
                current_word_count = sum(len(s.split()) for s in current_chunk_sentences)
            else:
                current_chunk_sentences.append(sentence)
                current_word_count += s_words

        if current_chunk_sentences:
            final_chunk_str = " ".join(current_chunk_sentences).strip()
            if final_chunk_str and (not chunks or final_chunk_str != chunks[-1]):
                chunks.append(final_chunk_str)

        return chunks if chunks else [text]

    @classmethod
    def chunk_document(
        cls,
        doc_structure: List[Dict[str, Any]],
        collection: str = "curriculum",
        file_path: Optional[str] = None,
        *args,
        **kwargs
    ) -> List[Dict[str, Any]]:
        chunks = []

        for item in doc_structure:
            text = item.get("text", "").strip()
            if not text:
                continue

            # Strip duplicate testimonial carousels and raw html noise
            if "voices that reflect our work" in text.lower() and text.lower().count("testimonial") > 2:
                continue

            page = item.get("page", 1)
            chapter = item.get("chapter")
            heading = item.get("heading")
            subheading = item.get("subheading")
            topic = item.get("topic")
            intent = item.get("intent")
            c_type = item.get("type", "info")
            course = item.get("course")
            source_file = item.get("source_file", f"{collection}_doc.pdf")
            meta_dict = item.get("metadata", {})

            # Clean raw text and split into natural semantic blocks
            is_faq = (
                meta_dict.get("type") == "faq" or
                c_type == "faq" or
                text.startswith("Topic / Inquiry:") or
                text.startswith("Question:")
            )

            if is_faq:
                raw_paragraphs = [text]
            else:
                # Split multi-paragraph text and bound chunk sizes with overlap
                raw_paragraphs = cls._split_into_semantic_chunks(text, max_words=180, overlap_words=25)

            for p_idx, p_trimmed in enumerate(raw_paragraphs):
                p_lower = p_trimmed.lower()

                # Infer topic
                matched_topics = []
                for t_name, t_conf in SemanticChunker.TOPIC_CONFIGS.items():
                    for pat in t_conf["patterns"]:
                        if re.search(pat, p_lower):
                            matched_topics.append(t_name)
                            break

                main_topic = matched_topics[0] if matched_topics else (meta_dict.get("topic") or topic or "general")
                cfg = SemanticChunker.TOPIC_CONFIGS.get(main_topic, {
                    "keywords": [],
                    "technologies": [],
                    "course_module": None,
                    "difficulty": "general"
                })

                # Determine program and content type
                detected_prog = EntityNormalizer.normalize_program(p_trimmed) or meta_dict.get("program", "all")
                prog_slug = EntityNormalizer.normalize_program(detected_prog) or detected_prog

                detected_content_type = meta_dict.get("content_type", "curriculum")
                if "project" in p_lower or "capstone" in p_lower:
                    detected_content_type = "project"
                elif "fee" in p_lower or "emi" in p_lower or "cost" in p_lower:
                    detected_content_type = "fees"
                elif "location" in p_lower or "address" in p_lower or "nungambakkam" in p_lower:
                    detected_content_type = "location"
                elif "core concept" in p_lower or "sql" in p_lower or "python" in p_lower:
                    detected_content_type = "technical"

                # Authority
                authority = meta_dict.get("source_authority", 70)
                if "vs_major" in source_file.lower():
                    authority = 95
                elif "website" in source_file.lower():
                    authority = 80
                elif "brochure" in source_file.lower():
                    authority = 70
                elif "faq" in source_file.lower():
                    authority = meta_dict.get("source_authority", 70)

                contextual_header = cls.build_contextual_header(
                    program=prog_slug,
                    content_type=detected_content_type,
                    topic=main_topic,
                    heading=heading or chapter or ""
                )

                chunk_hash = hashlib.md5(f"{source_file}_{page}_{p_idx}_{p_trimmed[:50]}".encode("utf-8")).hexdigest()

                chunk_meta = ChunkMetadata(
                    collection=collection,
                    topic=meta_dict.get("topic", main_topic),
                    intent=meta_dict.get("intent_path", intent),
                    document=os.path.basename(source_file),
                    source_file=source_file,
                    course=course,
                    type=c_type,
                    version="7.2.0-retrieval-remediated",
                    knowledge_version="7.2.0-retrieval-remediated",
                    source_authority=authority,
                    source_date="2026-01-01",
                    source_version="2026.1",
                    program=detected_prog,
                    program_slug=prog_slug,
                    content_type=detected_content_type,
                    entity_id=meta_dict.get("faq_id") or f"chunk_{chunk_hash[:8]}",
                    contextual_header=contextual_header,
                    chapter=chapter,
                    heading=heading,
                    subheading=subheading,
                    page=page,
                    subcategory=main_topic,
                    keywords=list(cfg.get("keywords", [])),
                    technologies=list(cfg.get("technologies", [])),
                    difficulty=cfg.get("difficulty", "general"),
                    course_module=cfg.get("course_module"),
                    chunk_id=chunk_hash,
                    created_time=datetime.now(timezone.utc).isoformat(),
                    updated_time=datetime.now(timezone.utc).isoformat()
                )

                # Embedding text combines contextual header with trimmed body
                embed_text = f"{contextual_header}\n{p_trimmed}" if contextual_header else p_trimmed

                chunks.append({
                    "text": p_trimmed,
                    "embed_text": embed_text,
                    "metadata": chunk_meta.to_dict()
                })

        return chunks
