"""
notification_router.py — Centralized CRM WhatsApp Notification Routing.

Manages routing logic for internal CRM WhatsApp group notifications:
  • NEW_LEAD                   → "Crm Testing"  (dedicated fresh-lead group, 5-minute pacing)
  • LEAD_REPLY / CANDIDATE_REPLY → "Crm Updates"  (short 2-5 line consultant update)
  • CONSULTATION_REQUEST        → "Crm Updates"  (actionable consultation alert)
  • HIGH_INTEREST               → "Crm Updates"  (buying signal alert)
  • HUMAN_HANDOFF               → "Crm Updates"  (complaint/escalation/QA failure alert)
  • PIPELINE_FAILURE_HANDOFF    → "Crm Updates"  (actionable system failure alert)
"""

from __future__ import annotations

import logging
from enum import Enum
from typing import Any, Dict, Optional, Union

from app.config import settings

logger = logging.getLogger(__name__)


class CRMNotificationType(str, Enum):
    """Enumeration of internal CRM WhatsApp notification types."""
    NEW_LEAD = "NEW_LEAD"
    CONVERSATION_STARTED = "CONVERSATION_STARTED"
    LEAD_REPLY = "LEAD_REPLY"
    CONSULTATION_REQUEST = "CONSULTATION_REQUEST"
    HIGH_INTEREST = "HIGH_INTEREST"
    HUMAN_HANDOFF = "HUMAN_HANDOFF"
    PIPELINE_FAILURE_HANDOFF = "PIPELINE_FAILURE_HANDOFF"


# ── Canonical destinations mapping ─────────────────────────────────────────────
_FRESH_LEAD_TYPES = {
    CRMNotificationType.NEW_LEAD,
    "NEW_LEAD",
    "FRESH_LEAD",
    "LEAD_CREATED",
    "NEW_INBOUND_LEAD",
}

_UPDATES_TYPES = {
    CRMNotificationType.CONVERSATION_STARTED,
    "CONVERSATION_STARTED",
    "CONVERSATION_START",
    CRMNotificationType.LEAD_REPLY,
    "LEAD_REPLY",
    "CANDIDATE_REPLY",
    "CONVERSATION_UPDATE",
    CRMNotificationType.CONSULTATION_REQUEST,
    "CONSULTATION_REQUEST",
    "CONSULTATION",
    "CONSULTATION_REQUESTED",
    CRMNotificationType.HIGH_INTEREST,
    "HIGH_INTEREST",
    "STRONG_INTEREST",
    "STRONG_INTEREST_SIGNAL",
    CRMNotificationType.HUMAN_HANDOFF,
    "HUMAN_HANDOFF",
    "HANDOFF",
    "HANDOFF_ALERT",
    "ESCALATION",
    "CUSTOMER_COMPLAINT",
    CRMNotificationType.PIPELINE_FAILURE_HANDOFF,
    "PIPELINE_FAILURE_HANDOFF",
    "PIPELINE_FAILURE",
    "PIPELINE_FAILURE_ALERT",
}


def resolve_crm_notification_group(notification_type: Union[CRMNotificationType, str]) -> str:
    """
    Resolve target WhatsApp group for a given CRM notification type.
    
    Returns:
        settings.CRM_NEW_LEAD_GROUP ("Crm Testing") for genuine new/fresh leads.
        settings.CRM_UPDATES_GROUP ("Crm Updates") for replies, consultations, handoffs, and alerts.
    """
    raw_key = notification_type.value if isinstance(notification_type, CRMNotificationType) else str(notification_type)
    key_upper = raw_key.strip().upper()

    if key_upper in _FRESH_LEAD_TYPES:
        return settings.CRM_NEW_LEAD_GROUP

    if key_upper in _UPDATES_TYPES:
        return settings.CRM_UPDATES_GROUP

    # Fallback to Crm Updates for any conversation or operational update
    logger.warning(
        f"UNKNOWN_CRM_NOTIFICATION_TYPE | type={notification_type!r} | "
        f"defaulting_to={settings.CRM_UPDATES_GROUP!r}"
    )
    return settings.CRM_UPDATES_GROUP


def get_notification_correlation_id(
    notification_type: Union[CRMNotificationType, str],
    lead_id: Any,
    suffix: Optional[str] = None
) -> str:
    """
    Generate a standardized correlation ID based on notification type and lead ID.
    
    Examples:
      - newlead:101
      - conv_start:101
      - reply:101:msg_456
      - consultation:101:req_789
      - handoff:101:evt_123
    """
    raw_key = notification_type.value if isinstance(notification_type, CRMNotificationType) else str(notification_type)
    key_upper = raw_key.strip().upper()
    lid = str(lead_id) if lead_id is not None else "unknown"

    if key_upper in _FRESH_LEAD_TYPES:
        prefix = "newlead"
    elif key_upper in (CRMNotificationType.CONVERSATION_STARTED, "CONVERSATION_STARTED", "CONVERSATION_START"):
        prefix = "conv_start"
    elif key_upper in (CRMNotificationType.LEAD_REPLY, "LEAD_REPLY", "CANDIDATE_REPLY", "CONVERSATION_UPDATE"):
        prefix = "reply"
    elif key_upper in (CRMNotificationType.CONSULTATION_REQUEST, "CONSULTATION_REQUEST", "CONSULTATION", "CONSULTATION_REQUESTED"):
        prefix = "consultation"
    elif key_upper in (CRMNotificationType.HIGH_INTEREST, "HIGH_INTEREST", "STRONG_INTEREST", "STRONG_INTEREST_SIGNAL"):
        prefix = "interest"
    elif key_upper in (CRMNotificationType.PIPELINE_FAILURE_HANDOFF, "PIPELINE_FAILURE_HANDOFF", "PIPELINE_FAILURE"):
        prefix = "failure"
    else:
        prefix = "handoff"

    if suffix:
        clean_suffix = str(suffix).strip()
        # Avoid duplicate prefixes if suffix already formatted
        if clean_suffix.startswith(f"{prefix}:"):
            return clean_suffix
        return f"{prefix}:{lid}:{clean_suffix}"
    return f"{prefix}:{lid}"


def log_crm_routing(
    notification_type: Union[CRMNotificationType, str],
    destination: str,
    lead_id: Any,
    correlation_id: str,
    extra: Optional[Dict[str, Any]] = None
) -> None:
    """Emit structured log for notification routing decision."""
    nt = notification_type.value if isinstance(notification_type, CRMNotificationType) else str(notification_type)
    extra_str = f" | {extra}" if extra else ""
    logger.info(
        f"CRM_NOTIFICATION_ROUTING | notification_type={nt} | destination={destination} | "
        f"lead_id={lead_id} | correlation_id={correlation_id}{extra_str}"
    )


def format_conversation_started_notification(
    lead_name: str,
    phone: str,
    email: Optional[str] = None,
    program_or_topic: str = "Analytics Avenue Programs",
    latest_message: str = "N/A",
    intent: str = "Candidate Inquiry",
    action: str = "Continue the conversation and assist the candidate.",
) -> str:
    """Format concise ONE-TIME conversation started notification for Crm Updates."""
    email_line = f"📧 *Email:*    {email}\n" if email else ""
    clean_preview = latest_message.strip().replace("\n", " ")[:200]
    return (
        f"🔔 *CONVERSATION STARTED*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"👤 *Name:*    {lead_name}\n"
        f"📱 *Phone:*   {phone}\n"
        f"{email_line}"
        f"📚 *Program / Topic:* {program_or_topic}\n"
        f"💬 *First Message:* {clean_preview}\n"
        f"🎯 *Current Intent:* {intent}\n\n"
        f"📌 *Action:*\n"
        f"{action}"
    )


def format_candidate_reply_notification(
    lead_name: str,
    phone: str,
    email: Optional[str] = None,
    program_or_topic: str = "Analytics Avenue Programs",
    latest_message: str = "N/A",
    intent: str = "Candidate Inquiry",
    action: str = "Continue the conversation and assist with the candidate's question.",
) -> str:
    """Format concise candidate reply notification for Crm Updates (approx 3-6 short lines)."""
    return format_conversation_started_notification(
        lead_name=lead_name,
        phone=phone,
        email=email,
        program_or_topic=program_or_topic,
        latest_message=latest_message,
        intent=intent,
        action=action,
    )

