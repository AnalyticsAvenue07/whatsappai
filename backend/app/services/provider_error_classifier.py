"""
provider_error_classifier.py — Meta WhatsApp Cloud API Error Classifier & Sanitizer.

Classifies errors received from Meta (both HTTP response errors and asynchronous status webhooks)
into structured operational categories to determine:
  1. Exact provider root cause
  2. Safe retry eligibility (only truly transient/retryable errors retry; permanent errors dead-letter)
  3. Safe audit logging and persistence (strips access tokens and credentials)
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, Union


class ProviderErrorCategory(str, Enum):
    RETRYABLE = "RETRYABLE"
    PERMANENT = "PERMANENT"
    RECIPIENT_SPECIFIC = "RECIPIENT_SPECIFIC"
    TEMPLATE_CONFIGURATION = "TEMPLATE_CONFIGURATION"
    AUTH_CONFIGURATION = "AUTH_CONFIGURATION"
    RATE_LIMIT = "RATE_LIMIT"
    UNKNOWN_PROVIDER_ERROR = "UNKNOWN_PROVIDER_ERROR"


@dataclass
class ProviderErrorClassification:
    category: ProviderErrorCategory
    is_retryable: bool
    code: Optional[int]
    title: str
    message: str
    details: str
    user_friendly_summary: str


# ── Known Meta WhatsApp Cloud API Error Code Registry ────────────────────────
# Official documentation: https://developers.facebook.com/docs/whatsapp/cloud-api/support/error-codes
META_ERROR_CODE_MAP: Dict[int, Tuple[ProviderErrorCategory, bool, str]] = {
    # ── Recipient-specific Permanent Failures (Never resend without recipient correction) ──
    131026: (
        ProviderErrorCategory.RECIPIENT_SPECIFIC,
        False,
        "Message Undeliverable: Recipient phone number is not registered on WhatsApp or device cannot receive messages",
    ),
    131030: (
        ProviderErrorCategory.RECIPIENT_SPECIFIC,
        False,
        "Recipient Not Allowlisted: Meta app is in Development Mode and phone number is not on allowed recipient list",
    ),
    131049: (
        ProviderErrorCategory.RECIPIENT_SPECIFIC,
        False,
        "Healthy ecosystem engagement restriction: Meta limited delivery to maintain healthy ecosystem engagement (do not blindly retry)",
    ),
    130472: (
        ProviderErrorCategory.RECIPIENT_SPECIFIC,
        False,
        "Recipient Experiment Restriction: Recipient phone number is part of a Meta experiment and cannot receive this message (do not automatically retry)",
    ),
    133010: (
        ProviderErrorCategory.RECIPIENT_SPECIFIC,
        False,
        "Phone number deregistered or inactive on WhatsApp",
    ),

    # ── Policy / Window Failures ──
    131047: (
        ProviderErrorCategory.PERMANENT,
        False,
        "Re-engagement Message: 24-hour customer service window is closed; free-form text rejected (approved template required)",
    ),
    131051: (
        ProviderErrorCategory.PERMANENT,
        False,
        "Unsupported message type requested",
    ),

    # ── Rate Limits (Retryable with backoff) ──
    131056: (
        ProviderErrorCategory.RATE_LIMIT,
        True,
        "Meta pair rate limit hit: Too many messages sent to this recipient too quickly",
    ),
    132015: (
        ProviderErrorCategory.RATE_LIMIT,
        True,
        "Meta template rate limit exceeded",
    ),
    429: (
        ProviderErrorCategory.RATE_LIMIT,
        True,
        "Too Many Requests: Meta Cloud API rate limit reached",
    ),

    # ── Media / Transient Errors (Retryable) ──
    131052: (
        ProviderErrorCategory.RETRYABLE,
        True,
        "Media download error on Meta platform",
    ),
    131053: (
        ProviderErrorCategory.RETRYABLE,
        True,
        "Media upload error on Meta platform",
    ),
    500: (
        ProviderErrorCategory.RETRYABLE,
        True,
        "Meta platform internal server error",
    ),
    502: (
        ProviderErrorCategory.RETRYABLE,
        True,
        "Bad gateway from Meta Graph API",
    ),
    503: (
        ProviderErrorCategory.RETRYABLE,
        True,
        "Meta Graph API service temporarily unavailable",
    ),
    504: (
        ProviderErrorCategory.RETRYABLE,
        True,
        "Gateway timeout from Meta Graph API",
    ),

    # ── Template Configuration Errors (Permanent: Requires dashboard/template fix) ──
    132000: (
        ProviderErrorCategory.TEMPLATE_CONFIGURATION,
        False,
        "Template parameter count mismatch: Number of parameters sent does not match template spec",
    ),
    132001: (
        ProviderErrorCategory.TEMPLATE_CONFIGURATION,
        False,
        "Template not found: Template does not exist or is not approved in the requested language",
    ),
    132005: (
        ProviderErrorCategory.TEMPLATE_CONFIGURATION,
        False,
        "Template translation missing: Template does not exist in requested translation",
    ),
    132007: (
        ProviderErrorCategory.TEMPLATE_CONFIGURATION,
        False,
        "Template paused: Meta has temporarily paused this template due to quality score",
    ),
    132012: (
        ProviderErrorCategory.TEMPLATE_CONFIGURATION,
        False,
        "Template disabled: Meta has disabled this template due to repeated low quality scores",
    ),

    # ── Account / Authorization Failures ──
    190: (
        ProviderErrorCategory.AUTH_CONFIGURATION,
        False,
        "OAuth Access Token Expired or Invalid: Regenerate Meta System User token (do not automatically retry)",
    ),
    131031: (
        ProviderErrorCategory.AUTH_CONFIGURATION,
        False,
        "Account locked: Meta WhatsApp Business Account is locked or suspended",
    ),
    131057: (
        ProviderErrorCategory.AUTH_CONFIGURATION,
        False,
        "Account payment issue: Credit line exceeded or payment method failed",
    ),
    401: (
        ProviderErrorCategory.AUTH_CONFIGURATION,
        False,
        "Unauthorized: WHATSAPP_CLOUD_ACCESS_TOKEN is invalid or expired",
    ),
    403: (
        ProviderErrorCategory.AUTH_CONFIGURATION,
        False,
        "Forbidden: Insufficient permissions or WABA access denied",
    ),
}

# Sensitive keys to scrub from stored payloads
_SENSITIVE_KEY_PATTERNS = re.compile(
    r"(token|secret|password|authorization|bearer|auth_header|api_key|private)",
    re.IGNORECASE,
)


class MetaErrorClassifier:
    """Production provider error classifier for Meta WhatsApp Cloud API."""

    @classmethod
    def classify(
        cls,
        code: Optional[Union[int, str]] = None,
        title: Optional[str] = None,
        message: Optional[str] = None,
        details: Optional[str] = None,
    ) -> ProviderErrorClassification:
        """
        Classifies an error using exact Meta error code semantics with fallback keyword inference.
        """
        int_code: Optional[int] = None
        if code is not None:
            try:
                int_code = int(code)
            except (ValueError, TypeError):
                int_code = None

        title_str = (title or "").strip()
        msg_str = (message or "").strip()
        det_str = (details or "").strip()

        combined_text = f"{title_str} {msg_str} {det_str}".lower()

        # 1. Exact Error Code Lookup
        if int_code is not None and int_code in META_ERROR_CODE_MAP:
            cat, retryable, desc = META_ERROR_CODE_MAP[int_code]
            friendly = f"[{int_code}] {title_str or desc}: {det_str or msg_str or desc}"
            return ProviderErrorClassification(
                category=cat,
                is_retryable=retryable,
                code=int_code,
                title=title_str or cat.value,
                message=msg_str or desc,
                details=det_str,
                user_friendly_summary=friendly.strip(": "),
            )

        # 2. Text-based semantic fallback inference
        if any(k in combined_text for k in ["part of an experiment", "user's number is part of an experiment", "recipient phone number part of an experiment"]):
            return ProviderErrorClassification(
                category=ProviderErrorCategory.RECIPIENT_SPECIFIC,
                is_retryable=False,
                code=int_code or 130472,
                title=title_str or "Recipient Experiment Restriction",
                message=msg_str or "Recipient phone number is part of a Meta experiment",
                details=det_str,
                user_friendly_summary=f"Recipient phone number is part of an experiment (Meta {int_code or 130472}): {det_str or msg_str}".strip(),
            )

        if any(k in combined_text for k in ["healthy ecosystem", "ecosystem engagement"]):
            return ProviderErrorClassification(
                category=ProviderErrorCategory.RECIPIENT_SPECIFIC,
                is_retryable=False,
                code=int_code or 131049,
                title=title_str or "Healthy Ecosystem Restriction",
                message=msg_str or "Healthy ecosystem engagement restriction (Meta 131049)",
                details=det_str,
                user_friendly_summary=f"Healthy ecosystem engagement restriction (Meta {int_code or 131049}): {det_str or msg_str}".strip(),
            )

        if any(k in combined_text for k in ["not on whatsapp", "undeliverable", "not registered", "unreachable"]):
            return ProviderErrorClassification(
                category=ProviderErrorCategory.RECIPIENT_SPECIFIC,
                is_retryable=False,
                code=int_code or 131026,
                title=title_str or "Recipient Undeliverable",
                message=msg_str or "Recipient phone number is not on WhatsApp",
                details=det_str,
                user_friendly_summary=f"Recipient not on WhatsApp: {det_str or msg_str or title_str}".strip(),
            )

        if any(k in combined_text for k in ["not in allowed list", "allowlist", "development mode"]):
            return ProviderErrorClassification(
                category=ProviderErrorCategory.RECIPIENT_SPECIFIC,
                is_retryable=False,
                code=int_code or 131030,
                title=title_str or "Recipient Not Allowlisted",
                message=msg_str or "Meta app is in development mode; recipient not allowlisted",
                details=det_str,
                user_friendly_summary=f"Recipient not in Meta allowed list (Dev Mode): {det_str or msg_str}".strip(),
            )

        if any(k in combined_text for k in ["24-hour", "customer service window", "re-engagement"]):
            return ProviderErrorClassification(
                category=ProviderErrorCategory.PERMANENT,
                is_retryable=False,
                code=int_code or 131047,
                title=title_str or "Customer Service Window Closed",
                message=msg_str or "24h window closed; approved template required",
                details=det_str,
                user_friendly_summary="Meta 24h customer service window closed: Free-form text rejected",
            )

        if any(k in combined_text for k in ["rate limit", "too many requests", "throttled", "pair-rate"]):
            return ProviderErrorClassification(
                category=ProviderErrorCategory.RATE_LIMIT,
                is_retryable=True,
                code=int_code or 131056,
                title=title_str or "Rate Limit Exceeded",
                message=msg_str or "Rate limit reached",
                details=det_str,
                user_friendly_summary=f"Meta Rate Limit: {det_str or msg_str}".strip(),
            )

        if any(k in combined_text for k in ["template", "parameters", "translation"]):
            return ProviderErrorClassification(
                category=ProviderErrorCategory.TEMPLATE_CONFIGURATION,
                is_retryable=False,
                code=int_code or 132001,
                title=title_str or "Template Configuration Error",
                message=msg_str or "Meta template error",
                details=det_str,
                user_friendly_summary=f"Meta Template Error: {det_str or msg_str}".strip(),
            )

        if any(k in combined_text for k in ["unauthorized", "token", "forbidden", "access denied", "payment", "account locked"]):
            return ProviderErrorClassification(
                category=ProviderErrorCategory.AUTH_CONFIGURATION,
                is_retryable=False,
                code=int_code or 401,
                title=title_str or "Meta Authorization/Account Issue",
                message=msg_str or "Authentication or account permission failure",
                details=det_str,
                user_friendly_summary=f"Meta Auth/Account Error: {det_str or msg_str}".strip(),
            )

        if any(k in combined_text for k in ["timeout", "connection reset", "network", "server error", "gateway"]):
            return ProviderErrorClassification(
                category=ProviderErrorCategory.RETRYABLE,
                is_retryable=True,
                code=int_code or 503,
                title=title_str or "Transient Transport Error",
                message=msg_str or "Transient server/network error",
                details=det_str,
                user_friendly_summary=f"Transient network/server error: {det_str or msg_str}".strip(),
            )

        # Default fallback: Treat as UNKNOWN_PROVIDER_ERROR, NOT retryable to avoid retry storms
        return ProviderErrorClassification(
            category=ProviderErrorCategory.UNKNOWN_PROVIDER_ERROR,
            is_retryable=False,
            code=int_code,
            title=title_str or "Unknown Provider Error",
            message=msg_str or "An unspecified Meta error occurred",
            details=det_str,
            user_friendly_summary=f"Meta delivery failed: {det_str or msg_str or title_str or 'Unknown error'}".strip(),
        )

    @classmethod
    def is_retryable(cls, code: Optional[Union[int, str]] = None, message: Optional[str] = None) -> bool:
        """Convenience helper to check if an error is retryable."""
        classification = cls.classify(code=code, message=message)
        return classification.is_retryable

    @classmethod
    def sanitize_payload(cls, data: Any) -> Any:
        """
        Recursively scrubs secrets, access tokens, and authorization headers from dictionaries/lists.
        Safe for storing in database JSON column.
        """
        if isinstance(data, dict):
            clean_dict = {}
            for k, v in data.items():
                if _SENSITIVE_KEY_PATTERNS.search(str(k)):
                    clean_dict[k] = "[REDACTED]"
                elif isinstance(v, (dict, list)):
                    clean_dict[k] = cls.sanitize_payload(v)
                elif isinstance(v, str) and (
                    "bearer" in v.lower() or "eaab" in v.lower() or (len(v) > 120 and " " not in v)
                ):
                    # Redact potential raw token strings
                    clean_dict[k] = f"{v[:6]}...[REDACTED]"
                else:
                    clean_dict[k] = v
            return clean_dict
        elif isinstance(data, list):
            return [cls.sanitize_payload(item) for item in data]
        return data
