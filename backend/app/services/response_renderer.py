"""
Independent WhatsApp Response Renderer for Analytics Avenue AI.

Renders structured LLM completions into clean, humanized WhatsApp messages
with crisp bullet points (•), proper spacing, and zero robotic preambles.
"""

import re
import logging
from typing import Dict, Any, List, Optional

logger = logging.getLogger(__name__)


class ResponseRenderer:
    """
    Renders structured completion objects into clean WhatsApp messages
    independent of raw LLM free-text quirks.
    """

    # Robotic / Brochure-like phrases to filter or humanize
    ROBOTIC_PATTERNS = [
        (r"^authoritative analytics avenue 3-phase curriculum:?\s*", "Analytics Avenue's program is structured as a progressive 3-phase journey:\n\n"),
        (r"^authoritative analytics avenue:?\s*", "Analytics Avenue "),
        (r"^certainly!?\s*(i('d| would) be (happy|delighted) to (help|explain|assist|share)[^.\n]*[.\n])", ""),
        (r"^here is (a detailed|the comprehensive|an) overview of[^.\n]*[.\n]", ""),
        (r"^thank you for (reaching out|contacting us)[^.\n]*[.\n]", ""),
        (r"^as an ai (language model|assistant)[^.\n]*[.\n]", ""),
        (r"\b100%\s*(job\s*guarantee|placement\s*guarantee)\b", "comprehensive placement assistance & 1:1 interview prep"),
    ]

    @staticmethod
    def is_placeholder_or_empty(value: Any) -> bool:
        """Check if a value is empty or contains an unfilled placeholder (e.g. N/A, None, {{...}})."""
        if value is None:
            return True
        val_str = str(value).strip()
        if not val_str:
            return True
        # Check against common placeholder literals
        if val_str.lower() in ("n/a", "na", "none", "null", "undefined", "nil", "[n/a]", "[none]", "not available", "not specified"):
            return True
        # Check template braces {{...}}
        if re.search(r"\{\{.*?\}\}", val_str):
            return True
        return False

    @classmethod
    def render_whatsapp(
        cls,
        structured_data: Dict[str, Any],
        fallback_text: str = "",
        blueprint: Optional[Any] = None,
        bridge_override: Optional[str] = None,
    ) -> str:
        """
        Takes a structured dictionary (from Groq structured JSON output)
        and deterministically renders a clean WhatsApp sales message.
        Enforces single bridge ownership from ResponseBlueprint to eliminate duplicate CTAs.
        """
        raw_title = structured_data.get("title")
        title = "" if cls.is_placeholder_or_empty(raw_title) else str(raw_title).strip()
        
        bullets = structured_data.get("bullets", [])
        raw_pf = structured_data.get("practical_focus")
        practical_focus = "" if cls.is_placeholder_or_empty(raw_pf) else str(raw_pf).strip()
        
        raw_cq = structured_data.get("closing_question")
        closing_question = "" if cls.is_placeholder_or_empty(raw_cq) else str(raw_cq).strip()
        
        raw_ans = structured_data.get("answer")
        answer = "" if cls.is_placeholder_or_empty(raw_ans) else str(raw_ans).strip()

        # Authoritative bridge determination: Blueprint owns the bridge question
        final_bridge: Optional[str] = None
        if bridge_override and not cls.is_placeholder_or_empty(bridge_override):
            final_bridge = bridge_override.strip()
        elif blueprint and getattr(blueprint, "suggested_bridge", None) and not cls.is_placeholder_or_empty(blueprint.suggested_bridge):
            final_bridge = str(blueprint.suggested_bridge).strip()
        elif blueprint and getattr(blueprint, "requires_bridge_question", False) is False:
            final_bridge = None
        elif closing_question and not cls.is_placeholder_or_empty(closing_question):
            final_bridge = closing_question.strip()

        # If structured fields are populated, render deterministically
        if title or bullets or practical_focus or final_bridge:
            parts: List[str] = []

            # 1. Title / Opening hook
            if title:
                cleaned_title = cls.sanitize_human_text(title)
                if cleaned_title and not cls.is_placeholder_or_empty(cleaned_title):
                    parts.append(cleaned_title)

            # 2. Bullet points
            if isinstance(bullets, list) and bullets:
                formatted_bullets: List[str] = []
                for b in bullets:
                    if cls.is_placeholder_or_empty(b):
                        continue
                    b_str = str(b).strip()
                    if not b_str:
                        continue
                    # Strip existing bullet markers, numbers, or markdown hashes without stripping bold *
                    clean_b = re.sub(r"^(?:[•\-\s#]|\d+\.|\*\s+)+", "", b_str).strip()
                    clean_b = cls.sanitize_human_text(clean_b)
                    if clean_b and not cls.is_placeholder_or_empty(clean_b):
                        # Ensure key term bolding on bullets matching pattern "*Key Term* — detail" or "*Key Term:* detail"
                        if not clean_b.startswith("*"):
                            m = re.match(r"^([^:—\-]+)([:—\-])\s*(.+)$", clean_b)
                            if m and len(m.group(1).split()) <= 4:
                                clean_b = f"*{m.group(1).strip()}*{m.group(2)} {m.group(3).strip()}"
                        formatted_bullets.append(f"• {clean_b}")
                if formatted_bullets:
                    parts.append("\n".join(formatted_bullets))

            # 3. Practical focus / Business outcome (Omit completely if N/A or empty)
            if practical_focus and not cls.is_placeholder_or_empty(practical_focus):
                clean_pf = cls.sanitize_human_text(practical_focus)
                if clean_pf and not cls.is_placeholder_or_empty(clean_pf):
                    # Strip any trailing question marks from practical focus
                    clean_pf = re.sub(r"\?+$", ".", clean_pf).strip()
                    clean_pf_stripped = re.sub(r"^(?:[•\-\s#]|\d+\.|\*\s+)+", "", clean_pf).strip()
                    if not clean_pf.lower().startswith("practical focus") and not clean_pf.lower().startswith("*practical focus*"):
                        clean_pf = f"• *Practical Focus:* {clean_pf_stripped}"
                    elif clean_pf.lower().startswith("practical focus:"):
                        clean_pf = f"• *Practical Focus:* {clean_pf[16:].strip()}"
                    elif not clean_pf.startswith("•"):
                        clean_pf = f"• {clean_pf}"
                    parts.append(clean_pf)

            # 4. Closing question / Bridge (Inserted EXACTLY ONCE)
            if final_bridge and not cls.is_placeholder_or_empty(final_bridge):
                clean_cq = cls.sanitize_human_text(final_bridge)
                if clean_cq and not cls.is_placeholder_or_empty(clean_cq):
                    parts.append(clean_cq)

            rendered = "\n\n".join(parts).strip()
            if rendered:
                return rendered

        # Fallback to answer or fallback_text with humanization
        raw_fallback = answer or fallback_text
        sanitized_fallback = cls.sanitize_human_text(raw_fallback)
        if final_bridge and final_bridge.lower() not in sanitized_fallback.lower() and not cls.is_placeholder_or_empty(final_bridge):
            sanitized_fallback = f"{sanitized_fallback}\n\n{final_bridge}"
        return sanitized_fallback

    @classmethod
    def sanitize_human_text(cls, text: str) -> str:
        """
        Cleans robotic artifacts, markdown headers, and internal citations.
        """
        if not text:
            return ""

        cleaned = text.strip()

        # Remove thinking blocks
        cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.DOTALL).strip()
        cleaned = re.sub(r"</?think>", "", cleaned).strip()

        # Remove citation brackets like [E1], [E2], [chunk_1]
        cleaned = re.sub(r"\[\s*E\d+\s*\]", "", cleaned)
        cleaned = re.sub(r"\[\s*chunk[_\s]*\d+\s*\]", "", cleaned, flags=re.IGNORECASE)

        # Normalize multiple spaces (e.g. from stripped brackets)
        cleaned = re.sub(r"[ \t]+", " ", cleaned)

        # Clean stray space before punctuation marks (e.g. "Power BI ." -> "Power BI.")
        cleaned = re.sub(r"\s+([.,?!:;])", r"\1", cleaned)

        # Replace markdown headers ### with plain text
        cleaned = re.sub(r"^#{1,6}\s*", "", cleaned, flags=re.MULTILINE)

        # Strip lines that only contain placeholders (e.g. "• Practical Focus: N/A" or "• None")
        cleaned = re.sub(r"(?im)^[•\-\*\s]*(?:practical\s+focus|business\s+outcome|focus|outcome)\s*:\s*(?:n/?a|none|null|undefined|nil|\[n/?a\]|\{\{.*?\}\}|not available|not specified)\s*$", "", cleaned)
        cleaned = re.sub(r"(?im)^[•\-\*\s]*(?:n/?a|none|null|undefined|nil|\[n/?a\]|\{\{.*?\}\})\s*$", "", cleaned)

        # Strip website UI navigation and hiring category lists
        cleaned = re.sub(r"(?im)^[•\-\*\s]*(?:students\s+and\s+new\s+grads\s*/\s*professionals\s*/\s*alumni\s*/\s*returnship|career\s+journey\s+paths|job\s+application\s+form\s+structure|fill\s+the\s+application).*$", "", cleaned)

        # Apply anti-robot patterns
        for pattern, replacement in cls.ROBOTIC_PATTERNS:
            cleaned = re.sub(pattern, replacement, cleaned, flags=re.IGNORECASE).strip()

        # Normalize multiple blank lines to double newlines
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

        return cleaned.strip()

    @classmethod
    def count_words(cls, text: str) -> int:
        """Count words in rendered text."""
        return len(re.findall(r"\b\w+\b", text))
