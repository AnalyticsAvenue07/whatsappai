"""Side-effect-free eligibility checks for awareness email follow-ups."""

from typing import Any


_TERMINAL_CONVERSATION_STATES = {
    "DUPLICATE",
    "HISTORICAL",
    "COMPLETED",
    "INACTIVE",
    "HANDOFF_ACTIVE",
    "HANDOFF_REQUESTED",
    "PAUSED",
    "CONSULTATION",
    "ENROLLED",
}

_TERMINAL_LEAD_STATUSES = {
    "won",
    "payment received",
    "enrolled",
    "completed",
    "lost",
    "not interested",
    "dropper",
    "closed – no response",
    "closed - no response",
    "replied",
}


def awareness_ineligibility_reason(lead: Any) -> str | None:
    """Return a suppression reason, or None if the lead passes basic checks.

    This helper deliberately performs no database writes, network calls,
    canonical-lead resolution, or message sending.
    """
    if lead is None:
        return "lead_not_found"

    if bool(getattr(lead, "historical_import", False)):
        return "historical_import"

    if bool(getattr(lead, "is_duplicate", False)):
        return "duplicate_lead"

    if getattr(lead, "canonical_lead_id", None) is not None:
        return "linked_to_canonical_lead"

    if bool(getattr(lead, "opted_out", False)):
        return "opted_out"

    if bool(getattr(lead, "marketing_opted_out", False)):
        return "marketing_opted_out"

    if bool(getattr(lead, "initial_followup_sequence_stopped", False)):
        return "initial_followup_sequence_stopped"

    if bool(getattr(lead, "post_conversation_followup_stopped", False)):
        return "post_conversation_followup_stopped"

    if bool(getattr(lead, "handoff_active", False)):
        return "handoff_active"

    state = str(getattr(lead, "conversation_state", "") or "").strip().upper()
    if state in _TERMINAL_CONVERSATION_STATES:
        return "terminal_conversation_state"

    status = str(getattr(lead, "status", "") or "").strip().lower()
    if status in _TERMINAL_LEAD_STATUSES:
        return "terminal_lead_status"

    return None
