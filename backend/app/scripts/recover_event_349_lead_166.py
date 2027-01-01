"""
recover_event_349_lead_166.py — Idempotent recovery for communication event 349 (lead 166)
========================================================================================
Live production lead 166 successfully submitted ``aa_freshlead_welcome_v1`` to Meta,
returning WAMID:

    wamid.HBgMOTE5MDI1Mjc5NTQ3FQIAERgSRUZDRDVDMTRGMzhDNzBCMjFDAA==

but PostgreSQL raised ``StringDataRightTruncation`` because
``communication_events.delivery_status`` was ``VARCHAR(20)`` while
``HELD_FOR_QUALITY_ASSESSMENT`` is 27 characters.

This script safely and idempotently reconciles the database WITHOUT calling Meta
and WITHOUT resending any message:
  1. Verifies/applies the VARCHAR(64) status column migration (on --apply).
  2. Binds the existing WAMID to communication_events row 349 and sets
     ``HELD_FOR_QUALITY_ASSESSMENT`` monotonically (never downgrades a later
     SENT / DELIVERED / READ / provider-code FAILED webhook state).
  3. Updates lead 166 (``welcome_whatsapp_sent=True``, ``whatsapp_status``,
     workflow stage, clears truncation error).
  4. Marks any non-terminal ``lead_communication_queue`` row for lead 166 as
     ``COMPLETED`` so background workers NEVER retry/resend the template.
  5. Ensures a single outgoing ``conversations`` row exists for the WAMID.

Usage (from backend/ directory, dry-run by default):
    python -m app.scripts.recover_event_349_lead_166
    python -m app.scripts.recover_event_349_lead_166 --apply
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Optional

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app import models
from app.database_migration import apply_migrations, verify_live_schema
from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

DEFAULT_LEAD_ID = 166
DEFAULT_EVENT_ID = 349
DEFAULT_WAMID = "wamid.HBgMOTE5MDI1Mjc5NTQ3FQIAERgSRUZDRDVDMTRGMzhDNzBCMjFDAA=="
DEFAULT_TEMPLATE_NAME = "aa_freshlead_welcome_v1"
DEFAULT_DELIVERY_STATUS = "HELD_FOR_QUALITY_ASSESSMENT"
DEFAULT_PROVIDER_STATUS = "held_for_quality_assessment"

_STATUS_RANK = {
    "QUEUED": 0,
    "PENDING": 0,
    "PROCESSING": 0,
    "SCHEDULED": 0,
    "RETRY_QUEUED": 0,
    "UNCERTAIN_TIMEOUT": 0,
    "FAILED": 0,
    "ACCEPTED": 1,
    "HELD_FOR_QUALITY_ASSESSMENT": 1,
    "SENT": 2,
    "RECIPIENT_CONFIRMED_DELIVERY": 3,
    "DELIVERED": 3,
    "READ": 4,
}


def recover_event(
    db: Session,
    *,
    lead_id: int = DEFAULT_LEAD_ID,
    event_id: int = DEFAULT_EVENT_ID,
    wamid: str = DEFAULT_WAMID,
    template_name: str = DEFAULT_TEMPLATE_NAME,
    delivery_status: str = DEFAULT_DELIVERY_STATUS,
    provider_status: str = DEFAULT_PROVIDER_STATUS,
    apply: bool = False,
) -> Dict[str, Any]:
    """
    Idempotently recover a Meta-accepted CommunicationEvent in the given DB session.
    NEVER imports or calls any Meta/WhatsApp/SMTP/TeleCRM client.
    """
    result: Dict[str, Any] = {
        "lead_id": lead_id,
        "event_id": event_id,
        "wamid": wamid,
        "apply": apply,
        "actions": [],
        "skipped_reason": None,
        "meta_api_called": False,
    }

    lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()
    if not lead:
        raise ValueError(f"Lead id={lead_id} not found")

    event = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == event_id).first()
    if not event:
        raise ValueError(f"CommunicationEvent id={event_id} not found")

    if event.lead_id != lead.id:
        raise ValueError(
            f"Safety abort: event {event_id} belongs to lead_id={event.lead_id}, "
            f"expected lead_id={lead_id}"
        )

    # Guard against WAMID collision on a different event row
    colliding = (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.wamid == wamid,
            models.CommunicationEvent.id != event_id,
        )
        .first()
    )
    if colliding is not None:
        raise ValueError(
            f"Safety abort: WAMID {wamid} is already bound to communication_events.id={colliding.id} "
            f"(lead_id={colliding.lead_id})"
        )

    result["before"] = {
        "event": {
            "id": event.id,
            "lead_id": event.lead_id,
            "channel": event.channel,
            "message_type": event.message_type,
            "delivery_status": event.delivery_status,
            "whatsapp_status": event.whatsapp_status,
            "provider_status": event.provider_status,
            "provider_error_code": event.provider_error_code,
            "wamid": event.wamid,
            "sent_at": event.sent_at.isoformat() if event.sent_at else None,
            "delivered_at": event.delivered_at.isoformat() if event.delivered_at else None,
            "read_at": event.read_at.isoformat() if event.read_at else None,
            "failure_reason": event.failure_reason,
        },
        "lead": {
            "id": lead.id,
            "whatsapp_status": lead.whatsapp_status,
            "welcome_whatsapp_sent": lead.welcome_whatsapp_sent,
            "workflow_stage": lead.workflow_stage,
            "workflow_last_error": lead.workflow_last_error,
        },
    }

    curr_ev_status = str(event.delivery_status or "").upper()
    curr_ev_rank = _STATUS_RANK.get(curr_ev_status, -1)
    target_rank = _STATUS_RANK.get(delivery_status.upper(), 1)
    has_provider_failure_webhook = (
        curr_ev_status == "FAILED"
        and event.provider_error_code is not None
        and event.provider_timestamp is not None
    )

    # 1. Event recovery (strictly monotonic: never overwrite SENT/DELIVERED/READ or real Meta failure webhook)
    if not event.wamid:
        result["actions"].append(f"event[{event_id}].wamid = {wamid}")
        if apply:
            event.wamid = wamid
    elif event.wamid != wamid:
        raise ValueError(
            f"Safety abort: event {event_id} already has a different wamid={event.wamid}"
        )

    if not event.template_name:
        result["actions"].append(f"event[{event_id}].template_name = {template_name}")
        if apply:
            event.template_name = template_name

    if has_provider_failure_webhook:
        result["skipped_reason"] = (
            f"preserving_meta_failure_webhook_code_{event.provider_error_code}"
        )
    elif curr_ev_rank > target_rank:
        result["skipped_reason"] = f"preserving_advanced_status_{curr_ev_status}"
    elif (
        curr_ev_status != delivery_status.upper()
        or str(event.whatsapp_status or "").upper() != delivery_status.upper()
        or str(event.provider_status or "").lower() != provider_status.lower()
        or event.failure_reason
    ):
        result["actions"].append(
            f"event[{event_id}].status {curr_ev_status}->{delivery_status} "
            f"(provider_status={provider_status})"
        )
        if apply:
            event.delivery_status = delivery_status
            event.whatsapp_status = delivery_status
            event.provider_status = provider_status
            if event.failure_reason and (
                "StringDataRightTruncation" in event.failure_reason
                or "character varying(20)" in event.failure_reason
                or "value too long" in event.failure_reason
                or event.provider_error_code is None
            ):
                event.failure_reason = None
            if delivery_status.upper() == "HELD_FOR_QUALITY_ASSESSMENT" and curr_ev_rank < 2:
                # Keep sent_at NULL until Meta webhook confirms `sent` or `delivered`
                event.sent_at = None

    # 2. Lead state reconciliation (monotonic)
    curr_lead_status = str(lead.whatsapp_status or "").upper()
    curr_lead_rank = _STATUS_RANK.get(curr_lead_status, -1)
    if not has_provider_failure_webhook:
        if not lead.welcome_whatsapp_sent:
            result["actions"].append(f"lead[{lead_id}].welcome_whatsapp_sent = True")
            if apply:
                lead.welcome_whatsapp_sent = True
        if curr_lead_rank < target_rank or (
            curr_lead_rank == target_rank and curr_lead_status != delivery_status.upper()
            and curr_lead_status not in ("HELD_FOR_QUALITY_ASSESSMENT", "SENT", "DELIVERED", "READ", "RECIPIENT_CONFIRMED_DELIVERY")
        ):
            result["actions"].append(
                f"lead[{lead_id}].whatsapp_status {curr_lead_status}->{delivery_status}"
            )
            if apply:
                lead.whatsapp_status = delivery_status
        if lead.workflow_last_error and (
            "StringDataRightTruncation" in lead.workflow_last_error
            or "character varying(20)" in lead.workflow_last_error
            or "value too long" in lead.workflow_last_error
            or "PendingRollbackError" in lead.workflow_last_error
            or "InFailedSqlTransaction" in lead.workflow_last_error
        ):
            result["actions"].append(f"lead[{lead_id}].workflow_last_error = None")
            if apply:
                lead.workflow_last_error = None

        if lead.conversation_state in (None, "", "NEW", "NEW_LEAD"):
            result["actions"].append(
                f"lead[{lead_id}].conversation_state = WAITING_FOR_CANDIDATE_REPLY"
            )
            if apply:
                lead.conversation_state = "WAITING_FOR_CANDIDATE_REPLY"

        if lead.workflow_stage not in (
            WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value,
            WorkflowStage.WELCOME_WHATSAPP_SENT.value,
            WorkflowStage.FOLLOWUP_ACTIVE.value,
            WorkflowStage.COMPLETED.value,
        ):
            result["actions"].append(
                f"lead[{lead_id}].workflow_stage -> WELCOME_WHATSAPP_SCHEDULED"
            )
            if apply:
                OnboardingWorkflow.on_welcome_whatsapp_accepted(
                    db,
                    lead,
                    wamid=wamid,
                    provider_status=provider_status,
                    request_id=f"recover_event_{event_id}",
                )

    # 3. Ensure queue entry will NEVER retry/resend the accepted Meta template
    queue_entries = (
        db.query(models.LeadCommunicationQueue)
        .filter(models.LeadCommunicationQueue.lead_id == lead_id)
        .all()
    )
    now_utc = datetime.now(tz=timezone.utc)
    for qe in queue_entries:
        if qe.status != "COMPLETED":
            result["actions"].append(
                f"lead_communication_queue[{qe.id}].status {qe.status}->COMPLETED"
            )
            if apply:
                qe.status = "COMPLETED"
                qe.completed_at = qe.completed_at or now_utc
                qe.last_error = None

    # 4. Ensure outgoing Conversation row exists for this WAMID (idempotent)
    existing_conv = (
        db.query(models.Conversation)
        .filter(models.Conversation.whatsapp_message_id == wamid)
        .first()
    )
    if existing_conv is None:
        result["actions"].append(f"conversations.insert(lead_id={lead_id}, wamid={wamid})")
        if apply:
            msg_body = event.message or f"Template [{template_name}]"
            try:
                from app.services.lead_processor import _build_greeting_whatsapp
                if not event.message or event.message.startswith("Template"):
                    msg_body = _build_greeting_whatsapp(lead.name, lead_id, getattr(lead, "source", ""))
                    if not event.message:
                        event.message = msg_body
            except Exception:
                pass
            db.add(
                models.Conversation(
                    lead_id=lead_id,
                    message=msg_body,
                    response=None,
                    direction="outgoing",
                    whatsapp_message_id=wamid,
                    prompt_version="v1-template",
                )
            )
    elif existing_conv.lead_id != lead_id:
        raise ValueError(
            f"Safety abort: conversation id={existing_conv.id} with wamid={wamid} "
            f"belongs to lead_id={existing_conv.lead_id}, expected {lead_id}"
        )

    if apply:
        try:
            db.commit()
            db.refresh(event)
            db.refresh(lead)
        except Exception:
            db.rollback()
            raise
    else:
        db.rollback()

    result["after"] = {
        "event": {
            "id": event.id,
            "delivery_status": event.delivery_status,
            "whatsapp_status": event.whatsapp_status,
            "provider_status": event.provider_status,
            "provider_error_code": event.provider_error_code,
            "wamid": event.wamid,
            "sent_at": event.sent_at.isoformat() if event.sent_at else None,
            "delivered_at": event.delivered_at.isoformat() if event.delivered_at else None,
            "read_at": event.read_at.isoformat() if event.read_at else None,
            "failure_reason": event.failure_reason,
        },
        "lead": {
            "id": lead.id,
            "whatsapp_status": lead.whatsapp_status,
            "welcome_whatsapp_sent": lead.welcome_whatsapp_sent,
            "workflow_stage": lead.workflow_stage,
            "workflow_last_error": lead.workflow_last_error,
        },
        "queue_statuses": [q.status for q in queue_entries],
        "conversation_exists": (
            db.query(models.Conversation)
            .filter(models.Conversation.whatsapp_message_id == wamid)
            .first()
            is not None
        ),
    }
    return result


def run_recovery_cli(
    engine: Optional[Engine] = None,
    *,
    lead_id: int = DEFAULT_LEAD_ID,
    event_id: int = DEFAULT_EVENT_ID,
    wamid: str = DEFAULT_WAMID,
    apply: bool = False,
) -> Dict[str, Any]:
    if engine is None:
        from app.database import engine as default_engine
        engine = default_engine

    if apply:
        apply_migrations(engine)
    is_valid, schema_details = verify_live_schema(engine)
    if not is_valid:
        raise RuntimeError(
            f"Database schema check failed before recovery: {schema_details}. "
            f"Run with --apply to apply idempotent widening migration first."
        )

    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = Session()
    try:
        return recover_event(
            db,
            lead_id=lead_id,
            event_id=event_id,
            wamid=wamid,
            apply=apply,
        )
    finally:
        db.close()


def main() -> None:
    import json

    parser = argparse.ArgumentParser(
        description="Idempotently recover communication_events row 349 for lead 166 without resending to Meta."
    )
    parser.add_argument("--lead-id", type=int, default=DEFAULT_LEAD_ID)
    parser.add_argument("--event-id", type=int, default=DEFAULT_EVENT_ID)
    parser.add_argument("--wamid", type=str, default=DEFAULT_WAMID)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply changes (default is dry-run).",
    )
    args = parser.parse_args()

    res = run_recovery_cli(
        lead_id=args.lead_id,
        event_id=args.event_id,
        wamid=args.wamid,
        apply=args.apply,
    )
    print(json.dumps(res, indent=2, default=str))


if __name__ == "__main__":
    main()
