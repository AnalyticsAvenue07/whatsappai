import logging
import re
from dataclasses import dataclass, field
from typing import List, Dict, Any, Tuple, Optional

logger = logging.getLogger(__name__)


@dataclass
class CRMSummaryValidationResult:
    is_valid: bool
    issues: List[str] = field(default_factory=list)
    has_repetitive_filler: bool = False
    has_lead_info: bool = True
    has_recommended_action: bool = True


class CRMSummaryValidator:
    """
    Validates CRM group notification summaries for content quality and schema conformance.
    Guarantees no repetitive boilerplate ("No additional details provided") reaches the sales team.
    """

    FORBIDDEN_FILLER_PATTERNS = [
        r"no additional details provided",
        r"not specified\s+not specified",
        r"none provided",
        r"n/a\s+n/a",
    ]

    REQUIRED_SECTIONS = [
        "HOT LEAD / CONSULTATION REQUEST",
        "Lead Name",
        "Phone",
        "Conversation Summary",
        "Recommended Action",
    ]

    @classmethod
    def validate_notification_text(cls, text: str) -> CRMSummaryValidationResult:
        """
        Validates formatted notification text before queuing for WhatsApp dispatch.
        """
        issues: List[str] = []
        has_filler = False
        text_lower = text.lower()

        if not text or len(text.strip()) < 40:
            issues.append("Notification text is empty or too short")
            return CRMSummaryValidationResult(is_valid=False, issues=issues)

        # Check for forbidden filler
        for pat in cls.FORBIDDEN_FILLER_PATTERNS:
            if re.search(pat, text_lower):
                has_filler = True
                issues.append(f"Contains forbidden repetitive filler: '{pat}'")

        # Check required sections
        missing_sections = []
        for sec in cls.REQUIRED_SECTIONS:
            if sec.lower() not in text_lower:
                missing_sections.append(sec)

        if missing_sections:
            issues.append(f"Missing required sections: {missing_sections}")

        is_valid = len(issues) == 0 and not has_filler
        if not is_valid:
            logger.warning(f"CRM_SUMMARY_VALIDATION_FAILED | issues={issues}")

        return CRMSummaryValidationResult(
            is_valid=is_valid,
            issues=issues,
            has_repetitive_filler=has_filler,
            has_lead_info="lead name" in text_lower,
            has_recommended_action="recommended action" in text_lower
        )
