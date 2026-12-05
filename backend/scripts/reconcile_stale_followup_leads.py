"""
reconcile_stale_followup_leads.py
==================================
Live Reconciliation Script for Existing Leads:
1. Scans all leads where greeting was delivered AND initial followup sequence was stopped.
2. Classifies stop reasons into:
   - Recoverable provider failures (e.g. PROVIDER_131049, 131049, greeting_failed_*, etc.)
   - Terminal business stops (OPTOUT, HANDOFF, CONSULTATION, TERMINAL_STAGE, CANDIDATE_REPLIED)
3. For recoverable provider stops + successful later greeting:
   - Reactivates the sequence
   - Re-anchors and creates/reactivates the 4 plain text follow-ups (5m, 30m, 1h, 6h)
   - Prevents duplicate schedules
4. Outputs exact report:
   - total scanned
   - provider stops reactivated
   - terminal stops preserved
   - opt-out stops preserved
   - duplicate schedules prevented
"""

import sys
import os
import logging
from typing import Dict, Any

# Ensure backend directory is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy.orm import Session
from app.database import SessionLocal
from app import models, crud
from app.services.followup_scheduler import FollowupScheduler, classify_stop_reason

logger = logging.getLogger(__name__)


def reconcile_leads(db: Session, dry_run: bool = False) -> Dict[str, int]:
    """
    Executes live reconciliation of all leads with delivered greetings and stopped sequences.
    """
    metrics = {
        "total_scanned": 0,
        "provider_stops_reactivated": 0,
        "terminal_stops_preserved": 0,
        "opt_out_stops_preserved": 0,
        "duplicate_schedules_prevented": 0,
    }

    # Query leads with confirmed greeting delivery AND stopped followup sequence
    leads = (
        db.query(models.Lead)
        .filter(
            models.Lead.initial_followup_sequence_stopped == True,
            models.Lead.greeting_delivered_at.isnot(None),
        )
        .all()
    )

    metrics["total_scanned"] = len(leads)

    for lead in leads:
        stop_reason_raw = getattr(lead, "sequence_stop_reason", None)
        normalized_reason, is_terminal = classify_stop_reason(stop_reason_raw, lead)

        if is_terminal:
            if normalized_reason == "OPTOUT":
                metrics["opt_out_stops_preserved"] += 1
            else:
                metrics["terminal_stops_preserved"] += 1
            logger.info(
                f"[RECONCILE] FOLLOWUP_REACTIVATION_BLOCKED | lead_id={lead.id} | "
                f"reason={normalized_reason} | stop_preserved=True"
            )
            continue

        # Check existing active schedules to prevent duplicates
        active_schedules = (
            db.query(models.LeadFollowupSchedule)
            .filter(
                models.LeadFollowupSchedule.lead_id == lead.id,
                models.LeadFollowupSchedule.followup_type.in_(["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]),
                models.LeadFollowupSchedule.status.in_(["PENDING", "PROCESSING", "DEFERRED", "DEFERRED_WINDOW_CLOSED"]),
            )
            .all()
        )
        if len(active_schedules) >= 4:
            metrics["duplicate_schedules_prevented"] += 1
            # Still unstop the lead flag so it's not in an inconsistent state
            if not dry_run:
                lead.initial_followup_sequence_stopped = False
                lead.sequence_stop_reason = None
                db.commit()
            continue

        if not dry_run:
            # Reactivate
            FollowupScheduler.reactivate_initial_followups(
                db=db,
                lead_id=lead.id,
                request_id="reconcile_live_script",
            )
            # Reconcile & schedule
            sched_count = FollowupScheduler.schedule_initial_followups(
                db=db,
                lead_id=lead.id,
                greeting_sent_at=lead.greeting_delivered_at,
                request_id="reconcile_live_script",
            )
            metrics["provider_stops_reactivated"] += 1
            logger.info(
                f"[RECONCILE] LEAD_REACTIVATED | lead_id={lead.id} | "
                f"previous_stop_reason={stop_reason_raw} | scheduled_count={sched_count}"
            )
        else:
            metrics["provider_stops_reactivated"] += 1

    return metrics


def main():
    db = SessionLocal()
    try:
        print("Starting live reconciliation of stopped lead follow-up sequences...")
        results = reconcile_leads(db, dry_run=False)
        print("\n====================================================================")
        print("LIVE RECONCILIATION SUMMARY")
        print("====================================================================")
        print(f"Total Scanned:                  {results['total_scanned']}")
        print(f"Provider Stops Reactivated:     {results['provider_stops_reactivated']}")
        print(f"Terminal Stops Preserved:       {results['terminal_stops_preserved']}")
        print(f"Opt-Out Stops Preserved:        {results['opt_out_stops_preserved']}")
        print(f"Duplicate Schedules Prevented:  {results['duplicate_schedules_prevented']}")
        print("====================================================================\n")
    finally:
        db.close()


if __name__ == "__main__":
    main()
