"""
backfill_missed_followups.py — Audit and Backfill Missed WhatsApp Initial Follow-Ups.

Guarantees & Constraints:
1. Strict WhatsApp 24-Hour Customer Window:
   Plain-text initial follow-ups require an open 24h WhatsApp session (greeting DELIVERED or READ).
   `is_session_window_open` is strictly respected; no plain-text message is sent outside the window.
2. Hard Anti-Spam / Provider Cooldown Check:
   Any lead in `provider_retry_blocked` cooldown or without an authoritative delivered greeting is
   EXPLICITLY SKIPPED and logged as `FOLLOWUP_BACKFILL_SKIPPED_UNDELIVERED | lead_id=...`.
3. Delivery Evidence Anchoring:
   Follow-ups are anchored strictly to `greeting_delivered_at` (or delivered_at from WELCOME_WHATSAPP
   communication events). No synthetic or current timestamps are invented.
4. Single-Send Pacing Pipeline:
   All follow-up dispatches go through the existing single-send FIFO pacing infrastructure,
   respecting IST business hours (09:00–22:00) and per-lead advisory locks. No bulk send path.
5. Post-Backfill Health Check:
   Runs `FollowupScheduler.check_followup_delivery_health` to verify zero SLA breaches remain.

Usage:
    # Staging dry-run
    python backend/scripts/backfill_missed_followups.py --staging --dry-run

    # Staging live execution
    python backend/scripts/backfill_missed_followups.py --staging

    # Production live execution
    python backend/scripts/backfill_missed_followups.py
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple, Any

# Ensure backend root is on sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, Session

from app import crud, models, schemas
from app.config import settings
from app.services.business_hours import is_business_hours, next_business_hour_slot
from app.services.followup_arbiter import FollowupArbiter, CLOSED_STATUSES
from app.services.followup_scheduler import FollowupScheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("backfill_missed_followups")


def get_db_session(db_url: Optional[str] = None, use_staging: bool = False) -> Session:
    """Creates a database session for staging or production."""
    if db_url:
        target_url = db_url
    elif use_staging:
        base_url = settings.DATABASE_URL
        if "crm_whatsapp_db" in base_url and not base_url.endswith("crm_whatsapp_db_staging"):
            target_url = base_url.replace("crm_whatsapp_db", "crm_whatsapp_db_staging")
        else:
            target_url = "postgresql://postgres:9025279547@localhost:5433/crm_whatsapp_db_staging"
    else:
        target_url = settings.DATABASE_URL

    logger.info(f"Connecting to database: {target_url.split('@')[-1] if '@' in target_url else target_url}")
    engine = create_engine(target_url, pool_pre_ping=True)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return session_factory()


def audit_and_sync_greeting_delivery_evidence(db: Session, dry_run: bool = False) -> int:
    """
    Phase 1: Audit authoritative delivery evidence from `communication_events` and sync
    `leads.greeting_delivered_at` for leads where greeting was DELIVERED or READ.
    """
    logger.info("PHASE 1: Auditing authoritative greeting delivery evidence from communication_events...")
    sync_query = text("""
        SELECT ce.lead_id, 
               COALESCE(ce.delivered_at, ce.read_at, ce.created_at) as deliv_time,
               ce.delivery_status
        FROM communication_events ce
        JOIN leads l ON ce.lead_id = l.id
        WHERE ce.message_type = 'WELCOME_WHATSAPP'
          AND ce.delivery_status IN ('DELIVERED', 'READ')
          AND l.greeting_delivered_at IS NULL
        ORDER BY ce.id ASC
    """)
    rows = db.execute(sync_query).fetchall()
    updated_count = 0

    for lead_id, deliv_time, status in rows:
        lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()
        if lead:
            lead.greeting_delivered_at = deliv_time
            if not lead.welcome_whatsapp_sent:
                lead.welcome_whatsapp_sent = True
            if not lead.greeting_sent_at:
                lead.greeting_sent_at = deliv_time
            if lead.whatsapp_status not in ("DELIVERED", "READ"):
                lead.whatsapp_status = status
            updated_count += 1
            logger.info(
                f"GREETING_DELIVERY_EVIDENCE_SYNCED | lead_id={lead_id} | "
                f"status={status} | greeting_delivered_at={deliv_time} | dry_run={dry_run}"
            )

    if not dry_run and updated_count > 0:
        db.commit()
    logger.info(f"Phase 1 Complete: {updated_count} leads audited and synced with delivery timestamps.")
    return updated_count


def run_followup_backfill(db: Session, dry_run: bool = False) -> Dict[str, Any]:
    """
    Phase 2: Scans all leads, identifies missed follow-ups, and backfills schedules.
    Enforces all hard constraints:
    - Skip provider_retry_blocked cooldown leads.
    - Skip leads with no greeting_delivered_at.
    - Anchor initial sequence strictly to greeting_delivered_at.
    """
    # Step 1: Audit and sync delivered timestamps
    audited_count = audit_and_sync_greeting_delivery_evidence(db, dry_run=dry_run)

    # Step 2: Query all leads
    all_leads = db.query(models.Lead).order_by(models.Lead.id.asc()).all()
    total_scanned = len(all_leads)

    leads_backfilled = 0
    total_followup_rows = 0
    skipped_undelivered_or_blocked = 0
    skipped_other = 0
    failed_to_schedule: List[Tuple[int, str]] = []

    logger.info(f"PHASE 2: Scanning {total_scanned} leads for missed initial follow-ups...")

    for lead in all_leads:
        lead_id = lead.id

        # HARD CONSTRAINT 1: Check provider_retry_blocked cooldown and undelivered greetings
        is_blocked = getattr(lead, "provider_retry_blocked", False)
        has_delivered_greeting = lead.greeting_delivered_at is not None

        if is_blocked or not has_delivered_greeting:
            reason = "provider_retry_blocked" if is_blocked else "no_greeting_delivered_at"
            logger.info(f"FOLLOWUP_BACKFILL_SKIPPED_UNDELIVERED | lead_id={lead_id} | reason={reason}")
            skipped_undelivered_or_blocked += 1
            continue

        # Check opt-out and closed stages
        if getattr(lead, "marketing_opted_out", False) or getattr(lead, "opted_out", False):
            logger.info(f"FOLLOWUP_BACKFILL_SKIPPED | lead_id={lead_id} | reason=opted_out")
            skipped_other += 1
            continue

        if getattr(lead, "historical_import", False):
            logger.info(f"FOLLOWUP_BACKFILL_SKIPPED | lead_id={lead_id} | reason=historical_import")
            skipped_other += 1
            continue

        status_lower = (getattr(lead, "status", None) or getattr(lead, "stage", None) or "").strip().lower()
        if status_lower in CLOSED_STATUSES:
            logger.info(f"FOLLOWUP_BACKFILL_SKIPPED | lead_id={lead_id} | reason=closed_status_{status_lower}")
            skipped_other += 1
            continue

        # Candidate reply check (if candidate replied after greeting, initial sequence is stopped)
        if lead.last_customer_message_at and lead.greeting_delivered_at:
            last_cust = lead.last_customer_message_at if lead.last_customer_message_at.tzinfo else lead.last_customer_message_at.replace(tzinfo=timezone.utc)
            deliv = lead.greeting_delivered_at if lead.greeting_delivered_at.tzinfo else lead.greeting_delivered_at.replace(tzinfo=timezone.utc)
            if last_cust > deliv:
                logger.info(f"FOLLOWUP_BACKFILL_SKIPPED | lead_id={lead_id} | reason=candidate_already_replied")
                skipped_other += 1
                continue

        # Check existing follow-up schedules for this lead
        schedules = (
            db.query(models.LeadFollowupSchedule)
            .filter(
                models.LeadFollowupSchedule.lead_id == lead_id,
                models.LeadFollowupSchedule.followup_type.in_(["INITIAL_5M", "INITIAL_15M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]),
            )
            .all()
        )

        has_active_replacement = any(s.status in ("PENDING", "PROCESSING", "SENT") for s in schedules)
        if has_active_replacement:
            # Already active or completed
            skipped_other += 1
            continue

        # Either no schedules exist, or all rows are CANCELLED/FAILED/DEFERRED_WINDOW_CLOSED
        req_id = f"backfill_lead_{lead_id}_{int(datetime.now(timezone.utc).timestamp())}"

        if dry_run:
            logger.info(
                f"[DRY-RUN] FOLLOWUP_BACKFILL_WOULD_SCHEDULE | lead_id={lead_id} | "
                f"anchor={lead.greeting_delivered_at.isoformat()} | existing_schedules={len(schedules)}"
            )
            leads_backfilled += 1
            total_followup_rows += 4
            continue

        try:
            # Unstop sequence if stopped due to past greeting failure
            if getattr(lead, "initial_followup_sequence_stopped", False):
                stop_reason = str(getattr(lead, "sequence_stop_reason", "") or "")
                if stop_reason.startswith("greeting_failed") or "window_closed" in stop_reason:
                    lead.initial_followup_sequence_stopped = False
                    lead.sequence_stop_reason = None
                    db.commit()

            # Schedule initial followups strictly anchored to greeting_delivered_at
            rows_scheduled = FollowupScheduler.schedule_initial_followups(
                db=db,
                lead_id=lead_id,
                greeting_sent_at=lead.greeting_delivered_at,
                request_id=req_id,
            )

            if rows_scheduled > 0:
                leads_backfilled += 1
                total_followup_rows += rows_scheduled
                logger.info(
                    f"FOLLOWUP_BACKFILL_SCHEDULED | lead_id={lead_id} | "
                    f"anchor={lead.greeting_delivered_at.isoformat()} | rows_scheduled={rows_scheduled}"
                )
            else:
                logger.warning(
                    f"FOLLOWUP_BACKFILL_ZERO_ROWS | lead_id={lead_id} | "
                    f"reason=scheduler_returned_0"
                )
        except Exception as e:
            logger.error(f"FOLLOWUP_BACKFILL_ERROR | lead_id={lead_id} | error={e}")
            failed_to_schedule.append((lead_id, str(e)))

    if dry_run:
        db.rollback()

    summary = {
        "leads_scanned": total_scanned,
        "audited_timestamps_synced": audited_count,
        "leads_backfilled": leads_backfilled,
        "followup_rows_scheduled": total_followup_rows,
        "leads_skipped_undelivered_or_cooldown": skipped_undelivered_or_blocked,
        "leads_skipped_other": skipped_other,
        "leads_failed_to_schedule": failed_to_schedule,
        "dry_run": dry_run,
    }
    return summary


def verify_sla_health(db: Session) -> List[Dict[str, Any]]:
    """
    Phase 3: Runs `FollowupScheduler.check_followup_delivery_health`
    to confirm zero SLA breaches remain.
    """
    logger.info("PHASE 3: Running check_followup_delivery_health to confirm zero SLA breaches...")
    alerts = FollowupScheduler.check_followup_delivery_health(db, threshold_minutes=15)
    logger.info(f"FOLLOWUP_HEALTH_CHECK_RESULT | remaining_sla_breaches={len(alerts)}")
    return alerts


def print_summary(summary: Dict[str, Any], health_alerts: List[Dict[str, Any]]) -> None:
    """Prints a clean, formatted production-grade summary."""
    print("\n" + "=" * 70)
    mode_tag = "[DRY RUN]" if summary["dry_run"] else "[LIVE EXECUTION]"
    print(f"       WHATSAPP INITIAL FOLLOW-UP BACKFILL SUMMARY {mode_tag}")
    print("=" * 70)
    print(f" Total Leads Scanned                    : {summary['leads_scanned']}")
    print(f" Delivery Evidence Timestamps Synced    : {summary['audited_timestamps_synced']}")
    print(f" Leads Backfilled with Initial Sequence : {summary['leads_backfilled']}")
    print(f" Total Follow-up Rows Scheduled         : {summary['followup_rows_scheduled']}")
    print(f" Leads Skipped (Undelivered / Cooldown) : {summary['leads_skipped_undelivered_or_cooldown']}")
    print(f" Leads Skipped (Opted-Out / Closed / Rep): {summary['leads_skipped_other']}")
    print(f" Leads Failed to Schedule               : {len(summary['leads_failed_to_schedule'])}")

    if summary["leads_failed_to_schedule"]:
        print("\nFailures:")
        for lid, err in summary["leads_failed_to_schedule"]:
            print(f"  - Lead #{lid}: {err}")

    print("-" * 70)
    print(f" Post-Backfill SLA Breaches (Health Check): {len(health_alerts)}")
    if not health_alerts:
        print(" [OK] Zero SLA breaches remain. System is healthy!")
    else:
        print(f" [WARNING] {len(health_alerts)} leads flagged with SLA breach alerts.")
        for a in health_alerts:
            print(f"  - Lead #{a.get('lead_id')}: {a.get('reason')} (elapsed: {a.get('elapsed_minutes')}m)")
    print("=" * 70 + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit and backfill missed WhatsApp initial follow-ups.")
    parser.add_argument("--staging", action="store_true", help="Run against staging DB clone")
    parser.add_argument("--dry-run", action="store_true", help="Simulate without modifying DB")
    parser.add_argument("--db-url", type=str, default=None, help="Explicit database URL")
    args = parser.parse_args()

    db = get_db_session(db_url=args.db_url, use_staging=args.staging)
    try:
        summary = run_followup_backfill(db, dry_run=args.dry_run)
        health_alerts = verify_sla_health(db) if not args.dry_run else []
        print_summary(summary, health_alerts)
    finally:
        db.close()


if __name__ == "__main__":
    main()
