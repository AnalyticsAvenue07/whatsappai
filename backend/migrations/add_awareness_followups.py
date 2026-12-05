"""
Migration: add_awareness_followups
====================================
Creates the ``lead_email_followups`` table for tracking the 5-stage Awareness
email nurturing sequence per lead.

Schema
------
    lead_email_followups (
        id            SERIAL PK,
        lead_id       INTEGER NOT NULL FK→leads(id) ON DELETE CASCADE,
        stage         INTEGER NOT NULL,           -- 0–4
        template_name VARCHAR(100) NOT NULL,
        scheduled_at  TIMESTAMPTZ NOT NULL,
        sent_at       TIMESTAMPTZ NULL,
        replied       BOOLEAN NOT NULL DEFAULT false,
        replied_at    TIMESTAMPTZ NULL,
        status        VARCHAR(30)  NOT NULL DEFAULT 'pending',
        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (lead_id, stage)
    )

Usage (run from backend/ directory):
    python migrations/add_awareness_followups.py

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
# SQL — each block is idempotent
# ---------------------------------------------------------------------------

MIGRATION_STATEMENTS = [
    # Create the table
    """
    CREATE TABLE IF NOT EXISTS lead_email_followups (
        id            SERIAL PRIMARY KEY,
        lead_id       INTEGER NOT NULL
                          REFERENCES leads(id) ON DELETE CASCADE,
        stage         INTEGER NOT NULL,
        template_name VARCHAR(100) NOT NULL,
        scheduled_at  TIMESTAMPTZ NOT NULL,
        sent_at       TIMESTAMPTZ,
        replied       BOOLEAN NOT NULL DEFAULT false,
        replied_at    TIMESTAMPTZ,
        status        VARCHAR(30) NOT NULL DEFAULT 'pending',
        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,

    # Unique index on (lead_id, stage) — prevents duplicate sequence rows
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE tablename = 'lead_email_followups'
              AND indexname  = 'uq_lead_followup_stage'
        ) THEN
            CREATE UNIQUE INDEX uq_lead_followup_stage
                ON lead_email_followups (lead_id, stage);
            RAISE NOTICE 'Index uq_lead_followup_stage created.';
        ELSE
            RAISE NOTICE 'Index uq_lead_followup_stage already exists — skipped.';
        END IF;
    END $$;
    """,

    # Performance index on scheduled_at for the scheduler query
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE tablename = 'lead_email_followups'
              AND indexname  = 'ix_followup_scheduled_at'
        ) THEN
            CREATE INDEX ix_followup_scheduled_at
                ON lead_email_followups (scheduled_at);
            RAISE NOTICE 'Index ix_followup_scheduled_at created.';
        ELSE
            RAISE NOTICE 'Index ix_followup_scheduled_at already exists — skipped.';
        END IF;
    END $$;
    """,

    # Performance index on status for the scheduler query
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE tablename = 'lead_email_followups'
              AND indexname  = 'ix_followup_status'
        ) THEN
            CREATE INDEX ix_followup_status
                ON lead_email_followups (status);
            RAISE NOTICE 'Index ix_followup_status created.';
        ELSE
            RAISE NOTICE 'Index ix_followup_status already exists — skipped.';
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
        logger.info("✅ Migration add_awareness_followups completed successfully.")

    except ImportError as exc:
        logger.error(f"Missing dependency: {exc}. Install psycopg2-binary and python-dotenv.")
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Migration failed: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    run_migration()
