"""
Migration: add_suppression_reason

Adds:
  1. suppression_reason (TEXT NULL) to 'communication_events' table.
  2. error_detail (TEXT NULL) to 'lead_email_followups' table.

Usage
-----
  python migrations/add_suppression_reason.py

Safe to run multiple times (checks IF NOT EXISTS before altering).
"""

import sys
import os
import logging

# Allow importing from the app package
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)


def run_migration():
    from app.database import engine
    from sqlalchemy import text

    with engine.connect() as conn:
        # ── suppression_reason on communication_events ─────────────────────────
        result = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name='communication_events' AND column_name='suppression_reason'"
            )
        )
        if result.fetchone():
            logger.info("Column 'suppression_reason' on communication_events already exists — skipping.")
        else:
            conn.execute(
                text(
                    "ALTER TABLE communication_events "
                    "ADD COLUMN suppression_reason TEXT"
                )
            )
            logger.info("✅ Added column 'suppression_reason' to communication_events table.")

        # ── error_detail on lead_email_followups ──────────────────────────────
        result = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name='lead_email_followups' AND column_name='error_detail'"
            )
        )
        if result.fetchone():
            logger.info("Column 'error_detail' on lead_email_followups already exists — skipping.")
        else:
            conn.execute(
                text(
                    "ALTER TABLE lead_email_followups "
                    "ADD COLUMN error_detail TEXT"
                )
            )
            logger.info("✅ Added column 'error_detail' to lead_email_followups table.")

        conn.commit()

    logger.info("Migration 'add_suppression_reason' completed successfully.")


if __name__ == "__main__":
    run_migration()
