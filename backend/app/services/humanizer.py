"""
humanizer.py — Humanization Layer

Runs on every AI response BEFORE sending to WhatsApp.
Removes / deduplicates:
  - Repeated CTAs
  - Repeated consultation links
  - Repeated company introductions
  - Repeated emojis at the same position
  - Repeated sentences

Makes replies feel natural and human, not bot-like.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

# ── Patterns for repeated content ──────────────────────────────────────────────

# Consultation link (exact match)
_CONSULT_URL = "https://pages.razorpay.com/discussion"
_WEBSITE_URL = "https://analyticsavenue.in"

# Company intro patterns that get repeated
_INTRO_PATTERNS = [
    re.compile(r"Analytics Avenue is an? (AI & Data|AI and Data|EdTech|data)[\w\s,&]+company[^.]*\.", re.IGNORECASE),
    re.compile(r"we have empowered [\d,]+ professionals[^.]*\.", re.IGNORECASE),
    re.compile(r"over [\d,]+ (professionals|aspiring professionals)[^.]*\.", re.IGNORECASE),
]

# CTA keyword patterns
_CTA_PATTERNS = [
    re.compile(r"book your (free |1:1 )?(consultation|session|slot)[^.!?\n]*[.!?]", re.IGNORECASE),
    re.compile(r"schedule a (consultation|call|session)[^.!?\n]*[.!?]", re.IGNORECASE),
    re.compile(r"connect with (us|our|a)[^.!?\n]*[.!?]", re.IGNORECASE),
    re.compile(r"reach out (to us)?[^.!?\n]*[.!?]", re.IGNORECASE),
    re.compile(r"click here[^.!?\n]*[.!?]", re.IGNORECASE),
    re.compile(r"enroll now[^.!?\n]*[.!?]", re.IGNORECASE),
]


def humanize(response: str) -> str:
    """
    Apply humanization post-processing to a response.

    Order:
      0. Fix markdown links (convert [text](url) to text: url for WhatsApp compatibility)
      1. Remove duplicate URLs (keep first occurrence only)
      2. Remove duplicate CTA sentences (keep first)
      3. Remove duplicate company intro sentences
      4. Clean trailing whitespace / double newlines
      5. Ensure max 1 link total

    Returns the cleaned response.
    """
    if not response:
        return response

    text = response.strip()

    # ── 0. Fix markdown links for WhatsApp ──────────────────────────────────────
    text = _fix_markdown_links(text)

    # ── 1. Deduplicate consultation URL ────────────────────────────────────────
    text = _dedup_url(text, _CONSULT_URL)

    # ── 2. Deduplicate website URL ──────────────────────────────────────────────
    text = _dedup_url(text, _WEBSITE_URL)

    # ── 3. Remove repeated CTA sentences ───────────────────────────────────────
    text = _dedup_pattern_sentences(text, _CTA_PATTERNS)

    # ── 4. Remove repeated company intro sentences ──────────────────────────────
    text = _dedup_pattern_sentences(text, _INTRO_PATTERNS)

    # ── 5. Remove repeated plain sentences ─────────────────────────────────────
    text = _dedup_sentences(text)

    # ── 6. Clean up whitespace ──────────────────────────────────────────────────
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r" {2,}", " ", text)
    text = text.strip()

    return text


def _fix_markdown_links(text: str) -> str:
    """Convert markdown links [link text](url) to 'link text: url' for WhatsApp compatibility."""
    pattern = re.compile(r"\[([^\]]+)\]\((https?://[^\)]+)\)")
    return pattern.sub(r"\1: \2", text)


def _dedup_url(text: str, url: str) -> str:
    """Keep only the first occurrence of a URL."""
    count = text.count(url)
    if count <= 1:
        return text
    # Remove all occurrences after the first
    first = text.find(url)
    before = text[:first + len(url)]
    after = text[first + len(url):].replace(url, "")
    # Clean up orphaned bullets/emojis before removed URLs
    after = re.sub(r"[👉📅✅→•]\s*\n", "\n", after)
    after = re.sub(r"[^\S\r\n]{2,}", " ", after)
    return (before + after).strip()


def _dedup_pattern_sentences(text: str, patterns: list) -> str:
    """Remove duplicate sentences that match any of the given patterns."""
    for pattern in patterns:
        matches = list(pattern.finditer(text))
        if len(matches) > 1:
            # Keep first, remove subsequent
            for m in matches[1:]:
                text = text[:m.start()] + text[m.end():]
                text = text.strip()
    return text


def _dedup_sentences(text: str) -> str:
    """Remove exact duplicate sentences while strictly preserving line breaks and bullet formatting."""
    lines = text.split("\n")
    seen = set()
    cleaned_lines = []
    
    for line in lines:
        stripped_line = line.strip()
        if not stripped_line:
            cleaned_lines.append("")
            continue
        
        # If the line is a bullet item (starts with •, -, *, or digit.)
        if re.match(r"^(?:[•\-\*]|\d+\.)\s*", stripped_line):
            key = re.sub(r"\s+", " ", stripped_line.lower()).strip()
            if key in seen:
                continue
            seen.add(key)
            cleaned_lines.append(stripped_line)
        else:
            # Regular paragraph: split sentences within the paragraph
            sentences = re.split(r"(?<=[.!?])\s+", stripped_line)
            p_result = []
            for s in sentences:
                s_clean = s.strip()
                if len(s_clean) > 15:
                    key = re.sub(r"\s+", " ", s_clean.lower()).strip()
                    if key in seen:
                        continue
                    seen.add(key)
                p_result.append(s_clean)
            if p_result:
                cleaned_lines.append(" ".join(p_result))
                
    return "\n".join(cleaned_lines).strip()
