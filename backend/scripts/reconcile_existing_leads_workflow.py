"""
PII-free reconciliation and safe recovery runner for existing leads.

Default mode is strictly read-only (`--dry-run`). Pass `--apply` explicitly to
persist reconciled workflow_stage values, cancel stale follow-ups on blocked leads,
and safely enqueue genuinely pending eligible tasks without duplicating any
accepted, delivered, or uncertain-timeout sends.
"""

import argparse
import json
import os
import sys

BACKEND_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from app.database import SessionLocal
from app.services.onboarding_workflow import OnboardingWorkflow


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reconcile existing lead communication events, workflow stages, and follow-up schedules (PII-free)."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Persist workflow reconciliation and safe recovery changes (default is read-only dry-run).",
    )
    parser.add_argument(
        "--no-recover",
        action="store_true",
        help="Only reconcile workflow stages and cancel stale/blocked follow-ups without scheduling pending tasks.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional cap on number of leads inspected (ordered by Lead.id ascending).",
    )
    args = parser.parse_args()

    db = SessionLocal()
    try:
        report = OnboardingWorkflow.reconcile_all_existing_leads(
            db,
            dry_run=not args.apply,
            recover_pending=not args.no_recover,
            limit=args.limit,
        )
        print(json.dumps(report, indent=2, default=str))
    finally:
        db.close()


if __name__ == "__main__":
    main()
