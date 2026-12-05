"""
Migration: add_campaign_tracking
=================================
Adds campaign drip tracking columns to the ``leads`` table:

    campaign_day_sent      INTEGER NOT NULL DEFAULT 0
    campaign_started_at    TIMESTAMPTZ NULL

campaign_day_sent tracks which Avy campaign day was last sent:
    0 = no campaign started
    1 = Day 1 welcome sent
    2 = Day 2 follow-up sent
    3 = Day 3 value hook sent
    5 = Day 5 social proof sent
    7 = Day 7 salary direction sent

campaign_started_at records when the Day 1 welcome was sent —
used by the campaign scheduler to calculate day offsets.

Usage (run from backend/ directory):
    python migrations/add_campaign_tracking.py

This script is idempotent — safe to run more than once.
"""

from __future__ import annotations

import sys
import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# SQL statements — each is idempotent
# ---------------------------------------------------------------------------

MIGRATION_STATEMENTS = [
    # campaign_day_sent
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'leads'
              AND column_name = 'campaign_day_sent'
        ) THEN
            ALTER TABLE leads
                ADD COLUMN campaign_day_sent INTEGER NOT NULL DEFAULT 0;
            RAISE NOTICE 'Column campaign_day_sent added.';
        ELSE
            RAISE NOTICE 'Column campaign_day_sent already exists — skipped.';
        END IF;
    END $$;
    """,

    # campaign_started_at
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'leads'
              AND column_name = 'campaign_started_at'
        ) THEN
            ALTER TABLE leads
                ADD COLUMN campaign_started_at TIMESTAMPTZ NULL;
            RAISE NOTICE 'Column campaign_started_at added.';
        ELSE
            RAISE NOTICE 'Column campaign_started_at already exists — skipped.';
        END IF;
    END $$;
    """,
]

# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def run_migration() -> None:
    """Execute the migration against the configured DATABASE_URL."""
    try:
        import os
        from dotenv import load_dotenv

        env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
        load_dotenv(env_path)

        database_url = os.getenv(
            "DATABASE_URL",
            "postgresql://crm_user:crm_password@localhost:5432/crm_whatsapp_db",
        )

        import psycopg2

        logger.info("Connecting to database…")
        conn = psycopg2.connect(database_url)
        conn.autocommit = True
        cur = conn.cursor()

        for i, stmt in enumerate(MIGRATION_STATEMENTS, start=1):
            logger.info(f"Running statement {i}/{len(MIGRATION_STATEMENTS)}…")
            cur.execute(stmt)

        cur.close()
        conn.close()
        logger.info("✅ Migration add_campaign_tracking completed successfully.")

    except ImportError as exc:
        logger.error(f"Missing dependency: {exc}. Install psycopg2-binary and python-dotenv.")
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Migration failed: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    run_migration()
