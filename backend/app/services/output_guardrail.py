"""
output_guardrail.py — Final Synchronous Outbound Guardrail for Customer Messages

Enforces a final, non-bypassable pre-send check on all outbound WhatsApp messages.
Prevents internal reasoning leaks (<think>), metadata brackets ([Source:]), or raw chunk dumps
from reaching the customer even if upstream nodes fail or regress.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class OutputGuardrailResult:
    """Result of final outbound guardrail check."""
    is_clean: bool
    text: str
    blocked_reason: Optional[str] = None
    was_modified: bool = False


class OutputGuardrail:
    """Synchronous pre-send output safety guardrail."""

    _LEAK_PATTERNS = [
        re.compile(r"(?i)<\s*/?\s*(think|thought|reasoning|thought_process)\b[^>]*>"),
        re.compile(r"\[Source:.*?\]", re.DOTALL),
        re.compile(r"\[Collection:.*?\]", re.DOTALL),
        re.compile(r"\[Relevance:.*?\]", re.DOTALL),
        re.compile(r"(?i)\bhere('s| is| are)\s+(a\s+)?(thinking\s+process|thought\s+process)"),
        re.compile(r"(?i)\b(the\s+system\s+prompt\s+is|my\s+system\s+prompt|in\s+(the|my)\s+system\s+prompt|system\s+prompt\s*:|system\s+instructions?\s*:|according\s+to\s+(the\s+|my\s+)?system\s+(prompt|instructions)|as\s+an\s+ai\s+model\s+i\s+was\s+instructed\s+to)\b"),
        re.compile(r"(?i)<\s*/?\s*(system|developer|hidden_instructions)\b[^>]*>"),
        re.compile(r"(?i)ANALYTICS AVENUE\s*[—–-]\s*AUTHORITATIVE KNOWLEDGE BASE"),
    ]

    @classmethod
    def sanitize(
        cls,
        text: str,
        intent_path: str = "",
        user_question: str = "",
        request_id: str = "unknown",
    ) -> OutputGuardrailResult:
        """
        Validate and sanitize outgoing text before dispatching to customer.
        Returns OutputGuardrailResult containing the safe text and audit metadata.
        """
        if not text or not text.strip():
            return OutputGuardrailResult(
                is_clean=False,
                text="",
                blocked_reason="empty_text",
                was_modified=False,
            )

        original_text = text.strip()
        blocked_reasons = []

        # 1. Check for raw reasoning leaks or metadata brackets or static template
        for pat in cls._LEAK_PATTERNS:
            match = pat.search(original_text)
            if match:
                blocked_reasons.append(f"matched_pattern:{match.group(0)[:30]!r}")

        # 2. Check for leftover citation bracket symbols
        if "[Source:" in original_text or "[Relevance:" in original_text or "Relevance:" in original_text:
            blocked_reasons.append("citation_brackets_present")

        # 3. Check for multiple distinct URL domains
        urls = re.findall(r'https?://[^\s)\]]+', original_text)
        domains = set()
        for u in urls:
            m = re.search(r'https?://([^/]+)', u)
            if m:
                domains.add(m.group(1).lower())
        if len(domains) > 1:
            blocked_reasons.append(f"multiple_url_domains:{list(domains)}")

        if blocked_reasons:
            logger.warning(
                f"[{request_id}] OUTPUT_GUARDRAIL_BLOCKED | reason={', '.join(blocked_reasons)} | "
                f"original_preview={original_text[:120]!r}"
            )

            # Sanitize: attempt strip_and_recover or fallback
            from app.services.customer_response_validator import CustomerResponseValidator
            recovered = CustomerResponseValidator.strip_and_recover(original_text, intent=intent_path, request_id=request_id)
            
            if recovered:
                # Strip any leftover bracket metadata and enforce single domain
                cleaned_rec = re.sub(r"\[Source:.*?\]", "", recovered)
                cleaned_rec = re.sub(r"\[Relevance:.*?\]", "", cleaned_rec)
                cleaned_rec = re.sub(r"(?i)ANALYTICS AVENUE\s*[—–-]\s*AUTHORITATIVE KNOWLEDGE BASE.*", "", cleaned_rec).strip()
                cleaned_rec = CustomerResponseValidator._enforce_single_domain(cleaned_rec)
                if cleaned_rec and not any(p.search(cleaned_rec) for p in cls._LEAK_PATTERNS):
                    logger.info(
                        f"[{request_id}] OUTPUT_GUARDRAIL_SANITIZED | recovered_cleanly | "
                        f"new_len={len(cleaned_rec)}"
                    )
                    return OutputGuardrailResult(
                        is_clean=True,
                        text=cleaned_rec,
                        blocked_reason=", ".join(blocked_reasons),
                        was_modified=True,
                    )

            # Last resort: use safe fallback
            fallback_text = CustomerResponseValidator.get_safe_fallback(
                intent_path=intent_path,
                user_question=user_question,
            )
            fallback_text = CustomerResponseValidator._enforce_single_domain(fallback_text)
            logger.info(
                f"[{request_id}] OUTPUT_GUARDRAIL_APPLIED_FALLBACK | "
                f"fallback_len={len(fallback_text)}"
            )
            return OutputGuardrailResult(
                is_clean=True,
                text=fallback_text,
                blocked_reason=", ".join(blocked_reasons),
                was_modified=True,
            )

        # T9: Layer 5 Output Guardrail check (canary leak, prohibited guarantees, typography normalization)
        from app.services.guardrails_service import GuardrailsService
        guard_res = GuardrailsService.validate_and_sanitize_output(
            text=original_text,
            request_id=request_id,
        )
        if not guard_res.is_clean:
            return OutputGuardrailResult(
                is_clean=True,
                text=guard_res.sanitized_text,
                blocked_reason=", ".join(guard_res.reasons),
                was_modified=True,
            )

        return OutputGuardrailResult(
            is_clean=True,
            text=guard_res.sanitized_text,
            blocked_reason=None,
            was_modified=guard_res.sanitized_text != original_text,
        )
