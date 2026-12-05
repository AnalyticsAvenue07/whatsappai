"""
Message type definitions and group protection policy.

This module defines the canonical message types in the system and
enforces strict access control on the Crm Testing WhatsApp group.

POLICY
------
The "Crm Testing" group is an INTERNAL channel.

Allowed message types:
    CRM_NOTIFICATION — lead created/updated/assigned/status changed/etc.

Blocked message types (will be rejected and logged):
    WELCOME_MESSAGE  — greeting to a new lead
    AI_RESPONSE      — AI-generated response to a customer
    MANUAL_MESSAGE   — any ad-hoc message
    CUSTOMER_MESSAGE — forwarded customer content

Any code that attempts to send a blocked type to the Crm Testing group
will receive a GroupMessageViolationError and a structured log entry
tagged CRM_GROUP_VIOLATION.
"""

from __future__ import annotations

from enum import Enum


class MessageType(str, Enum):
    """Canonical message type identifiers used across the system."""

    # ── Allowed in CRM internal groups ────────────────────────────────
    CRM_NOTIFICATION = "CRM_NOTIFICATION"
    """Internal CRM events: lead_created, lead_updated, status_changed, etc."""

    HUMAN_HANDOFF_ALERT = "HUMAN_HANDOFF_ALERT"
    """Internal human handoff escalation alerts."""

    PIPELINE_FAILURE_ALERT = "PIPELINE_FAILURE_ALERT"
    """Internal system/pipeline failure notification alerts."""

    # ── BLOCKED from CRM internal groups ──────────────────────────────
    WELCOME_MESSAGE = "WELCOME_MESSAGE"
    """Initial greeting sent to a new lead's personal phone number."""

    AI_RESPONSE = "AI_RESPONSE"
    """AI-generated response to an inbound customer message."""

    MANUAL_MESSAGE = "MANUAL_MESSAGE"
    """Any manually composed ad-hoc message."""

    CUSTOMER_MESSAGE = "CUSTOMER_MESSAGE"
    """Forwarded or relayed content from a customer."""


# ── Group protection policy ────────────────────────────────────────────────

ALLOWED_GROUP_MESSAGE_TYPES: frozenset[MessageType] = frozenset(
    {
        MessageType.CRM_NOTIFICATION,
        MessageType.HUMAN_HANDOFF_ALERT,
        MessageType.PIPELINE_FAILURE_ALERT,
    }
)
"""Only these types may be delivered to the Crm Testing group."""

BLOCKED_GROUP_MESSAGE_TYPES: frozenset[MessageType] = frozenset(
    {
        MessageType.WELCOME_MESSAGE,
        MessageType.AI_RESPONSE,
        MessageType.MANUAL_MESSAGE,
        MessageType.CUSTOMER_MESSAGE,
    }
)
"""These types are rejected if the destination is the Crm Testing group."""


class GroupMessageViolationError(Exception):
    """
    Raised when a caller attempts to send a blocked message type
    to the Crm Testing protected group.
    """

    def __init__(
        self,
        group_name: str,
        message_type: MessageType,
    ) -> None:
        self.group_name = group_name
        self.message_type = message_type
        super().__init__(
            f"BLOCKED: message_type={message_type.value!r} is not allowed "
            f"in protected group {group_name!r}. "
            f"Only {[t.value for t in ALLOWED_GROUP_MESSAGE_TYPES]} are permitted."
        )


class BridgeRouteNotFoundError(Exception):
    """Raised when the bridge route (like /send) is not found (404)."""
    pass


class BridgeGroupNotFoundError(Exception):
    """Raised when the WhatsApp group name cannot be resolved to a group JID (404)."""
    pass


class BridgePayloadValidationError(Exception):
    """Raised when payload validation fails at the bridge (400)."""
    pass


class BridgeAuthSessionError(Exception):
    """Raised when the WhatsApp bridge is not connected or has auth/session failures (503/401)."""
    pass


class BridgeBaileysSendError(Exception):
    """Raised when Baileys fails to send the message (500)."""
    pass


class OutboundPolicyViolationError(Exception):
    """Raised when an outbound message violates the Centralized Outbound Policy."""

    def __init__(self, recipient: str, reason: str) -> None:
        self.recipient = recipient
        self.reason = reason
        super().__init__(f"Outbound Policy Violation for recipient '{recipient}': {reason}")


