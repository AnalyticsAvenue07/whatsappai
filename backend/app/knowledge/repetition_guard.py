"""
repetition_guard.py — Semantic & Structural Response Repetition Guard

Tracks recent turn response fingerprints and prevents dumping identical multi-bullet lists
across distinct user questions while permitting legitimate factual repeats.
"""

import re
import hashlib
import logging
from typing import List, Dict, Any, Optional

logger = logging.getLogger(__name__)


class RepetitionGuard:
    """Detects and prevents unintentional repetitive list dumps across turns."""

    @staticmethod
    def _compute_fingerprint(text: str) -> str:
        # Strip greetings, punctuation, whitespace
        cleaned = re.sub(r"[^\w\s]", "", text.lower())
        tokens = sorted(list(set(cleaned.split())))
        normalized = " ".join(tokens)
        return hashlib.md5(normalized.encode()).hexdigest()

    @classmethod
    def check_repetition(
        cls,
        candidate_response: str,
        recent_assistant_responses: List[str],
        current_answer_type: str = "DETAIL",
        is_same_query: bool = False
    ) -> bool:
        """
        Returns True if candidate_response is an unwanted duplicate.
        """
        if is_same_query:
            return False  # Legitimate repeat for repeated question

        if len(candidate_response.split()) < 15:
            return False  # Short concise answers (e.g. "6 projects.") don't trigger repetition block

        cand_fp = cls._compute_fingerprint(candidate_response)

        for prev in recent_assistant_responses[-3:]:
            if len(prev.split()) >= 15:
                prev_fp = cls._compute_fingerprint(prev)
                if cand_fp == prev_fp:
                    logger.warning("REPETITION_GUARD_TRIGGERED | Identical long response detected across different questions")
                    return True

        return False
