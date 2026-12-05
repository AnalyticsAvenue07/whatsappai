"""
Migration: add_communication_events
=====================================
Creates the ``communication_events`` table to store every outbound
communication record for a lead:

    id              SERIAL PRIMARY KEY
    lead_id         INTEGER REFERENCES leads(id) ON DELETE CASCADE
    channel         VARCHAR   -- 'whatsapp' | 'email' | 'crm_group'
    message_type    VARCHAR   -- 'WELCOME_WHATSAPP' | 'WELCOME_EMAIL' | 'CRM_NOTIFICATION'
    recipient       VARCHAR   -- phone / email / group name
    subject         VARCHAR   -- email subject (nullable)
    message         TEXT      -- message body
    delivery_status VARCHAR   -- 'sent' | 'failed' | 'skipped'
    created_at      TIMESTAMPTZ DEFAULT NOW()

This enables the Lead Details page to display a full chronological
communication timeline.

Usage (from backend/ directory):
    python migrations/add_communication_events.py

This script is idempotent — safe to run multiple times.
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
    # Create the table (idempotent via IF NOT EXISTS)
    """
    CREATE TABLE IF NOT EXISTS communication_events (
        id              SERIAL PRIMARY KEY,
        lead_id         INTEGER REFERENCES leads(id) ON DELETE CASCADE,
        channel         VARCHAR(50)  NOT NULL,
        message_type    VARCHAR(50)  NOT NULL,
        recipient       VARCHAR(255),
        subject         VARCHAR(500),
        message         TEXT,
        delivery_status VARCHAR(20)  NOT NULL DEFAULT 'sent',
        created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
    );
    """,

    # Indexes for fast timeline queries
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE tablename = 'communication_events'
              AND indexname = 'ix_communication_events_lead_id'
        ) THEN
            CREATE INDEX ix_communication_events_lead_id
                ON communication_events(lead_id);
            RAISE NOTICE 'Index ix_communication_events_lead_id created.';
        ELSE
            RAISE NOTICE 'Index ix_communication_events_lead_id already exists.';
        END IF;
    END $$;
    """,

    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE tablename = 'communication_events'
              AND indexname = 'ix_communication_events_created_at'
        ) THEN
            CREATE INDEX ix_communication_events_created_at
                ON communication_events(created_at);
            RAISE NOTICE 'Index ix_communication_events_created_at created.';
        ELSE
            RAISE NOTICE 'Index ix_communication_events_created_at already exists.';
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
        logger.info("✅ Migration add_communication_events completed successfully.")

    except ImportError as exc:
        logger.error(f"Missing dependency: {exc}. Install psycopg2-binary and python-dotenv.")
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Migration failed: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    run_migration()
