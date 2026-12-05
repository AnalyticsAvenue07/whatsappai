"""
Migration: add_template_tracking
==================================
Adds two template-tracking columns to the ``communication_events`` table:

    template_name    VARCHAR(100)  NULL
    message_version  VARCHAR(20)   NULL

These columns record which template and version was used for each outbound
communication, enabling audit trails and future A/B testing.

Usage (run from backend/ directory):
    python migrations/add_template_tracking.py

This script is idempotent — safe to run more than once.
"""

from __future__ import annotations

import logging
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SQL — idempotent (IF NOT EXISTS pattern)
# ---------------------------------------------------------------------------

MIGRATION_STATEMENTS = [
    # template_name
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'communication_events'
              AND column_name = 'template_name'
        ) THEN
            ALTER TABLE communication_events
                ADD COLUMN template_name VARCHAR(100) NULL;
            RAISE NOTICE 'Column template_name added to communication_events.';
        ELSE
            RAISE NOTICE 'Column template_name already exists — skipped.';
        END IF;
    END $$;
    """,

    # message_version
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'communication_events'
              AND column_name = 'message_version'
        ) THEN
            ALTER TABLE communication_events
                ADD COLUMN message_version VARCHAR(20) NULL;
            RAISE NOTICE 'Column message_version added to communication_events.';
        ELSE
            RAISE NOTICE 'Column message_version already exists — skipped.';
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
        logger.info("✅ Migration add_template_tracking completed successfully.")

    except ImportError as exc:
        logger.error(f"Missing dependency: {exc}. Install psycopg2-binary and python-dotenv.")
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Migration failed: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    run_migration()
