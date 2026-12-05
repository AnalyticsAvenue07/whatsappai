"""
Migration: add_welcome_tracking
================================
Adds three idempotency-tracking columns to the ``leads`` table:

    welcome_email_sent      BOOLEAN NOT NULL DEFAULT FALSE
    welcome_whatsapp_sent   BOOLEAN NOT NULL DEFAULT FALSE
    welcome_sent_at         TIMESTAMPTZ NULL

These columns prevent duplicate greeting emails and WhatsApp messages
when TeleCRM retries the same webhook.

Usage (run from backend/ directory):
    python migrations/add_welcome_tracking.py

Or with psql directly:
    psql $DATABASE_URL -f migrations/add_welcome_tracking.sql

This script is idempotent — it uses IF NOT EXISTS / column-existence
checks so it is safe to run more than once.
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
# SQL statements — each is idempotent (DO $$ ... IF NOT EXISTS pattern)
# ---------------------------------------------------------------------------

MIGRATION_STATEMENTS = [
    # welcome_email_sent
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'leads'
              AND column_name = 'welcome_email_sent'
        ) THEN
            ALTER TABLE leads
                ADD COLUMN welcome_email_sent BOOLEAN NOT NULL DEFAULT FALSE;
            RAISE NOTICE 'Column welcome_email_sent added.';
        ELSE
            RAISE NOTICE 'Column welcome_email_sent already exists — skipped.';
        END IF;
    END $$;
    """,

    # welcome_whatsapp_sent
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'leads'
              AND column_name = 'welcome_whatsapp_sent'
        ) THEN
            ALTER TABLE leads
                ADD COLUMN welcome_whatsapp_sent BOOLEAN NOT NULL DEFAULT FALSE;
            RAISE NOTICE 'Column welcome_whatsapp_sent added.';
        ELSE
            RAISE NOTICE 'Column welcome_whatsapp_sent already exists — skipped.';
        END IF;
    END $$;
    """,

    # welcome_sent_at
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'leads'
              AND column_name = 'welcome_sent_at'
        ) THEN
            ALTER TABLE leads
                ADD COLUMN welcome_sent_at TIMESTAMPTZ NULL;
            RAISE NOTICE 'Column welcome_sent_at added.';
        ELSE
            RAISE NOTICE 'Column welcome_sent_at already exists — skipped.';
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

        # Load .env from backend/ (two levels up from this file)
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
        logger.info("✅ Migration add_welcome_tracking completed successfully.")

    except ImportError as exc:
        logger.error(f"Missing dependency: {exc}. Install psycopg2-binary and python-dotenv.")
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Migration failed: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    run_migration()
