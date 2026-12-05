"""
Production RAG Canary Evaluation & Rollout Governor for Analytics Avenue.

Tracks versioned performance metrics (N vs N+1), governs canary traffic percentages
(5% -> 25% -> 50% -> 100%), and protects production stability.
"""

import logging
import random
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class VersionMetrics:
    total_queries: int = 0
    grounded_queries: int = 0
    released_responses: int = 0
    blocked_responses: int = 0
    retrieval_hits: int = 0
    length_compliant: int = 0
    state_transitions_correct: int = 0

    @property
    def grounding_rate(self) -> float:
        return self.grounded_queries / max(self.total_queries, 1)

    @property
    def release_block_rate(self) -> float:
        return self.blocked_responses / max(self.total_queries, 1)

    @property
    def length_compliance_rate(self) -> float:
        return self.length_compliant / max(self.total_queries, 1)


class CanaryGovernor:
    """
    Manages canary traffic splits and versioned RAG quality evaluations.
    """
    def __init__(self):
        self.active_version: str = "7.0.0"
        self.canary_version: Optional[str] = "7.1.0"
        self.canary_percentage: int = 0  # 0, 5, 25, 50, 100
        self.metrics_by_version: Dict[str, VersionMetrics] = {
            self.active_version: VersionMetrics()
        }

    def assign_version(self, request_id: str) -> str:
        """
        Determines whether a request routes to baseline or canary version.
        """
        if not self.canary_version or self.canary_percentage <= 0:
            return self.active_version

        # Deterministic hashing or random sampling
        sample = random.randint(1, 100)
        if sample <= self.canary_percentage:
            return self.canary_version
        return self.active_version

    def record_metrics(
        self,
        version: str,
        grounded: bool = True,
        released: bool = True,
        length_compliant: bool = True,
        state_correct: bool = True,
    ) -> None:
        """Records evaluation metrics for a processed turn."""
        if version not in self.metrics_by_version:
            self.metrics_by_version[version] = VersionMetrics()

        m = self.metrics_by_version[version]
        m.total_queries += 1
        if grounded:
            m.grounded_queries += 1
        if released:
            m.released_responses += 1
        else:
            m.blocked_responses += 1
        if length_compliant:
            m.length_compliant += 1
        if state_correct:
            m.state_transitions_correct += 1

    def evaluate_canary_health(self) -> Dict[str, Any]:
        """
        Compares canary metrics against baseline to recommend promotion or rollback.
        """
        if not self.canary_version or self.canary_version not in self.metrics_by_version:
            return {"status": "no_canary_active", "canary_percentage": self.canary_percentage}

        baseline_m = self.metrics_by_version.get(self.active_version, VersionMetrics())
        canary_m = self.metrics_by_version[self.canary_version]

        is_healthy = (
            canary_m.grounding_rate >= 0.95 and
            canary_m.release_block_rate <= 0.05 and
            canary_m.length_compliance_rate >= 0.90
        )

        return {
            "canary_version": self.canary_version,
            "canary_percentage": self.canary_percentage,
            "canary_total": canary_m.total_queries,
            "canary_grounding_rate": canary_m.grounding_rate,
            "canary_block_rate": canary_m.release_block_rate,
            "canary_length_compliance": canary_m.length_compliance_rate,
            "is_healthy": is_healthy,
            "recommendation": "promote" if is_healthy and canary_m.total_queries >= 20 else ("monitor" if is_healthy else "rollback"),
        }

    def set_canary_percentage(self, percentage: int) -> None:
        """Update canary rollout stage (0, 5, 25, 50, 100)."""
        self.canary_percentage = max(0, min(100, percentage))
        logger.info(f"CANARY_STAGE_UPDATED | percentage={self.canary_percentage}%")
