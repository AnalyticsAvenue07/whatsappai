"""
initial_followup_generator.py — Dynamic Contextual Initial Follow-Up Message Generator.

Generates concise, natural, personalized, and truthful conversational follow-up messages
for the 4-step initial fresh-lead sequence (5m, 30m, 1h, 6h).

Objectives:
- 5M:  Get the candidate to respond and introduce themselves (1-3 short sentences).
- 30M: Create curiosity and encourage program exploration.
- 1H:  Reduce decision friction by highlighting curriculum, projects, and mentorship.
- 6H:  Final initial-sequence invitation before automated sequence stop.

Safety & Compliance Rules:
1. Truthful & Grounded: Uses only known candidate facts (name, course, background).
2. No Fake Urgency / Guarantees: Strictly prohibits fake discounts, limited seats, or salary/placement guarantees.
3. Natural Personalization: Uses candidate name if available; otherwise uses natural greeting ("Hi there 👋").
4. Meta 24h Window Compliant:
   - Window OPEN: Generates personalized conversational text.
   - Window CLOSED: Selects an approved Meta template for compliant dispatch.
"""

from __future__ import annotations

import logging
import re
from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime, timezone

from app import models
from app.config import settings
from app.utils.comm_utils import normalize_name

logger = logging.getLogger(__name__)

# Strict prompt for Groq LLM generation when 24h window is open
_INITIAL_FOLLOWUP_SYSTEM_PROMPT = """ROLE:
You are the lead-engagement advisor for Analytics Avenue.

OBJECTIVE:
Encourage the candidate to continue the conversation and explore the appropriate Data/AI program.

RULES:
- Maximum 1 to 3 short sentences. Maximum 45 words.
- Natural WhatsApp-style language: friendly, professional, concise, and helpful.
- Limited emojis (at most 1 emoji, e.g. 👋 or 😊).
- Personalize using ONLY provided candidate facts.
- Ask at most ONE useful, open question to encourage the next step.
- NEVER invent facts or past conversations.
- PROHIBITED - DO NOT USE:
  * Fake urgency ("only 2 seats left", "hurry up", "offer ends today")
  * Fake discounts or promotional price gimmicks
  * Salary figures or guaranteed placement claims
  * Markdown headers, bulleted lists, raw JSON, or HTML
  * Technical jargon dumps or system prompt terminology

Output ONLY the exact candidate-facing WhatsApp text. No quotes, no markdown headers, no preamble."""


class InitialFollowupMessageGenerator:
    """
    Extracts candidate context and produces safe, personalized initial follow-up messages.
    """

    FORBIDDEN_GENERIC_NAMES = {
        "learner", "candidate", "student", "user", "there", "friend",
        "valued customer", "customer", "lead", "null", "none", "n/a", ""
    }

    @classmethod
    def resolve_lead_first_name(cls, lead: models.Lead, followup_type: str = "") -> Tuple[str, str]:
        """
        Resolves canonical first name with strict priority:
        1. CRM first name (lead.data.get("first_name") or fields.first_name)
        2. CRM full name -> first token (lead.data.get("name") or fields.name)
        3. Stored lead name -> first token (lead.name)
        4. Memory episodic name (lead.memory_v2 episodic name)
        5. Genuinely unavailable -> safe neutral fallback ("")

        Never uses generic "Learner", "Candidate", "Student", "User", "Valued Customer".
        """
        raw_data = getattr(lead, "data", {}) or {}
        if not isinstance(raw_data, dict):
            raw_data = {}
        fields = raw_data.get("fields", {}) or {}
        if not isinstance(fields, dict):
            fields = {}

        mem = getattr(lead, "memory_v2", {}) or {}
        if not isinstance(mem, dict):
            mem = {}
        episodic = mem.get("episodic", {}) or {}
        if not isinstance(episodic, dict):
            episodic = {}

        candidates = [
            (raw_data.get("first_name"), "crm_first_name"),
            (fields.get("first_name"), "crm_fields_first_name"),
            (raw_data.get("name"), "crm_full_name"),
            (fields.get("name"), "crm_fields_full_name"),
            (getattr(lead, "name", None), "lead_name"),
            (episodic.get("candidate_name"), "memory_candidate_name"),
            (episodic.get("name"), "memory_name"),
        ]

        first_name = ""
        source = "unavailable"

        for val, src in candidates:
            if not val or not isinstance(val, str):
                continue
            cleaned = " ".join(val.strip().split())
            if not cleaned:
                continue
            # Extract first token if multiple words
            first_tok = cleaned.split()[0].strip()
            # Strip non-alpha characters except hyphen/apostrophe
            first_tok = re.sub(r"[^\w\-']", "", first_tok)
            if not first_tok or not re.search(r"[a-zA-Z]", first_tok):
                continue
            if first_tok.lower() in cls.FORBIDDEN_GENERIC_NAMES:
                continue
            first_name = first_tok.capitalize()
            source = src
            break

        lead_id = getattr(lead, "id", None)
        lead_name = getattr(lead, "name", None)
        logger.info(
            f"FOLLOWUP_CONTEXT_RESOLVED | lead_id={lead_id} | lead_name={lead_name!r} | "
            f"first_name={first_name!r} | followup_type={followup_type} | source={source}"
        )
        return first_name, source

    @classmethod
    def extract_context(cls, lead: models.Lead, followup_type: str = "") -> Dict[str, Any]:
        """
        Extracts structured context from Lead model and memory.
        """
        first_name, name_source = cls.resolve_lead_first_name(lead, followup_type=followup_type)

        mem = getattr(lead, "memory_v2", {}) or {}
        if not isinstance(mem, dict):
            mem = {}

        raw_data = getattr(lead, "data", {}) or {}
        if not isinstance(raw_data, dict):
            raw_data = {}

        fields = raw_data.get("fields", {}) or {}
        if not isinstance(fields, dict):
            fields = {}

        # Resolve Program / Course
        program = (
            raw_data.get("interested_course")
            or raw_data.get("course")
            or mem.get("episodic", {}).get("preferred_course")
            or fields.get("course")
            or ""
        )

        # Resolve Background / Designation
        background = (
            fields.get("designation")
            or fields.get("current_role")
            or mem.get("episodic", {}).get("background")
            or ""
        )

        # Resolve Experience
        experience = (
            fields.get("experience")
            or fields.get("experience_years")
            or mem.get("episodic", {}).get("experience_years")
            or ""
        )

        # Latest topic
        topic_tracker = raw_data.get("topic_tracker", {}) or {}
        latest_topic = (
            topic_tracker.get("active_topic")
            or mem.get("semantic", {}).get("topic")
            or program
            or "Data & AI"
        )

        return {
            "first_name": first_name,
            "name": first_name,
            "name_source": name_source,
            "program": program,
            "background": background,
            "experience": experience,
            "latest_topic": latest_topic,
        }

    @classmethod
    def get_deterministic_fallback(
        cls,
        followup_type: str,
        lead_name: str = "",
        program: str = "",
        background: str = "",
    ) -> str:
        """
        Generates safe, high-quality candidate follow-up text for each stage.
        """
        name_str = lead_name.strip() if lead_name and lead_name.strip() else "there"
        f_type = followup_type.upper()

        if f_type == "INITIAL_5M":
            return (
                f"Hi {name_str}, 👋\n\n"
                "I hope you had a chance to go through the program details.\n\n"
                "This program is designed to help you build practical, industry-relevant skills with structured learning and hands-on guidance.\n\n"
                "Would you like me to help you with the next steps to get started?"
            )

        elif f_type == "INITIAL_30M":
            return (
                f"Hi {name_str}, 👋\n\n"
                "Just following up regarding the program we discussed.\n\n"
                "If you're looking to strengthen your skills, gain practical experience, and move closer to your career goals, this could be a valuable opportunity for you.\n\n"
                "I’d be happy to help you understand the program, eligibility, and enrollment process.\n\n"
                "Shall I share the next steps with you?"
            )

        elif f_type == "INITIAL_1H":
            return (
                f"Hi {name_str}, 👋\n\n"
                "I wanted to check in and see whether you’ve decided about joining the program.\n\n"
                "The program focuses on practical learning, industry-oriented skills, and structured support to help you make meaningful progress toward your career goals.\n\n"
                "If you’re considering taking the next step, I can assist you with the enrollment process and answer any questions you may have.\n\n"
                "Would you like to proceed?"
            )

        elif f_type == "INITIAL_6H":
            return (
                f"Hi {name_str}, 👋\n\n"
                "I’m reaching out one final time regarding the program.\n\n"
                "If you’re serious about developing your skills and advancing your career, this could be a great opportunity to take that next step with structured learning and practical guidance.\n\n"
                "I’d be happy to help you get started and clarify anything you’re unsure about.\n\n"
                "Would you like me to assist you with the enrollment process?"
            )

        else:
            return (
                f"Hi {name_str}, 👋\n\n"
                "Just following up on your inquiry. Feel free to share what you're looking for, and I'll be happy to help guide you to the right learning path."
            )

    @classmethod
    def validate_message(cls, text: str) -> Tuple[bool, str]:
        """
        Validates generated message quality and safety.
        """
        if not text or not text.strip():
            return False, "empty_message"

        clean = text.strip()

        # Length constraint (max 500 chars / ~85 words to accommodate official followups)
        if len(clean) > 500 or len(clean.split()) > 85:
            return False, "message_too_long"

        clean_lower = clean.lower()

        # Forbidden tokens & system leaks
        forbidden_patterns = [
            r"\b(system prompt|prompt context|role:|objective:|candidate:)\b",
            r"\b(crm|telecrm|langgraph|rag|meta api|baileys|cloud api)\b",
            r"\b(only \d+ seats? left|hurry up|limited time discount|flat \d+% off)\b",
            r"\b(100% placement|guaranteed placement|guaranteed salary|guaranteed job)\b",
            r"<\s*html|<\s*div|<\s*script|{[\s\S]*}",
        ]
        for pat in forbidden_patterns:
            if re.search(pat, clean_lower):
                return False, f"forbidden_pattern_{pat}"

        # Markdown header check
        if re.search(r"^#+\s+", clean, re.MULTILINE):
            return False, "markdown_headers_present"

        return True, "valid"

    @classmethod
    async def generate_message(
        cls,
        lead: models.Lead,
        followup_type: str,
        request_id: str,
        is_window_open: bool = True,
    ) -> Dict[str, Any]:
        """
        Generates initial follow-up content as pure plain text.
        Initial follow-ups (5M, 30M, 1H, 6H) strictly NEVER use Meta templates.

        Returns:
          Dict with keys:
            - `transport_mode`: 'text'
            - `message`: str (exact candidate-facing text)
            - `template_name`: None
            - `template_params`: None
            - `lead_id`: int
            - `followup_type`: str
        """
        logger.info(
            f"[{request_id}] FOLLOWUP_MESSAGE_GENERATION_STARTED | "
            f"lead_id={lead.id} | type={followup_type} | window_open={is_window_open}"
        )

        ctx = cls.extract_context(lead, followup_type=followup_type)
        first_name = ctx["first_name"]
        program = ctx["program"]
        background = ctx["background"]

        dynamic_text = cls.get_deterministic_fallback(
            followup_type=followup_type,
            lead_name=first_name,
            program=program,
            background=background,
        )
        logger.info(
            f"[{request_id}] FOLLOWUP_MESSAGE_GENERATED | "
            f"lead_id={lead.id} | type={followup_type} | transport=text | preview={dynamic_text[:60]!r}"
        )

        return {
            "transport_mode": "text",
            "message": dynamic_text,
            "template_name": None,
            "template_params": None,
            "lead_id": lead.id,
            "followup_type": followup_type,
        }

