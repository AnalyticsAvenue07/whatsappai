"""Reconcile welcome delivery using the original communication event."""

from datetime import datetime

from sqlalchemy.orm import Session

from app import models
from app.services.followup_scheduler import FollowupScheduler
from app.services.onboarding_workflow import OnboardingWorkflow

RECIPIENT_CONFIRMED = "RECIPIENT_CONFIRMED_DELIVERY"
CONFIRMED_STATUSES = {"DELIVERED", "READ", RECIPIENT_CONFIRMED}


def reconcile_welcome_delivery(
    db: Session,
    event: models.CommunicationEvent,
    *,
    observed_at: datetime,
    request_id: str,
) -> int:
    """Project confirmed delivery onto the lead and schedule within the caller's transaction."""
    lead = (
        db.query(models.Lead)
        .filter(models.Lead.id == event.lead_id)
        .with_for_update()
        .populate_existing()
        .one()
    )
    if lead.greeting_delivered_at:
        # Any later Meta receipt can upgrade event provenance without restarting the sequence.
        if lead.whatsapp_status in CONFIRMED_STATUSES and (
            event.delivery_status == "READ"
            or lead.whatsapp_status == RECIPIENT_CONFIRMED
        ):
            lead.whatsapp_status = event.delivery_status
        return 0

    lead.greeting_delivered_at = event.delivered_at or event.read_at or observed_at
    lead.welcome_whatsapp_sent = True
    if lead.whatsapp_status != "OPTED_OUT":
        lead.whatsapp_status = event.delivery_status
    if event.sent_at:
        lead.greeting_sent_at = lead.greeting_sent_at or event.sent_at
        lead.welcome_sent_at = lead.welcome_sent_at or event.sent_at
    lead.provider_retry_blocked = False
    lead.next_retry_at = None

    count = FollowupScheduler.schedule_initial_followups(
        db, lead.id, lead.greeting_delivered_at, request_id, commit=False
    )
    has_reply, _ = OnboardingWorkflow.has_incoming_conversation_or_reply(db, lead)
    if not (
        lead.historical_import or has_reply or OnboardingWorkflow.is_closed_or_handoff(lead)
        or lead.opted_out or lead.marketing_opted_out or lead.whatsapp_opted_out
    ):
        OnboardingWorkflow.on_welcome_whatsapp_delivered(
            db, lead, wamid=event.wamid, followups_scheduled=count,
            request_id=request_id,
            delivery_status="DELIVERED" if event.delivery_status == "READ" else event.delivery_status,
        )
    return count


def record_recipient_confirmation(
    db: Session,
    *,
    lead_id: int,
    event_id: int,
    wamid: str,
    recorded_by: str,
    evidence_ref: str,
    observed_at: datetime,
) -> dict:
    """Record operator-attested receipt. No Meta request or provider fields are written."""
    if not recorded_by.strip() or not evidence_ref.strip() or not wamid.strip():
        raise ValueError("WAMID, operator and evidence reference are required")

    event = (
        db.query(models.CommunicationEvent)
        .filter_by(id=event_id, lead_id=lead_id, wamid=wamid, channel="whatsapp",
                   message_type="WELCOME_WHATSAPP")
        .with_for_update()
        .one_or_none()
    )
    if event is None:
        raise ValueError("No welcome event matches the lead, event ID and WAMID")
    if event.delivery_status in CONFIRMED_STATUSES:
        return {"status": event.delivery_status, "followups_scheduled": 0}
    if event.delivery_status not in {"HELD_FOR_QUALITY_ASSESSMENT", "ACCEPTED", "SENT"}:
        raise ValueError(f"Cannot reconcile recipient confirmation from {event.delivery_status}")

    previous_status = event.delivery_status
    event.delivery_status = RECIPIENT_CONFIRMED
    event.whatsapp_status = RECIPIENT_CONFIRMED
    request_id = f"recipient_delivery_{event_id}"
    db.add(models.AuditLog(
        event_type="WHATSAPP_RECIPIENT_CONFIRMED_DELIVERY",
        lead_id=lead_id,
        request_id=request_id,
        details={
            "event_id": event_id,
            "wamid": wamid,
            "recorded_by": recorded_by,
            "evidence_ref": evidence_ref,
            "recorded_at": observed_at.isoformat(),
            "previous_status": previous_status,
        },
    ))
    count = reconcile_welcome_delivery(db, event, observed_at=observed_at, request_id=request_id)
    return {"status": RECIPIENT_CONFIRMED, "followups_scheduled": count}
