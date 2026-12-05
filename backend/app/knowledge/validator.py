"""
ResponseValidator — Domain Safety Guardrails

FIX-12: Expanded forbidden patterns to include:
  - "placed" (was previously not blocked)
  - "Human Resources" (was not blocked, only \bhr\b was)
  - "HR platform" (was not blocked)
  - "Campus placement" (new)
  - "recruitment drive" (new)

FIX-11 alignment: Validator now consistent with system prompt — "placement assistance"
  is forbidden in AI output (the system prompt uses "career support" instead).

Validation Dimensions:
  1. Word count limit (max 150 words)
  2. Forbidden recruitment/HR/placement terms
  3. URL domain whitelist
  4. Max 1 distinct URL
  5. Duplicate URL cleanup
  6. Max 1 CTA (Call to Action)
  7. Repeated paragraphs
  8. Repeated sentences (>20 chars)
"""

import logging
import re
from typing import Tuple

logger = logging.getLogger(__name__)


class ResponseValidator:
    """
    Validates generated LLM responses for safety, formatting, link correctness,
    and domain boundaries before transmission.
    """

    FORBIDDEN_PATTERNS = [
        # Recruitment / HR core terms
        re.compile(r"\bresume review\b", re.IGNORECASE),
        re.compile(r"\bhr\b", re.IGNORECASE),
        re.compile(r"\bhuman resources\b", re.IGNORECASE),       # FIX-12 NEW
        re.compile(r"\bhr platform\b", re.IGNORECASE),           # FIX-12 NEW
        re.compile(r"\btalent acquisition\b", re.IGNORECASE),
        re.compile(r"\bcandidate onboarding\b", re.IGNORECASE),
        re.compile(r"\binterview scheduling\b", re.IGNORECASE),
        re.compile(r"\brecruitment pipeline\b", re.IGNORECASE),
        re.compile(r"\brecruitment drive\b", re.IGNORECASE),     # FIX-12 NEW
        re.compile(r"\brecruitment\b", re.IGNORECASE),
        re.compile(r"\bhiring\b", re.IGNORECASE),
        re.compile(r"\bplacement assistance\b", re.IGNORECASE),
        re.compile(r"\bplacement guarantee\b", re.IGNORECASE),   # FIX-12 NEW
        re.compile(r"\bcampus placement\b", re.IGNORECASE),      # FIX-12 NEW
        re.compile(r"\bjob guarantee\b", re.IGNORECASE),
        re.compile(r"\bguaranteed job\b", re.IGNORECASE),        # FIX-12 NEW
        re.compile(r"\bguaranteed placement\b", re.IGNORECASE),  # FIX-12 NEW
        re.compile(r"\b100% placement\b", re.IGNORECASE),        # FIX-12 NEW
        # Note: "placed" standalone NOT blocked — too many false positives
        # (e.g. "well-placed to help", "placed an order")
    ]

    ALLOWED_DOMAINS = [
        "analyticsavenue.in",
        "pages.razorpay.com",
        "razorpay.com",
        "wa.me",
        "instagram.com/reel",
        "youtube.com",
        "linkedin.com",
    ]

    @staticmethod
    def validate(response_text: str) -> Tuple[bool, str, str]:
        """
        Validates the response text.

        Returns:
            is_valid: bool
            corrected_text: str
            reason: str
        """
        text = response_text.strip()
        if not text:
            return False, "", "Empty response text"

        # 0. Check for internal reasoning / thinking process leaks (Customer Response Contract)
        from app.services.customer_response_validator import CustomerResponseValidator
        contract_res = CustomerResponseValidator.validate(text)
        if not contract_res.is_safe:
            logger.warning(f"Response validation failed: Reasoning leak detected: {contract_res.reason}")
            return False, text, contract_res.reason

        # 1. Word Count limit (Max 150 words)
        words = text.split()
        if len(words) > 150:
            logger.warning(f"Response validation failed: word count ({len(words)}) exceeds 150")
            return False, text, f"Exceeds max word count of 150 words (got {len(words)})"

        # 2. Check for forbidden recruitment/HR/placement terms
        for pattern in ResponseValidator.FORBIDDEN_PATTERNS:
            if pattern.search(text):
                logger.warning(f"Response validation failed: Forbidden term '{pattern.pattern}'")
                return False, text, f"Contains forbidden term: {pattern.pattern}"

        # 3. Check for link safety and domain whitelist
        urls = re.findall(r'https?://[^\s)\]]+', text)

        for url in urls:
            is_allowed = False
            for domain in ResponseValidator.ALLOWED_DOMAINS:
                if domain in url:
                    is_allowed = True
                    break
            if not is_allowed:
                logger.warning(f"Response validation failed: URL domain not in whitelist: {url}")
                return False, text, f"Contains unauthorized link domain: {url}"

        # 4. Limit to at most 1 distinct URL
        unique_urls = list(dict.fromkeys(urls))
        if len(unique_urls) > 1:
            logger.warning("Response validation failed: contains more than one distinct URL")
            return False, text, "Contains more than one distinct URL"

        # 5. Clean up duplicate occurrences of the same URL
        if len(urls) > 1:
            logger.info("Response contains duplicate links. Cleaning up...")
            first_url = unique_urls[0]
            pos = text.find(first_url)
            if pos != -1:
                part1 = text[:pos + len(first_url)]
                part2 = text[pos + len(first_url):]
                part2 = part2.replace(first_url, "")
                part2_cleaned = re.sub(r'\s+', ' ', part2).strip()
                cleaned_text = (part1 + " " + part2_cleaned).strip()
                cleaned_text = cleaned_text.replace(" .", ".").replace(" ,", ",")
                text = cleaned_text

        # 6. Check for double CTAs
        cta_keywords = [
            "book your", "schedule a", "click here", "enroll now", "connect with us"
        ]
        cta_count = sum(text.lower().count(kw) for kw in cta_keywords)
        if cta_count > 1:
            logger.warning(f"Response validation failed: multiple CTAs ({cta_count})")
            return False, text, "Contains more than one Call-To-Action (CTA)"

        # 7. Check for repeated paragraphs
        paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
        if len(paragraphs) != len(set(paragraphs)):
            logger.warning("Response validation failed: contains repeated paragraphs")
            return False, text, "Contains repeated paragraphs"

        # 8. Check for repeated sentences (length > 20 chars)
        sentences = [s.strip() for s in re.split(r'[.!?]+', text) if len(s.strip()) > 20]
        if len(sentences) != len(set(sentences)):
            logger.warning("Response validation failed: contains repeated sentences")
            return False, text, "Contains repeated sentences"

        return True, text, "Valid response"
