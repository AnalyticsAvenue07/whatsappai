"""
Migration: add_handoff_started_at

Adds the 'handoff_started_at' column to the 'leads' table for the human handoff feature:
  handoff_started_at  TIMESTAMPTZ  NULLABLE

Usage
-----
  python migrations/add_handoff_started_at.py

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
        result = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name='leads' AND column_name='handoff_started_at'"
            )
        )
        if result.fetchone():
            logger.info("Column 'handoff_started_at' already exists — skipping.")
        else:
            conn.execute(
                text(
                    "ALTER TABLE leads "
                    "ADD COLUMN handoff_started_at TIMESTAMPTZ"
                )
            )
            logger.info("✅ Added column 'handoff_started_at' to leads table.")
        conn.commit()

    logger.info("Migration 'add_handoff_started_at' completed successfully.")


if __name__ == "__main__":
    run_migration()
