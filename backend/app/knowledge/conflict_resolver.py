import logging
import re
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple
from datetime import datetime

logger = logging.getLogger(__name__)

# Protected Critical Fact Types
CRITICAL_FACT_TYPES = {
    "fees",
    "fee_amount",
    "discount",
    "duration",
    "current_programs",
    "course_status",
    "placement_support",
    "placement_guarantee",
    "headquarters_location",
    "certification",
    "admission_prerequisites"
}


@dataclass
class FactAssertion:
    fact_type: str
    entity: str
    value: Any
    source: str
    authority: int
    effective_date: str
    version: str = "2026.1"
    conflict_group: Optional[str] = None
    is_current: bool = True
    approved: bool = True
    raw_text: str = ""

    def get_sort_key(self) -> Tuple[int, str]:
        """Sort by authority descending, then effective_date descending."""
        return (self.authority, self.effective_date)


class ConflictResolver:
    """
    Explicit contradiction and conflict resolution engine.
    Ensures that when multiple sources make competing assertions about critical business facts
    (duration, fees, location, placement, active courses), the system deterministically resolves
    the conflict in favor of current, authoritative sources rather than similarity-based confusion.
    """

    # Canonical Gold Standard Facts (Tier 1 Authority: 100)
    CANONICAL_GOLD_FACTS: Dict[str, Dict[str, Any]] = {
        "company_location": {
            "fact_type": "headquarters_location",
            "entity": "analytics_avenue",
            "value": "Chennai, Tamil Nadu, India",
            "forbidden_contradictions": ["bengaluru", "bangalore", "mumbai", "hyderabad", "delhi"],
            "authority": 100,
            "effective_date": "2026-01-01",
            "version": "2026.1",
            "conflict_group": "org_location"
        },
        "placement_policy": {
            "fact_type": "placement_support",
            "entity": "analytics_avenue",
            "value": "Dedicated placement assistance, resume reviews, 1-on-1 mock interviews, and hiring partner connections. 100% job guarantee is NEVER offered.",
            "forbidden_contradictions": ["100% placement guarantee", "guaranteed job", "money back if not placed"],
            "authority": 100,
            "effective_date": "2026-01-01",
            "version": "2026.1",
            "conflict_group": "placement"
        },
        "program_catalog": {
            "fact_type": "current_programs",
            "entity": "analytics_avenue",
            "value": ["Data Analytics", "Data Engineering", "Generative AI", "Machine Learning"],
            "authority": 100,
            "effective_date": "2026-01-01",
            "version": "2026.1",
            "conflict_group": "course_offerings"
        }
    }

    @classmethod
    def resolve_facts(cls, assertions: List[FactAssertion]) -> List[FactAssertion]:
        """
        Groups assertions by (fact_type, entity) or conflict_group and selects the authoritative winner.
        """
        if not assertions:
            return []

        groups: Dict[str, List[FactAssertion]] = {}
        for assertion in assertions:
            if not assertion.is_current or not assertion.approved:
                continue
            key = assertion.conflict_group or f"{assertion.fact_type}:{assertion.entity}"
            groups.setdefault(key, []).append(assertion)

        resolved: List[FactAssertion] = []
        for group_key, group_assertions in groups.items():
            # Sort: highest authority first, then newest effective_date first
            sorted_group = sorted(
                group_assertions,
                key=lambda a: (a.authority, a.effective_date),
                reverse=True
            )
            winner = sorted_group[0]
            resolved.append(winner)

            if len(sorted_group) > 1:
                losers = sorted_group[1:]
                for loser in losers:
                    if loser.value != winner.value:
                        logger.warning(
                            f"CONFLICT_RESOLVED | group={group_key} | "
                            f"winner_source={winner.source} (auth={winner.authority}, date={winner.effective_date}) | "
                            f"loser_source={loser.source} (auth={loser.authority}, date={loser.effective_date}) | "
                            f"winner_val={winner.value} vs loser_val={loser.value}"
                        )
        return resolved

    @classmethod
    def resolve_chunk_conflicts(cls, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Filters and deduplicates retrieved chunks by resolving conflict groups.
        If a Tier 1 or high-authority chunk is present in a conflict group,
        superseded/lower-authority chunks in the same conflict group are removed.
        """
        if not chunks:
            return []

        conflict_map: Dict[str, List[Dict[str, Any]]] = {}
        non_conflicting: List[Dict[str, Any]] = []

        for chunk in chunks:
            meta = chunk.get("metadata", {})
            c_group = meta.get("conflict_group") or chunk.get("conflict_group")
            is_curr = meta.get("is_current", chunk.get("is_current", True))
            
            # Stale / deprecated filter
            if is_curr is False or meta.get("status") in ["superseded", "deprecated"]:
                logger.info(f"FILTERED_STALE_CHUNK | chunk_id={chunk.get('chunk_id')}")
                continue

            if c_group:
                conflict_map.setdefault(c_group, []).append(chunk)
            else:
                non_conflicting.append(chunk)

        resolved_chunks = list(non_conflicting)
        for c_group, group_chunks in conflict_map.items():
            def _get_sort_score(c: Dict[str, Any]) -> Tuple[int, str, float]:
                m = c.get("metadata", {})
                auth = m.get("source_authority", c.get("source_authority", 50))
                eff_date = m.get("effective_date", c.get("effective_date", "2026-01-01"))
                sim_score = c.get("score", c.get("similarity", 0.0))
                return (auth, eff_date, sim_score)

            # Sort by authority, then date, then score
            sorted_chunks = sorted(group_chunks, key=_get_sort_score, reverse=True)
            winner = sorted_chunks[0]
            resolved_chunks.append(winner)

            if len(sorted_chunks) > 1:
                logger.info(
                    f"CHUNK_CONFLICT_RESOLVED | group={c_group} | "
                    f"selected={winner.get('chunk_id')} (auth={winner.get('metadata', {}).get('source_authority')}) | "
                    f"suppressed={len(sorted_chunks) - 1} competing chunks"
                )

        return resolved_chunks

    @classmethod
    def check_for_contradictions(cls, response_text: str, fact_type: Optional[str] = None) -> Tuple[bool, List[str]]:
        """
        Checks generated text against gold standard facts for known critical contradictions.
        """
        text_lower = response_text.lower()
        contradictions = []

        # Location check
        if fact_type in [None, "location", "company"]:
            if any(city in text_lower for city in ["in bengaluru", "in bangalore", "headquartered in bangalore", "located in bangalore"]) and "chennai" not in text_lower:
                contradictions.append("CONTRADICTION: Asserted Bangalore headquarters instead of Chennai")

        # Placement guarantee check
        if fact_type in [None, "placement", "career"]:
            if "100% placement guarantee" in text_lower or "guaranteed job placement" in text_lower:
                contradictions.append("CONTRADICTION: Asserted 100% placement guarantee against strict company policy")

        # Stale 2025 program names check
        if "data science & ai foundation (2025)" in text_lower or "pre-2026 edition" in text_lower:
            contradictions.append("CONTRADICTION: Cited deprecated 2025 curriculum instead of current 2026 programs")

        has_contradiction = len(contradictions) > 0
        return has_contradiction, contradictions
