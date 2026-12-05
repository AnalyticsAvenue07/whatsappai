"""
whatsapp_formatter.py — Central WhatsApp Response Formatter and Policy Engine.

Enforces structured, mobile-optimized WhatsApp messaging contracts:
- Intent to Response-Type Mapping
- Bullet point formatting with bold emphasis (*Label:* details)
- Section separation and whitespace rules
- Pre-delivery message structure validation
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ── 1. INTENT TO RESPONSE-TYPE MAPPING ────────────────────────────────────────
INTENT_RESPONSE_TYPE_MAP: Dict[str, str] = {
    # Curriculum & Phases
    "COURSE.curriculum": "curriculum_overview",
    "COURSE.curriculum_overview": "curriculum_overview",
    "COURSE.curriculum_phase1": "phase_detail",
    "COURSE.curriculum_phase2": "phase_detail",
    "COURSE.curriculum_phase3": "phase_detail",
    "COURSE.curriculum_synthesis": "program_synthesis",
    "COURSE.program_synthesis": "program_synthesis",
    
    # Courses & Value
    "COURSE.catalog": "course_catalog",
    "COURSE.comparison": "course_comparison",
    "COURSE.value_proposition": "value_proposition",
    "COURSE.duration": "duration_overview",
    "COURSE.learning_path": "learning_path",
    "COURSE.skill_gap": "skill_gap_analysis",
    "COURSE.career_fit": "career_fit",
    "COURSE.pre_enrollment_doubt": "pre_enrollment_doubt",
    "COURSE.prerequisites": "prerequisites_overview",
    "COURSE.mentors": "mentor_roster",
    
    # Projects
    "PROJECT.list": "project_list",
    "PROJECT.portfolio": "project_list",
    "PROJECT.complexity": "project_detail",
    
    # Career & Placement
    "CAREER.placement": "placement_support",
    "CAREER.salary": "career_value",
    "CAREER.transition": "career_transition",
    "CAREER.industry": "industry_applications",
    "CAREER.success_stories": "alumni_stories",
    "CAREER.course_recommendation": "career_recommendation",
    
    # Enrollment & Fees
    "ENROLLMENT.fees": "fees_overview",
    "ENROLLMENT.batch_timing": "batch_timing",
    "ENROLLMENT.registration": "enrollment_steps",
    "ENROLLMENT.eligibility": "eligibility_criteria",
    
    # Support & Identity
    "SUPPORT.greeting": "greeting",
    "SUPPORT.company": "identity",
    "SUPPORT.identity": "identity",
    "SUPPORT.acknowledgement": "acknowledgement",
    "SUPPORT.consultation": "consultation_handoff",
    "SUPPORT.callback": "consultation_handoff",
    "SUPPORT.contact": "contact_info",
    "SUPPORT.location": "location_info",
}


@dataclass
class WhatsAppFormattingPolicy:
    """Formatting constraints and bounds for WhatsApp customer responses."""
    max_words_per_bullet: int = 22
    bullets_normal_min: int = 3
    bullets_normal_max: int = 7
    bullets_list_min: int = 5
    bullets_list_max: int = 8
    bold_emphasis: bool = True
    blank_lines_between_sections: bool = True
    no_cta_on_every_turn: bool = True
    max_paragraph_words_without_break: int = 80


class WhatsAppFormatter:
    """
    Formatter and Validator for WhatsApp messages to ensure mobile-optimized delivery.
    """

    POLICY = WhatsAppFormattingPolicy()

    @classmethod
    def get_response_type(cls, intent_path: str) -> str:
        """Resolve response_type string from hierarchical intent path."""
        if not intent_path:
            return "general"
        return INTENT_RESPONSE_TYPE_MAP.get(intent_path, "general")

    @classmethod
    def validate(cls, text: str) -> Tuple[bool, str]:
        """
        Validates final WhatsApp message before delivery.
        
        Checks:
        1. No raw JSON leakage or markdown code fences containing JSON
        2. No internal reasoning or <think> control tokens
        3. No internal evaluator / chunk citation brackets ([CHUNK_ID:], [Source:], [E1])
        4. No oversized single paragraphs (>80 words without linebreak)
        5. No excessive whitespace (>2 consecutive blank lines)
        6. No broken markdown (orphaned double-asterisks without matching closing)
        """
        if not text or not text.strip():
            return False, "Empty response text"

        raw = text.strip()

        # 1. Raw JSON or code leaks
        if re.search(r"```(?:json)?\s*\{", raw) or (raw.startswith("{") and '"answer"' in raw):
            return False, "Raw JSON or codeblock detected in WhatsApp response"

        # 2. Control tokens / thinking tags
        if re.search(r"</?think\b[^>]*>", raw, re.IGNORECASE):
            return False, "Internal reasoning tags detected in customer response"

        # 3. Internal markers / brackets
        if re.search(r"\[\s*E\d+\s*\]", raw) or re.search(r"\[\s*CHUNK_ID:\s*[^\]]+\]", raw, re.IGNORECASE):
            return False, "Internal evidence/chunk citation brackets detected"

        # 4. Oversized continuous single paragraph
        paragraphs = [p.strip() for p in raw.split("\n\n") if p.strip()]
        for p in paragraphs:
            # Only count plain paragraphs (not bullet lists)
            lines = [l.strip() for l in p.split("\n") if l.strip()]
            is_bullet_block = any(l.startswith("•") or l.startswith("-") or re.match(r"^\d+\.", l) for l in lines)
            if not is_bullet_block:
                words = p.split()
                if len(words) > cls.POLICY.max_paragraph_words_without_break:
                    return False, f"Oversized continuous paragraph detected ({len(words)} words > {cls.POLICY.max_paragraph_words_without_break})"

        # 5. Excessive whitespace
        if "\n\n\n" in raw:
            return False, "Excessive whitespace detected (>2 consecutive newlines)"

        # 6. Broken markdown bolding check (e.g. unclosed double asterisk **)
        double_star_count = raw.count("**")
        if double_star_count % 2 != 0:
            return False, "Unclosed bold markdown (**) detected"

        return True, "Valid WhatsApp formatting"

    @classmethod
    def format_structured(
        cls,
        title: str = "",
        bullets: Optional[List[str]] = None,
        practical_focus: Optional[str] = None,
        closing_question: Optional[str] = None,
        plain_body: Optional[str] = None,
    ) -> str:
        """
        Renders structured fields into a clean WhatsApp formatted string.
        """
        parts: List[str] = []

        # 1. Title / Header
        if title and title.strip():
            clean_title = title.strip()
            # Ensure title is bolded if not already
            if not (clean_title.startswith("*") and clean_title.endswith("*")):
                clean_title = f"*{clean_title.strip('*')}*"
            parts.append(clean_title)

        # 2. Plain body if present
        if plain_body and plain_body.strip():
            parts.append(plain_body.strip())

        # 3. Bullet points
        if bullets and isinstance(bullets, list):
            clean_bullets: List[str] = []
            for b in bullets:
                b_str = str(b).strip()
                if not b_str or b_str.lower() in ("n/a", "na", "none", "null", "undefined", "nil", "[n/a]", "[none]") or re.search(r"\{\{.*?\}\}", b_str):
                    continue
                # Strip existing leading bullets or dashes
                b_clean = re.sub(r"^[•\-\*\d\.\s#]+", "", b_str).strip()
                if b_clean:
                    if not b_clean.startswith("*"):
                        m = re.match(r"^([^:—\-]+)([:—\-])\s*(.+)$", b_clean)
                        if m and len(m.group(1).split()) <= 4:
                            b_clean = f"*{m.group(1).strip()}*{m.group(2)} {m.group(3).strip()}"
                    clean_bullets.append(f"• {b_clean}")
            if clean_bullets:
                parts.append("\n".join(clean_bullets))

        # 4. Practical Focus (Omit completely if N/A or placeholder)
        if practical_focus and practical_focus.strip():
            clean_pf = practical_focus.strip()
            if clean_pf.lower() not in ("n/a", "na", "none", "null", "undefined", "nil", "[n/a]", "[none]") and not re.search(r"\{\{.*?\}\}", clean_pf):
                clean_pf = re.sub(r"\?+$", ".", clean_pf).strip()
                if not clean_pf.lower().startswith("practical focus") and not clean_pf.lower().startswith("*practical focus*"):
                    clean_pf = f"• *Practical Focus:* {clean_pf.lstrip('•-* ')}"
                elif not clean_pf.startswith("•"):
                    clean_pf = f"• {clean_pf}"
                parts.append(clean_pf)

        # 5. Closing question / bridge
        if closing_question and closing_question.strip():
            clean_cq = closing_question.strip()
            if clean_cq.lower() not in ("n/a", "na", "none", "null", "undefined", "nil", "[n/a]", "[none]") and not re.search(r"\{\{.*?\}\}", clean_cq):
                parts.append(clean_cq)

        return "\n\n".join(parts).strip()

    @classmethod
    def clean_and_format_whatsapp(cls, raw_text: str) -> str:
        """
        Deterministically enforces the standard WhatsApp formatting contract:
        • *Heading:* explanation
        
        - Normalizes all bullet markers (-, *, +, 1., 2.) to '• '
        - Wraps leading headings in bold '*Heading:*'
        - Converts numbered lists and markdown bold items to clean WhatsApp bullets
        - Removes duplicate consecutive bullets and lines
        - Removes blank lines inside bullet blocks
        - Strips citation brackets and thinking tags
        - Preserves clean whitespace between intro, bullets, and closing question
        """
        if not raw_text or not raw_text.strip():
            return ""

        text = raw_text.strip()
        # Remove think tags
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
        text = re.sub(r"</?think>", "", text).strip()
        # Remove citation brackets
        text = re.sub(r"\[\s*E\d+\s*\]", "", text)
        text = re.sub(r"\[\s*chunk[_\s]*\d+\s*\]", "", text, flags=re.IGNORECASE)
        # Normalize double bold markdown (**bold**) to single (*bold*)
        text = re.sub(r"\*\*([^*]+)\*\*", r"*\1*", text)
        # Remove markdown header hashes (#, ##, ###)
        text = re.sub(r"(?m)^#{1,6}\s*", "", text)

        # Fix 4: Restrict formatter heading scrub to exact matches against known headings
        try:
            from app.knowledge.context_builder import KNOWN_SECTION_HEADINGS
            for h in KNOWN_SECTION_HEADINGS:
                text = re.sub(r'(?:\.\s*|\n\s*)(?:\d+\.\s*)?' + re.escape(h) + r'\.?\s*$', '.', text, flags=re.IGNORECASE)
        except Exception:
            pass

        paragraphs = text.split("\n\n")
        formatted_sections = []

        for section in paragraphs:
            lines = [l.strip() for l in section.split("\n") if l.strip()]
            if not lines:
                continue

            formatted_lines = []
            seen_line_keys = set()

            for line in lines:
                # Deduplication check
                norm_key = re.sub(r"[^a-z0-9]", "", line.lower())
                if norm_key in seen_line_keys and len(norm_key) > 8:
                    continue
                if any(ui_noise in line.lower() for ui_noise in ["students and new grads", "career journey paths", "job application form structure", "returnship"]):
                    continue
                seen_line_keys.add(norm_key)

                # Check if bullet line or numbered item or explicit key-value item
                is_bullet = bool(re.match(r"^(?:[•\-\*+]|\d+\.)\s+", line))
                is_kv_item = bool(re.match(r"^(?:\*?[A-Za-z0-9\s/&-]{2,30}\*?)\s*[:—\-]\s+.+$", line)) and len(line.split()) > 3

                if is_bullet:
                    # Strip raw bullet marker
                    clean_content = re.sub(r"^(?:[•\-\*+]|\d+\.)\s+", "", line).strip()
                    # Enforce *Heading:* pattern if not already bolded
                    if not clean_content.startswith("*"):
                        m = re.match(r"^([^:—\-]+)([:—\-])\s*(.+)$", clean_content)
                        if m and len(m.group(1).split()) <= 4:
                            clean_content = f"*{m.group(1).strip()}{m.group(2)}* {m.group(3).strip()}"
                    formatted_lines.append(f"• {clean_content}")
                elif is_kv_item and not line.endswith("?"):
                    # Format as structured bullet point if it looks like a feature/topic bullet
                    m = re.match(r"^(\*?[^:—\-]+\*?)([:—\-])\s*(.+)$", line)
                    if m and len(m.group(1).replace("*", "").split()) <= 4:
                        hdr = m.group(1).strip().strip("*")
                        clean_content = f"*{hdr}{m.group(2)}* {m.group(3).strip()}"
                        formatted_lines.append(f"• {clean_content}")
                    else:
                        formatted_lines.append(line)
                else:
                    formatted_lines.append(line)

            if formatted_lines:
                formatted_sections.append("\n".join(formatted_lines))

        return "\n\n".join(formatted_sections).strip()

    @classmethod
    def extract_telemetry(cls, formatted_text: str) -> Dict[str, Any]:
        """
        Extracts observability telemetry for formatted WhatsApp messages.
        """
        if not formatted_text:
            return {
                "formatting_strategy": "empty",
                "section_count": 0,
                "bullet_count": 0,
                "response_word_count": 0,
            }

        sections = [s for s in formatted_text.split("\n\n") if s.strip()]
        bullets = re.findall(r"(?m)^•\s+", formatted_text)
        words = re.findall(r"\b\w+\b", formatted_text)

        strategy = "deterministic_bullet_list" if len(bullets) > 0 else "concise_paragraph"

        return {
            "formatting_strategy": strategy,
            "section_count": len(sections),
            "bullet_count": len(bullets),
            "response_word_count": len(words),
        }

    @classmethod
    def from_answer_plan(cls, intent: str, plan_dict: Dict[str, Any]) -> str:
        """
        Converts an AnswerPlan dict or structured JSON dict to formatted WhatsApp message.
        """
        title = plan_dict.get("title", "")
        bullets = plan_dict.get("bullets", [])
        practical_focus = plan_dict.get("practical_focus", "")
        closing_question = plan_dict.get("closing_question", "")
        plain_body = plan_dict.get("answer", "") if not bullets else ""

        return cls.format_structured(
            title=title,
            bullets=bullets if isinstance(bullets, list) else [],
            practical_focus=practical_focus,
            closing_question=closing_question,
            plain_body=plain_body
        )
