"""
Migration: add_onboarding_workflow_state
======================================
Adds durable sequential onboarding workflow state columns to ``leads``
and ``scheduled_at`` to ``communication_events``.

Usage (run from backend/ directory):
    python migrations/add_onboarding_workflow_state.py

Idempotent — safe to run repeatedly.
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

MIGRATION_STATEMENTS = [
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'leads' AND column_name = 'workflow_stage'
        ) THEN
            ALTER TABLE leads ADD COLUMN workflow_stage VARCHAR(50) NOT NULL DEFAULT 'CRM_RECEIVED';
            CREATE INDEX IF NOT EXISTS ix_leads_workflow_stage ON leads(workflow_stage);
        END IF;
    END $$;
    """,
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'leads' AND column_name = 'workflow_stage_updated_at'
        ) THEN
            ALTER TABLE leads ADD COLUMN workflow_stage_updated_at TIMESTAMPTZ NULL;
        END IF;
    END $$;
    """,
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'leads' AND column_name = 'workflow_last_error'
        ) THEN
            ALTER TABLE leads ADD COLUMN workflow_last_error TEXT NULL;
        END IF;
    END $$;
    """,
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'leads' AND column_name = 'workflow_next_retry_at'
        ) THEN
            ALTER TABLE leads ADD COLUMN workflow_next_retry_at TIMESTAMPTZ NULL;
        END IF;
    END $$;
    """,
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'leads' AND column_name = 'workflow_attempts'
        ) THEN
            ALTER TABLE leads ADD COLUMN workflow_attempts INTEGER NOT NULL DEFAULT 0;
        END IF;
    END $$;
    """,
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'communication_events' AND column_name = 'scheduled_at'
        ) THEN
            ALTER TABLE communication_events ADD COLUMN scheduled_at TIMESTAMPTZ NULL;
            CREATE INDEX IF NOT EXISTS ix_communication_events_scheduled_at ON communication_events(scheduled_at);
        END IF;
    END $$;
    """,
]


def run_migration() -> None:
    """Execute the migration against DATABASE_URL."""
    try:
        import os
        from dotenv import load_dotenv
        import psycopg2

        env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
        load_dotenv(env_path)
        database_url = os.getenv(
            "DATABASE_URL",
            "postgresql://crm_user:crm_password@localhost:5432/crm_whatsapp_db",
        )

        logger.info("Connecting to database…")
        conn = psycopg2.connect(database_url)
        conn.autocommit = True
        cur = conn.cursor()

        for i, stmt in enumerate(MIGRATION_STATEMENTS, start=1):
            logger.info(f"Running statement {i}/{len(MIGRATION_STATEMENTS)}…")
            cur.execute(stmt)

        cur.close()
        conn.close()
        logger.info("Migration add_onboarding_workflow_state completed successfully.")
    except ImportError as exc:
        logger.error(f"Missing dependency: {exc}")
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Migration failed: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    run_migration()
