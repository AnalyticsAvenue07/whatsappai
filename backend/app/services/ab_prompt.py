"""
ab_prompt.py — A/B Prompt Versioning

Tracks which prompt variant generated each response.
Used for evaluation and experimentation.

When AB_PROMPT_ENABLED=true, picks a variant based on
AB_PROMPT_DISTRIBUTION weights (e.g., {"A": 0.7, "B": 0.2, "C": 0.1}).

All responses are tagged with:
  - prompt_version (e.g., "Avy-v3.0")
  - ab_variant (e.g., "A" | "B" | "C")

This enables offline evaluation: "Which prompt variant produced
better quality scores and higher consultation conversion?"
"""

from __future__ import annotations

import json
import logging
import os
import random
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_AB_ENABLED = os.getenv("AB_PROMPT_ENABLED", "false").lower() == "true"
_AB_DISTRIBUTION_RAW = os.getenv("AB_PROMPT_DISTRIBUTION", '{"A": 1.0}')


def _parse_distribution(raw: str) -> Dict[str, float]:
    try:
        d = json.loads(raw)
        total = sum(d.values())
        return {k: v / total for k, v in d.items()}
    except Exception:
        return {"A": 1.0}


_DISTRIBUTION = _parse_distribution(_AB_DISTRIBUTION_RAW)


def select_variant() -> str:
    """
    Select an A/B variant based on configured weights.
    Returns "A" when A/B testing is disabled.
    """
    if not _AB_ENABLED or len(_DISTRIBUTION) <= 1:
        return "A"

    variants = list(_DISTRIBUTION.keys())
    weights = [_DISTRIBUTION[v] for v in variants]
    return random.choices(variants, weights=weights, k=1)[0]


@dataclass
class PromptRecord:
    """Record of a prompt + response for A/B evaluation."""
    request_id: str
    lead_id: int
    prompt_version: str
    ab_variant: str
    quality_score: float
    validation_passed: bool
    grounding_ratio: float
    hit_type: str
    intent: str
    conversation_stage: str
    word_count: int
    cta_type: str


class ABPromptTracker:
    """
    In-memory A/B prompt experiment tracker.
    Stores recent records for analysis.
    """

    def __init__(self, max_records: int = 1000) -> None:
        self._records: List[PromptRecord] = []
        self._max = max_records
        self._lock = Lock()

    def record(self, r: PromptRecord) -> None:
        with self._lock:
            self._records.append(r)
            if len(self._records) > self._max:
                self._records.pop(0)

    def get_summary(self) -> Dict[str, Any]:
        """Return per-variant aggregate metrics."""
        with self._lock:
            if not self._records:
                return {"message": "No A/B records yet."}

            by_variant: Dict[str, List[PromptRecord]] = {}
            for r in self._records:
                by_variant.setdefault(r.ab_variant, []).append(r)

            result = {}
            for variant, records in by_variant.items():
                n = len(records)
                result[variant] = {
                    "n": n,
                    "avg_quality_score": round(
                        sum(r.quality_score for r in records) / n, 4
                    ),
                    "validation_pass_rate": round(
                        sum(1 for r in records if r.validation_passed) / n, 4
                    ),
                    "avg_grounding_ratio": round(
                        sum(r.grounding_ratio for r in records) / n, 4
                    ),
                    "avg_word_count": round(
                        sum(r.word_count for r in records) / n, 1
                    ),
                    "prompt_version": records[-1].prompt_version if records else "",
                }
            return result

    def get_recent(self, n: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                {
                    "request_id": r.request_id,
                    "variant": r.ab_variant,
                    "prompt_version": r.prompt_version,
                    "quality_score": r.quality_score,
                    "grounding_ratio": r.grounding_ratio,
                    "hit_type": r.hit_type,
                    "intent": r.intent,
                    "stage": r.conversation_stage,
                    "cta_type": r.cta_type,
                }
                for r in list(reversed(self._records))[:n]
            ]


_tracker = ABPromptTracker()


def get_ab_tracker() -> ABPromptTracker:
    return _tracker
