"""
Migration: add_awaiting_response

Adds three columns to the 'leads' table for the Admissions AI Agent:

  awaiting_response  BOOLEAN  NOT NULL DEFAULT FALSE
      Set to TRUE after the welcome WhatsApp greeting is sent.
      Set to FALSE as soon as the lead sends their first reply.
      The AI conversational pipeline is ONLY activated when this is TRUE.

  conversation_stage  VARCHAR(100)  NULLABLE
      Tracks where in the admissions funnel the lead is.
      Values: 'greeted' | 'interested' | 'course_inquiry' | 'fee_inquiry' |
              'enrollment' | 'handoff_requested' | 'enrolled'

  last_message_time  TIMESTAMPTZ  NULLABLE
      Timestamp of the most recent inbound message from the lead.
      Used for summary memory context (Rule 10).

Usage
-----
  python migrations/add_awaiting_response.py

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
        # ── awaiting_response ─────────────────────────────────────────────
        result = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name='leads' AND column_name='awaiting_response'"
            )
        )
        if result.fetchone():
            logger.info("Column 'awaiting_response' already exists — skipping.")
        else:
            conn.execute(
                text(
                    "ALTER TABLE leads "
                    "ADD COLUMN awaiting_response BOOLEAN NOT NULL DEFAULT FALSE"
                )
            )
            logger.info("✅ Added column 'awaiting_response' to leads table.")

        # ── conversation_stage ────────────────────────────────────────────
        result = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name='leads' AND column_name='conversation_stage'"
            )
        )
        if result.fetchone():
            logger.info("Column 'conversation_stage' already exists — skipping.")
        else:
            conn.execute(
                text(
                    "ALTER TABLE leads "
                    "ADD COLUMN conversation_stage VARCHAR(100)"
                )
            )
            logger.info("✅ Added column 'conversation_stage' to leads table.")

        # ── last_message_time ─────────────────────────────────────────────
        result = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name='leads' AND column_name='last_message_time'"
            )
        )
        if result.fetchone():
            logger.info("Column 'last_message_time' already exists — skipping.")
        else:
            conn.execute(
                text(
                    "ALTER TABLE leads "
                    "ADD COLUMN last_message_time TIMESTAMPTZ"
                )
            )
            logger.info("✅ Added column 'last_message_time' to leads table.")

        conn.commit()

    logger.info("Migration 'add_awaiting_response' completed successfully.")


if __name__ == "__main__":
    run_migration()
