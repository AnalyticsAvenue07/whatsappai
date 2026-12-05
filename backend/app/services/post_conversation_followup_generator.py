"""
post_conversation_followup_generator.py — Post-Conversation Consultant Re-Engagement Message Generator.

Generates concise, professional, truthful, and conversion-oriented follow-up messages
for candidate conversations that previously had real interaction and have now stopped:
  1. POST_CONVERSATION_15M (stopped_at + 15m): First consultant availability check
  2. POST_CONVERSATION_1H  (stopped_at + 1h):  Second consultant re-engagement

Meta 24h Window Rules:
  - Window OPEN: Sends free-form contextual re-engagement text.
  - Window CLOSED: Selects an approved Meta template (e.g. aa_freshlead_day1_followup / aa_freshlead_day2_followup).
"""

from __future__ import annotations

import logging
from typing import Dict, Any, List, Optional

from app import models
from app.config import settings
from app.utils.comm_utils import normalize_name

logger = logging.getLogger(__name__)

# Preferred canonical messages
POST_CONVERSATION_15M_MESSAGE = (
    "For a detailed discussion, I can connect you with our Chief Data Scientist panel. "
    "Shall I check their availability for you?"
)

POST_CONVERSATION_1H_MESSAGE = (
    "If you'd like a more detailed discussion, I can connect you with our Chief Data Scientist panel. "
    "Would you like me to check their availability?"
)


class PostConversationFollowupGenerator:
    """
    Generates post-conversation consultant follow-up messages respecting Meta 24h session rules.
    """

    @classmethod
    def generate_message(
        cls,
        lead: models.Lead,
        followup_type: str,
        request_id: str,
        is_window_open: bool = False,
    ) -> Dict[str, Any]:
        """
        Produces either free-form text (window open) or an approved template (window closed).
        """
        raw_name = getattr(lead, "name", "") or ""
        cleaned_name = normalize_name(raw_name) if raw_name else ""
        if cleaned_name.lower() in ("learner", "student", "candidate", "user", "there", ""):
            display_name = "there"
        else:
            display_name = cleaned_name

        if is_window_open:
            if followup_type == "POST_CONVERSATION_15M":
                msg = POST_CONVERSATION_15M_MESSAGE
            elif followup_type == "POST_CONVERSATION_1H":
                msg = POST_CONVERSATION_1H_MESSAGE
            else:
                msg = POST_CONVERSATION_15M_MESSAGE

            logger.info(
                f"[{request_id}] POST_CONVERSATION_MSG_GENERATED | lead_id={lead.id} | "
                f"type={followup_type} | transport=text | window_open=True"
            )
            return {
                "transport_mode": "text",
                "message": msg,
                "template_name": None,
                "template_params": [],
            }
        else:
            # Meta session window closed -> select approved Meta template
            if followup_type == "POST_CONVERSATION_15M":
                tmpl_name = getattr(settings, "META_POST_CONVERSATION_15M_TEMPLATE", "aa_freshlead_day1_followup")
                from app.services.whatsapp_templates import extract_template_params_for_lead
                tmpl_params = extract_template_params_for_lead("post_conversation_15m", lead)
            elif followup_type == "POST_CONVERSATION_1H":
                tmpl_name = getattr(settings, "META_POST_CONVERSATION_1H_TEMPLATE", "aa_freshlead_day2_followup")
                from app.services.whatsapp_templates import extract_template_params_for_lead
                tmpl_params = extract_template_params_for_lead("post_conversation_1h", lead)
            else:
                tmpl_name = getattr(settings, "META_POST_CONVERSATION_15M_TEMPLATE", "aa_freshlead_day1_followup")
                tmpl_params = [display_name]

            logger.info(
                f"[{request_id}] POST_CONVERSATION_TEMPLATE_SELECTED | lead_id={lead.id} | "
                f"type={followup_type} | template={tmpl_name} | window_open=False"
            )
            return {
                "transport_mode": "template",
                "message": f"Meta Template: {tmpl_name}",
                "template_name": tmpl_name,
                "template_params": tmpl_params,
            }
