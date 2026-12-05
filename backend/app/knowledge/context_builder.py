import logging
import re
from typing import List, Dict, Any, Tuple
import hashlib

logger = logging.getLogger(__name__)

import os
import hashlib
from typing import Set, Optional

KNOWN_SECTION_HEADINGS = [
    "Learning & Curriculum",
    "Real-World Industry Use Cases",
    "Projects & Portfolio",
    "Mentorship",
    "Career Transition",
    "Student & Fresher Questions",
    "Placement & Career Support",
    "Salary & Career Growth",
    "Classes & Learning Experience",
    "Consultation & Data Prescription",
    "Fees & Enrollment",
    "Overview & Core Principles",
    "Industry Applications",
    "Practical Capstones & Tools",
]


def strip_chunk_headings(text: str, extra_headings: Optional[Set[str]] = None) -> str:
    """
    Strips raw section headings and dangling document headers from chunk text
    at context-build time without modifying embeddings or re-indexing (Fix 4).
    Guards legitimate sentence endings (e.g. 'Duration is 6 Months.') by restricting
    matches to known section headings and exact heading lines.
    """
    if not text:
        return ""

    headings = set(KNOWN_SECTION_HEADINGS)
    if extra_headings:
        headings.update(h.strip() for h in extra_headings if h and isinstance(h, str))

    cleaned = text
    # 1. Strip trailing dangling numbered section headers (e.g. '. 4. Real-World Industry Use Cases')
    for h in headings:
        pattern = r'(?:(?<=\.)\s*|\n\s*)\d+\.\s*' + re.escape(h) + r'\s*$'
        cleaned = re.sub(pattern, '', cleaned, flags=re.IGNORECASE)

    # 2. Strip standalone heading lines within chunk text (e.g. '### 4. Real-World Industry Use Cases')
    lines = cleaned.split('\n')
    kept_lines = []
    for line in lines:
        stripped = line.strip()
        is_heading_line = False
        for h in headings:
            if re.match(r'^(#+\s*|\d+\.\s*)?' + re.escape(h) + r'\s*$', stripped, re.IGNORECASE):
                is_heading_line = True
                break
        if not is_heading_line:
            kept_lines.append(line)

    return '\n'.join(kept_lines).strip()


class ContextBuilder:
    """
    Cleans, de-duplicates, and compresses retrieved context chunks into a structured string.
    Organizes and groups chunks by source document to save token budget and improve formatting.
    Guarantees that empty context is never returned if any valid candidates exist.

    DESIGN PRINCIPLE — Complementary Chunk Preservation:
    Multiple chunks often contain complementary information (e.g., project list + curriculum
    overview). The builder must preserve ALL relevant chunks up to max_words. A strict
    first-come-first-served budget caused earlier versions to discard complementary chunks.
    The fixed implementation uses proportional budget distribution with a min_chunks floor.
    """

    @staticmethod
    def strip_metadata_headers(context_string: str) -> str:
        """Strips all internal bracket metadata [Source: ... | Collection: ... | Relevance: ...] from context."""
        if not context_string:
            return ""
        clean = re.sub(r"\[Source:.*?(?:\]|\n)", "", context_string, flags=re.DOTALL)
        clean = re.sub(r"\[Collection:.*?(?:\]|\n)", "", clean, flags=re.DOTALL)
        clean = re.sub(r"\[Relevance:.*?(?:\]|\n)", "", clean, flags=re.DOTALL)
        clean = re.sub(r"---", "", clean)
        return clean.strip()

    @staticmethod
    def is_near_duplicate(text1: str, text2: str) -> bool:
        """Computes Jaccard word-overlap similarity to detect near-duplicates."""
        import re
        t1 = re.sub(r"[^\w\s]", "", text1.lower())
        t2 = re.sub(r"[^\w\s]", "", text2.lower())
        words1 = set(t1.split())
        words2 = set(t2.split())
        if not words1 or not words2:
            return False
        jaccard = len(words1.intersection(words2)) / len(words1.union(words2))
        return jaccard > 0.85

    @staticmethod
    def build_context(
        chunks_with_scores: List[Tuple[Dict[str, Any], float]],
        max_words: int = 450,
        min_score: float = 0.505,
        min_chunks: int = 1,
    ) -> Tuple[str, List[Dict[str, Any]], int]:
        """
        Compresses and structures retrieved context chunks adaptively.
        Preserves selected relevant chunks without forcing arbitrary chunk quotas.

        Returns:
            context_string: The structured text context block
            filtered_chunks: Chunks that passed the filters
            word_count: Total word count of the context
        """
        if not chunks_with_scores:
            return "", [], 0

        # 1. Filter out low score chunks using empirically calibrated threshold (Fix 3 / H3)
        valid_chunks = [item for item in chunks_with_scores if item[1] >= min_score]

        # Fix 3: Reject ungrounded context if all candidates fail relevance threshold
        # NEVER force top-1 chunk as fallback when evidence is below threshold!
        if not valid_chunks:
            logger.warning(
                f"CONTEXT_BUILDER | all chunks below threshold ({min_score}) and rejected | "
                f"candidates={len(chunks_with_scores)}"
            )
            return "", [], 0

        # 2. Clean heading lines and de-duplicate identical & near-duplicate chunks
        deduped = []
        for orig_chunk, score in valid_chunks:
            chunk = dict(orig_chunk)
            meta = chunk.get("metadata", {})
            extra = {meta.get("heading"), meta.get("section"), meta.get("title")} - {None, ""}
            cleaned_text = strip_chunk_headings(chunk.get("text", ""), extra_headings=extra)
            chunk["text"] = cleaned_text
            text = cleaned_text.strip()
            if not text:
                continue
            is_dupe = False
            for existing_chunk, _ in deduped:
                if ContextBuilder.is_near_duplicate(text, existing_chunk.get("text", "")):
                    is_dupe = True
                    break
            if not is_dupe:
                deduped.append((chunk, score))

        if not deduped:
            return "", [], 0

        # 3. Adaptive budget distribution
        n_chunks = max(1, len(deduped))
        per_chunk_budget = max(120, max_words // n_chunks)

        final_chunks_with_scores = []
        current_word_count = 0

        for chunk, score in deduped:
            text = chunk["text"].strip()
            collection = chunk.get("metadata", {}).get("collection", "K")
            doc = chunk.get("metadata", {}).get("document", "Doc")
            doc_base = os.path.basename(doc)

            block_header = f"[Source: {doc_base} | Collection: {collection} | Relevance: {score:.2f}]"
            block_words = len(text.split())

            if block_words <= per_chunk_budget:
                final_chunks_with_scores.append((chunk, score))
                current_word_count += len((f"{block_header}\n{text}\n").split())
            else:
                truncated = _sentence_aware_truncate(text, per_chunk_budget)
                truncated_chunk = dict(chunk)
                truncated_chunk["text"] = truncated
                final_chunks_with_scores.append((truncated_chunk, score))
                current_word_count += len((f"{block_header}\n{truncated}\n").split())

            if current_word_count >= max_words:
                break

        # 4. Build final context string with clean factual reference headers
        formatted_parts = []
        for idx, (chunk, score) in enumerate(final_chunks_with_scores):
            eid = f"E{idx + 1}"
            doc = chunk.get("metadata", {}).get("document", "Doc")
            topic = chunk.get("metadata", {}).get("topic", "general")
            doc_base = os.path.basename(doc)
            chunk.setdefault("metadata", {})["evidence_id"] = eid
            header = f"--- Verified Reference: {doc_base} ({topic}) ---"
            formatted_parts.append(f"{header}\n{chunk['text']}")

        context_string = "\n\n".join(formatted_parts).strip()
        final_chunks = [item[0] for item in final_chunks_with_scores]

        logger.info(
            f"CONTEXT_BUILT | "
            f"in={len(chunks_with_scores)} | valid={len(deduped)} | out={len(final_chunks)} | "
            f"words={current_word_count} | budget={max_words} | characters={len(context_string)}"
        )

        return context_string, final_chunks, current_word_count


def _sentence_aware_truncate(text: str, max_words: int) -> str:
    """Truncate at sentence boundary, not mid-word or mid-sentence."""
    words = text.split()
    if len(words) <= max_words:
        return text

    # Try to cut at the last sentence ending before max_words
    candidate = " ".join(words[:max_words])
    # Find last sentence terminator
    last_end = max(
        candidate.rfind("."),
        candidate.rfind("!"),
        candidate.rfind("?"),
    )
    if last_end > max_words * 0.5:  # Cut at sentence boundary if it's not too early
        return candidate[:last_end + 1] + "..."
    return candidate + "..."

