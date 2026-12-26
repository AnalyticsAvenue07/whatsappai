"""Side-effect-free eligibility checks for awareness email follow-ups."""

from typing import Any, Optional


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


def awareness_ineligibility_reason(lead: Any, db: Optional[Any] = None) -> str | None:
    """Return a suppression reason, or None if the lead passes basic checks.

    When `db` is provided, also enforces centralized channel-specific email
    marketing consent (`evaluate_lead_consent`).
    """
    if lead is None:
        return "lead_not_found"

    if bool(getattr(lead, "deleted", False)):
        return "lead_deleted"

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

    if bool(getattr(lead, "email_opted_out", False)):
        return "email_unsubscribed"

    if bool(getattr(lead, "initial_followup_sequence_stopped", False)):
        stop_reason = str(getattr(lead, "sequence_stop_reason", "") or "").strip().lower()
        # Keep email and WhatsApp follow-up states independent:
        # WhatsApp-only provider failures or WhatsApp-only opt-outs must NOT stop email awareness follow-ups.
        whatsapp_only_stop = (
            stop_reason.startswith("provider_")
            or stop_reason.startswith("greeting_")
            or stop_reason.startswith("whatsapp_")
            or stop_reason.startswith("wa_")
            or stop_reason.startswith("invalid_phone")
            or stop_reason in ("131049", "131026", "130472", "outbound_failure", "dead_letter")
        )
        if not whatsapp_only_stop:
            return "initial_followup_sequence_stopped"

    if bool(getattr(lead, "post_conversation_followup_stopped", False)):
        return "post_conversation_followup_stopped"

    if bool(getattr(lead, "handoff_active", False)):
        return "handoff_active"

    if bool(getattr(lead, "consultation_requested", False)):
        return "consultation_requested"

    state = str(getattr(lead, "conversation_state", "") or "").strip().upper()
    if state in _TERMINAL_CONVERSATION_STATES:
        return "terminal_conversation_state"

    status = str(getattr(lead, "status", "") or "").strip().lower()
    if status in _TERMINAL_LEAD_STATUSES:
        return "terminal_lead_status"

    if db is not None:
        from app.services.consent_service import evaluate_lead_consent
        consent_res = evaluate_lead_consent(db, lead, "email", lead_id=getattr(lead, "id", None))
        if not consent_res.allowed:
            return f"consent_suppressed:{consent_res.reason}"

    return None
