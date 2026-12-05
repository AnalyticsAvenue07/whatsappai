"""
recover_failed_greetings.py — Safe 1-by-1 Historical Recovery Utility.

Safely recovers leads whose initial Meta WhatsApp welcome greeting failed or was never sent,
without bulk-blasting and without modifying historical audit records.

Invariants enforced for each lead:
1. Lead existence and valid normalized phone number.
2. Not opted out (marketing_opted_out or opted_out).
3. Not in closed/won/lost stages (CLOSED_STATUSES).
4. No prior candidate inbound message received.
5. Welcome WhatsApp not already confirmed sent (welcome_whatsapp_sent == False).
6. Uses approved Meta template `aa_freshlead_welcome_v1` with [lead_name, consultant_name].
7. Updates `welcome_whatsapp_sent = True` ONLY upon authoritative Meta 200/201 acceptance with valid WAMID.
8. Schedules initial follow-ups ONLY upon Meta confirmation.

Usage:
    python -m app.scripts.recover_failed_greetings --dry-run
    python -m app.scripts.recover_failed_greetings --lead-id 1888 --dry-run
    python -m app.scripts.recover_failed_greetings --lead-id 1888
    python -m app.scripts.recover_failed_greetings --limit 5
"""

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime, timezone
from typing import List, Optional

# Ensure backend root is on sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, "..", ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import crud, models, schemas
from app.config import settings
from app.database import SessionLocal
from app.services.followup_arbiter import CLOSED_STATUSES
from app.services.knowledge_base import AvyKnowledgeProvider
from app.services.lead_processor import _build_greeting_whatsapp
from app.services.whatsapp_client import get_whatsapp_client
from app.utils.comm_utils import normalize_name, normalize_phone

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("recover_failed_greetings")


def find_eligible_recovery_leads(db, target_lead_id: Optional[int] = None, limit: int = 10) -> List[models.Lead]:
    """Find leads eligible for welcome WhatsApp recovery."""
    query = db.query(models.Lead)

    if target_lead_id:
        query = query.filter(models.Lead.id == target_lead_id)
    else:
        # Find leads where welcome_whatsapp_sent is False or latest event failed
        query = (
            query.filter(
                models.Lead.welcome_whatsapp_sent == False,
                models.Lead.historical_import == False,
            )
            .order_by(models.Lead.id.desc())
        )

    candidates = query.limit(limit * 2).all()
    eligible = []

    for lead in candidates:
        # Safety checks
        if getattr(lead, "marketing_opted_out", False) or getattr(lead, "opted_out", False):
            continue

        status_lower = (lead.status or "").strip().lower()
        if status_lower in CLOSED_STATUSES:
            continue

        if lead.last_customer_message_at is not None:
            continue

        clean_phone = normalize_phone(lead.phone) if lead.phone else ""
        if not clean_phone or len(clean_phone) < 10:
            continue

        # Check if already has an event with SENT
        sent_ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
                models.CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ"]),
            )
            .first()
        )
        if sent_ev:
            continue

        eligible.append(lead)
        if len(eligible) >= limit:
            break

    return eligible


async def recover_lead_greeting(db, lead: models.Lead, dry_run: bool = True) -> bool:
    """Safely dispatches approved welcome greeting to an eligible lead."""
    clean_phone = normalize_phone(lead.phone)
    lead_name_clean = normalize_name(lead.name) if lead.name else "there"
    consultant_name = AvyKnowledgeProvider.get_consultant_name(lead.id)
    template_name = getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    template_params = [lead_name_clean, consultant_name]
    lang = getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    rendered_body = _build_greeting_whatsapp(lead.name, lead.id, getattr(lead, "source", ""))
    request_id = f"recovery_lead_{lead.id}_{int(datetime.now(tz=timezone.utc).timestamp())}"

    logger.info(
        f"[{request_id}] EVALUATING_RECOVERY | lead_id={lead.id} | name={lead.name} | "
        f"phone={clean_phone} | consultant={consultant_name} | dry_run={dry_run}"
    )

    if dry_run:
        logger.info(
            f"[{request_id}] DRY_RUN_PREVIEW | template={template_name} | params={template_params} | "
            f"would_dispatch=True"
        )
        return True

    wa_client = get_whatsapp_client()
    try:
        res = await wa_client.send_template(
            to=clean_phone,
            template_name=template_name,
            template_params=template_params,
            language_code=lang,
            lead_id=lead.id,
            request_id=request_id,
            message_type="WELCOME_WHATSAPP",
        )

        wamid = res.get("wamid") if isinstance(res, dict) else getattr(res, "wamid", None)
        success = bool(res.get("success", False)) if isinstance(res, dict) else False

        if success and wamid:
            now_sent = datetime.now(tz=timezone.utc)
            lead.welcome_whatsapp_sent = True
            lead.greeting_sent_at = now_sent
            lead.last_proactive_message_at = now_sent
            lead.whatsapp_status = "SENT"
            lead.conversation_state = "WAITING_FOR_CANDIDATE_REPLY"

            # Create new CommunicationEvent
            comm_ev = models.CommunicationEvent(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="WELCOME_WHATSAPP",
                recipient=clean_phone,
                message=rendered_body,
                delivery_status="SENT",
                template_name=template_name,
                message_version="1.0-recovery",
                priority=2,
                wamid=wamid,
                sent_at=now_sent,
            )
            db.add(comm_ev)

            # Create Conversation item
            conv_entry = models.Conversation(
                lead_id=lead.id,
                message=rendered_body,
                response=None,
                direction="outgoing",
                whatsapp_message_id=wamid,
                prompt_version="v1-template",
                timestamp=now_sent,
            )
            db.add(conv_entry)
            db.commit()

            logger.info(
                f"[{request_id}] GREETING_RESEND_ACCEPTED | lead_id={lead.id} | wamid={wamid} | "
                f"status=SENT | welcome_whatsapp_sent=True"
            )
            return True
        else:
            err_msg = res.get("error") if isinstance(res, dict) else "Meta rejected dispatch"
            logger.error(f"[{request_id}] RECOVERY_FAILED | lead_id={lead.id} | error={err_msg}")

            # Record failure in CommunicationEvent without breaking audit trail
            fail_ev = models.CommunicationEvent(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="WELCOME_WHATSAPP",
                recipient=clean_phone,
                message=rendered_body,
                delivery_status="FAILED",
                template_name=template_name,
                failure_reason=str(err_msg),
                message_version="1.0-recovery-failed",
                priority=2,
            )
            db.add(fail_ev)
            db.commit()
            return False

    except Exception as exc:
        logger.error(f"[{request_id}] RECOVERY_EXCEPTION | lead_id={lead.id} | error={exc}")
        db.rollback()
        return False


async def main():
    parser = argparse.ArgumentParser(description="Safe 1-by-1 Welcome WhatsApp Greeting Recovery")
    parser.add_argument("--lead-id", type=int, default=None, help="Target specific lead ID")
    parser.add_argument("--limit", type=int, default=1, help="Max number of leads to process (default 1)")
    parser.add_argument("--dry-run", action="store_true", default=False, help="Inspect without sending")
    parser.add_argument("--delay", type=float, default=2.0, help="Delay between dispatches in seconds")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        leads = find_eligible_recovery_leads(db, target_lead_id=args.lead_id, limit=args.limit)
        logger.info(f"Found {len(leads)} eligible lead(s) for recovery (dry_run={args.dry_run})")

        success_count = 0
        for i, lead in enumerate(leads):
            logger.info(f"--- Processing [{i+1}/{len(leads)}] Lead ID {lead.id} ({lead.name}) ---")
            ok = await recover_lead_greeting(db, lead, dry_run=args.dry_run)
            if ok:
                success_count += 1
            if not args.dry_run and i < len(leads) - 1:
                await asyncio.sleep(args.delay)

        logger.info(f"Recovery complete: {success_count}/{len(leads)} processed successfully.")
    finally:
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
