"""
query_rewriter.py — Standalone Query Rewriting & Normalization Layer

Rewrites conversational user queries into standalone search queries based on conversation history,
applies domain-specific query normalization, spelling correction, and semantic expansion.
Enforces deterministic normalization for simple factual queries and prevents entity injection.
"""

import logging
import re
from typing import Dict, List, Optional
from app.config import settings
from app.knowledge.semantic_query_understanding import SemanticQueryUnderstanding

logger = logging.getLogger(__name__)


class QueryRewriter:
    """
    Rewrites user queries into standalone search queries based on the conversation history,
    and applies domain-specific query normalization, spelling correction, and semantic expansion.
    """

    # Common domain-specific typos and spelling normalization mappings
    SPELL_MAP = {
        "refferal": "referral",
        "refferals": "referrals",
        "referal": "referral",
        "referals": "referrals",
        "carrer": "career",
        "carrers": "careers",
        "carear": "career",
        "analitcs": "analytics",
        "analitics": "analytics",
        "enginering": "engineering",
        "enginnering": "engineering",
        "cours": "course",
        "coarse": "course",
        "fees": "fee",
        "fess": "fee",
        "salaris": "salary",
        "salari": "salary",
        "placement": "placement",
        "placements": "placement",
        "counsellor": "consultant",
        "counselor": "consultant",
        "discounts": "discount",
        "syllabus": "syllabus",
        "syllabs": "syllabus",
        "certif": "certificate",
        "certifcate": "certificate",
        "certificate": "certificate",
        "certifications": "certifications",
        "prgrm": "program",
        "progrm": "program",
        "cirriculum": "curriculum",
        "curiculum": "curriculum",
        "curriclm": "curriculum",
        "guarenteed": "guaranteed",
        "guarentee": "guarantee",
        "garantee": "guarantee",
        "garanteed": "guaranteed",
        "syabllus": "syllabus",
        "syllubus": "syllabus",
        "consulation": "consultation",
        "transistion": "transition",
        "durashun": "duration",
        "genai": "generative ai",
    }

    def __init__(self) -> None:
        pass

    @classmethod
    def sanitize_llm_query(cls, raw_output: str, original_query: str) -> str:
        """
        Sanitizes internal LLM query rewrite output.
        Strips <think> tags, thought blocks, analysis preambles, and scaffolding.
        Ensures NO internal reasoning ever leaks into retrieval engines (FAISS/BM25).
        """
        if not raw_output or not isinstance(raw_output, str):
            return original_query

        # 1. Strip think/thought tags and code blocks
        cleaned = re.sub(r"(?is)<\s*/?\s*think\b[^>]*>.*?</think>", "", raw_output)
        cleaned = re.sub(r"(?is)<\s*/?\s*thought\b[^>]*>.*?</thought>", "", cleaned)
        cleaned = re.sub(r"(?is)```.*?```", "", cleaned)

        # 2. Strip common prompt / analysis prefixes
        prefixes_to_strip = [
            r"^(standalone\s+query|search\s+query|rewritten\s+query|query|output)\s*:\s*",
            r"^(here\s+is\s+the\s+rewritten\s+query|here\s+is\s+the\s+standalone\s+query)\s*:\s*",
        ]
        for p in prefixes_to_strip:
            cleaned = re.sub(p, "", cleaned, flags=re.IGNORECASE).strip()

        # 3. Strip surrounding quotes and whitespace
        cleaned = re.sub(r'^["\'`]+|["\'`]+$', '', cleaned).strip()

        # 4. Check for reasoning leak signatures
        leak_indicators = ["analysis:", "reasoning:", "user asked", "the user is", "assistant:", "user:"]
        if any(ind in cleaned.lower() for ind in leak_indicators) or len(cleaned) > 200 or not cleaned:
            logger.warning(f"QueryRewriter | rejected unsafe/malformed LLM output | raw={raw_output[:80]!r} | falling back to original")
            return original_query

        return cleaned

    def preprocess_and_expand(self, query: str) -> str:
        """
        Applies deterministic preprocessing and domain-specific semantic expansion.
        """
        norm = self.preprocess_and_normalize(query)
        expanded = SemanticQueryUnderstanding.expand_synonyms(norm)
        return expanded

    def preprocess_and_normalize(self, query: str) -> str:
        """
        Applies deterministic preprocessing: normalizes whitespace/casing/punctuation,
        and corrects common spelling typos while preserving all entities.
        """
        # 1. Punctuation & Whitespace normalization
        cleaned = re.sub(r"[^\w\s\-\.\/]", " ", query)
        cleaned = re.sub(r"\bgen\s*ai\b", "generative ai", cleaned, flags=re.I)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()

        # 2. Spelling correction (token by token)
        words = cleaned.split()
        corrected_words = []
        for word in words:
            word_lower = word.lower()
            if word_lower in self.SPELL_MAP:
                corrected_words.append(self.SPELL_MAP[word_lower])
            else:
                corrected_words.append(word)

        return " ".join(corrected_words)

    def rewrite(
        self,
        query: str,
        history: List[Dict[str, str]],
        intent_path: str = "",
        active_topic: str = "",
    ) -> str:
        """
        Rewrites a query if it is short or contextual, then applies normalization
        and semantic query understanding.
        Preserves original query words — never injects unverified factual entities.
        """
        query_clean = query.strip()
        words = query_clean.split()
        needs_rewriting = len(words) < 5

        # Disable LLM query rewriting from the default path (Requirement 8)
        # Prefer normalized query, deterministic semantic expansion, and hybrid retrieval
        skip_llm = not getattr(settings, "ENABLE_LLM_QUERY_REWRITER", False) or (
            not needs_rewriting
            or not history
            or intent_path in ("SUPPORT.location", "SUPPORT.company", "SUPPORT.identity", "SUPPORT.greeting", "SUPPORT.acknowledgement", "GREETING", "IDENTITY", "TECHNICAL.sql", "TECHNICAL.python", "TECHNICAL.power_bi")
            or any(kw in query_clean.lower() for kw in [
                "who is", "who are", "who am i", "introduce yourself", "tell me about yourself",
                "what company", "what do you do", "where", "location", "address", "fees",
                "cost", "duration", "syllabus", "curriculum", "sql", "python", "power bi", "virat kohli"
            ])
        )

        rewritten = query_clean

        # Deterministic resolution for short follow-up affirmations & elliptical questions
        q_norm_lower = query_clean.lower()
        if q_norm_lower in ("yes", "sure", "okay", "yep", "yeah", "tell me more", "go ahead", "proceed", "yes please"):
            if active_topic:
                clean_topic = active_topic.replace("_", " ").replace("curriculum phase 2", "Phase 2 Machine Learning curriculum").replace("curriculum phase 3", "Phase 3 Generative AI curriculum").replace("phase 2 ml", "Phase 2 Machine Learning curriculum").replace("phase 3 genai", "Phase 3 Generative AI curriculum")
                rewritten = f"Tell me about {clean_topic}"
            elif history:
                last_asst = next((h["content"] for h in reversed(history) if h.get("role") == "assistant"), "")
                if "Phase 2" in last_asst or "Machine Learning" in last_asst:
                    rewritten = "What is covered in Phase 2 Machine Learning curriculum and projects?"
                elif "Phase 3" in last_asst or "Generative AI" in last_asst:
                    rewritten = "What is covered in Phase 3 Generative AI curriculum and projects?"
                elif "program" in last_asst.lower() or "curriculum" in last_asst.lower():
                    rewritten = "Explain the complete curriculum and projects"

        if not skip_llm and rewritten == query_clean:
            history_str = ""
            for turn in history[-4:]:
                role = "User" if turn["role"] == "user" else "Assistant"
                history_str += f"{role}: {turn['content']}\n"

            prompt = f"""You are a search query rewriter. Rewrite the latest user question into a clear standalone search query for semantic retrieval. Use conversation history to resolve pronouns. PRESERVE all original keywords and meaning — do NOT replace with generic labels or invent facts.

Conversation History:
{history_str}
Latest Question: {query}

Output ONLY the final standalone query. Do not include notes, reasoning, or markdown.
Standalone Query:"""

            try:
                from app.services.ai_service import call_gpt_oss_sync
                logger.info(f"Rewriting query: '{query}' using history...")
                completion = call_gpt_oss_sync(
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.0,
                    max_tokens=60,
                    reasoning_effort="low"
                )

                res = completion.choices[0].message.content or ""
                res = re.sub(r"(?is)<\s*/?\s*think\b[^>]*>.*?</think>", "", res).strip()
                sanitized = self.sanitize_llm_query(res, query_clean)
                logger.info(f"Rewritten query sanitized output: '{sanitized}'")
                if sanitized and not re.search(r"(courses_list|send_curriculum|faq_hit)", sanitized, re.I):
                    rewritten = sanitized
            except Exception as e:
                logger.error(f"Error in query rewriter: {e}")
        else:
            logger.debug("QueryRewriter | skip LLM rewrite (skip_llm=True)")

        # Semantic Equivalence Guard (Bug 6):
        # If user question had substantive content (4+ words), verify rewritten preserves original subject/meaning.
        if len(query_clean.split()) >= 4 and rewritten != query_clean:
            orig_content = set(re.findall(r"\b[a-z0-9_-]{3,}\b", query_clean.lower())) - {"what", "how", "why", "when", "where", "which", "can", "will", "does", "about", "tell", "explain"}
            rewritten_content = set(re.findall(r"\b[a-z0-9_-]{3,}\b", rewritten.lower()))
            if orig_content and not (orig_content & rewritten_content):
                logger.warning(
                    f"QueryRewriter | semantic drift detected | original={query_clean!r} | "
                    f"rewritten={rewritten!r} | reverting to original"
                )
                rewritten = query_clean

        # Normalization
        normalized = self.preprocess_and_normalize(rewritten)

        # Semantic query understanding (intent-aware expansion)
        if getattr(settings, "ENABLE_SEMANTIC_QUERY_UNDERSTANDING", True):
            enhanced = SemanticQueryUnderstanding.enhance(
                normalized,
                intent_path=intent_path,
                active_topic=active_topic,
            )
        else:
            enhanced = normalized

        logger.info(
            f"QueryRewriter | original={query_clean!r} | rewritten={rewritten!r} | "
            f"final={enhanced!r} | intent={intent_path}"
        )
        return enhanced
