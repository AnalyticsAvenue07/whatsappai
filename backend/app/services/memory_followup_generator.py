"""
memory_followup_generator.py — Memory-Grounded Follow-Up Generator.

Generates personalized, truthful, and helpful follow-up messages based strictly on
real conversation history and multi-level memory.

Safety & Compliance Rules:
1. Grounded: Never hallucinates prior statements, fake questions, or unstated interests.
2. Honest: Strictly prohibits fake urgency, fake discounts, fake seat scarcity, or salary guarantees.
3. Concise: 1 to 2 short sentences + 1 clear next-step question.
4. Meta 24h Window Compliant:
   - Window OPEN: Generates personalized conversational text.
   - Window CLOSED: Selects an approved Meta template and provides strictly matching parameters.
"""

from __future__ import annotations

import logging
import re
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone

from app import models
from app.config import settings
from app.utils.comm_utils import normalize_name

logger = logging.getLogger(__name__)

# Strict prompt for Groq LLM generation when 24h window is open
_MEMORY_FOLLOWUP_SYSTEM_PROMPT = """You are Avy, the Senior Admissions Advisor at Analytics Avenue.
Your task is to write a warm, helpful, and concise follow-up WhatsApp message to a candidate who had a previous conversation with you.

STRICT CONSTRAINTS:
1. Length: Exactly 1 to 2 sentences, followed by 1 simple question. Maximum 40 words.
2. Tone: Warm, human, helpful, and consultative. Limited emojis (max 1).
3. Grounding: Reference ONLY the candidate's actual discussed topic, question, or background provided in context. Never invent past discussions.
4. PROHIBITED - DO NOT USE:
   - Fake urgency ("only 2 seats left", "hurry up", "deadline today")
   - Fake discounts or promotional price gimmicks
   - Guaranteed salary figures or guaranteed placement claims
   - Long introductory greetings (they already know you)
   - Technical jargon dumps
5. Objective: Gently re-engage the candidate and offer guidance on their specific program or next steps.

Output ONLY the exact message text to send to the candidate. No quotes, no markdown headers."""


class MemoryFollowupGenerator:
    """
    Extracts structured memory context and produces safe, personalized follow-up outreach.
    """

    @classmethod
    def extract_context(cls, lead: models.Lead) -> Dict[str, Any]:
        """
        Extracts structured context from multi-level memory (lead.memory_v2 and topic_tracker).
        Ensures we extract meaningful substance rather than empty affirmations like 'Yes' or 'Okay'.
        """
        display_name = normalize_name(lead.name) if lead and lead.name else "there"
        mem = getattr(lead, "memory_v2", {}) or {}
        if not isinstance(mem, dict):
            mem = {}

        raw_data = getattr(lead, "data", {}) or {}
        if not isinstance(raw_data, dict):
            raw_data = {}

        topic_tracker = raw_data.get("topic_tracker", {}) or {}

        # 1. Resolve Active Program / Topic
        active_topic = (
            topic_tracker.get("active_topic")
            or topic_tracker.get("active_program")
            or mem.get("episodic", {}).get("preferred_course")
            or mem.get("semantic", {}).get("topic")
            or "Data & AI Programs"
        )

        # 2. Extract Substantive User Question (skip bare affirmations like 'yes', 'ok', 'sure')
        last_question = mem.get("semantic", {}).get("last_question") or ""
        short_term_turns = mem.get("short_term", {}).get("turns", [])
        if not last_question and short_term_turns:
            for turn in reversed(short_term_turns):
                if turn.get("role") == "user":
                    content = turn.get("content", "").strip()
                    # Filter out short trivial responses
                    if len(content.split()) > 2 and not re.match(r"^(yes|no|ok|okay|sure|thanks|thank you|hi|hello)$", content, re.IGNORECASE):
                        last_question = content
                        break

        # 3. Extract Summary / Last Answer
        conversation_summary = (
            mem.get("semantic", {}).get("summary")
            or mem.get("episodic", {}).get("notes", [""])[-1]
            or ""
        )

        # 4. Extract Background
        background = mem.get("episodic", {}).get("background") or ""
        goals = mem.get("episodic", {}).get("goals", [])

        return {
            "name": display_name,
            "active_topic": active_topic,
            "last_question": last_question,
            "conversation_summary": conversation_summary,
            "background": background,
            "goals": goals,
            "turn_count": len(short_term_turns),
        }

    @classmethod
    def has_sufficient_context(cls, lead: models.Lead) -> bool:
        """
        Verifies that enough conversation context exists to produce a meaningful follow-up.
        """
        ctx = cls.extract_context(lead)
        # Sufficient if at least 1 turn occurred and a real topic or question was identified
        if ctx["turn_count"] >= 1 and (ctx["active_topic"] != "Data & AI Programs" or ctx["last_question"]):
            return True
        return False

    @classmethod
    async def generate_message(
        cls,
        lead: models.Lead,
        request_id: str,
        is_window_open: bool,
    ) -> Dict[str, Any]:
        """
        Generates follow-up content appropriate for the 24h Meta session window state.

        Returns:
          Dict with keys:
            - `transport_mode`: 'text' | 'template'
            - `message`: str (for free text)
            - `template_name`: str (for template send)
            - `template_params`: List[str] (for template send)
        """
        ctx = cls.extract_context(lead)
        lead_name = ctx["name"]
        topic = ctx["active_topic"]

        # ── CLOSED WINDOW PATH: Must use approved Meta template ───────────────
        if not is_window_open:
            template_name = getattr(settings, "META_MEMORY_FOLLOWUP_TEMPLATE", "aa_freshlead_day2_followup")
            logger.info(
                f"[{request_id}] MEMORY_FOLLOWUP_CLOSED_WINDOW | "
                f"lead_id={lead.id} | template={template_name} | params=[{lead_name}]"
            )
            return {
                "transport_mode": "template",
                "template_name": template_name,
                "template_params": [lead_name],
                "message": f"Template: {template_name}",
            }

        # ── OPEN WINDOW PATH: Generate grounded contextual text ───────────────
        if not cls.has_sufficient_context(lead):
            # Safe generic fallback
            fallback_text = f"Hi {lead_name} 👋 Just checking in — would you like any help exploring our program details or choosing the right learning path?"
            return {
                "transport_mode": "text",
                "message": fallback_text,
            }

        # Call Groq LLM with strictly bounded context
        user_prompt = f"""Candidate Name: {lead_name}
Discussed Program/Topic: {topic}
Candidate Question: {ctx['last_question'] or 'Discussed program details'}
Previous Discussion Summary: {ctx['conversation_summary'] or 'Inquired about curriculum and career options'}
Candidate Background: {ctx['background'] or 'Aspiring professional'}"""

        try:
            from app.services.ai_service import _get_async_groq_client
            client = _get_async_groq_client()
            if client:
                resp = await client.chat.completions.create(
                    model=settings.GROQ_MODEL,
                    messages=[
                        {"role": "system", "content": _MEMORY_FOLLOWUP_SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                    max_tokens=100,
                    temperature=0.3,
                )
                generated_text = resp.choices[0].message.content.strip()

                # Run customer response safety validator
                from app.services.customer_response_validator import CustomerResponseValidator
                val_res = CustomerResponseValidator.validate(generated_text)
                if val_res.is_safe:
                    clean_msg = val_res.stripped_response or generated_text
                    logger.info(
                        f"[{request_id}] MEMORY_FOLLOWUP_GENERATED | "
                        f"lead_id={lead.id} | topic={topic!r} | preview={clean_msg[:60]!r}"
                    )
                    return {
                        "transport_mode": "text",
                        "message": clean_msg,
                    }
                else:
                    logger.warning(
                        f"[{request_id}] MEMORY_FOLLOWUP_VALIDATION_FAILED | "
                        f"reason={val_res.reason} | falling back to safe deterministic text"
                    )
        except Exception as err:
            logger.error(f"[{request_id}] MEMORY_FOLLOWUP_LLM_ERROR | error={err}")

        # Deterministic grounded fallback
        deterministic_msg = f"Hi {lead_name} 👋 Just following up on the {topic} details we discussed. Would you like me to guide you through the curriculum, project options, or next steps?"
        return {
            "transport_mode": "text",
            "message": deterministic_msg,
        }
