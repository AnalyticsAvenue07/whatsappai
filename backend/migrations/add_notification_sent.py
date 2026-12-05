"""
Migration: add_notification_sent
==================================
Adds the ``notification_sent`` idempotency-tracking column to the ``leads`` table:

    notification_sent    BOOLEAN NOT NULL DEFAULT FALSE

This column prevents duplicate CRM group WhatsApp notifications when TeleCRM
retries the same webhook event.  It is set to True only after the notification
is successfully delivered to the Crm Testing group.

Usage (run from backend/ directory):
    python migrations/add_notification_sent.py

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

MIGRATION_STATEMENTS = [
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'leads'
              AND column_name = 'notification_sent'
        ) THEN
            ALTER TABLE leads
                ADD COLUMN notification_sent BOOLEAN NOT NULL DEFAULT FALSE;
            RAISE NOTICE 'Column notification_sent added.';
        ELSE
            RAISE NOTICE 'Column notification_sent already exists — skipped.';
        END IF;
    END $$;
    """,
]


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
        logger.info("✅ Migration add_notification_sent completed successfully.")

    except ImportError as exc:
        logger.error(f"Missing dependency: {exc}. Install psycopg2-binary and python-dotenv.")
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Migration failed: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    run_migration()
