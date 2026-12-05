"""
Migration: add_lead_group_notification_queue
============================================
Creates the ``lead_group_notification_queue`` table for 5-minute paced WhatsApp
group notifications to the internal "Crm Testing" group.

Usage (run from backend/ directory):
    python migrations/add_lead_group_notification_queue.py

Idempotent: Uses IF NOT EXISTS / table existence checks.
"""

from __future__ import annotations

import os
import sys
import logging
from sqlalchemy import create_engine, text

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS lead_group_notification_queue (
    id SERIAL PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    crm_lead_id VARCHAR NULL,
    payload JSONB NULL,
    status VARCHAR(30) NOT NULL DEFAULT 'PENDING',
    attempts INTEGER NOT NULL DEFAULT 0,
    sent_at TIMESTAMPTZ NULL,
    error TEXT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS ix_lead_group_notification_queue_id ON lead_group_notification_queue(id);
CREATE INDEX IF NOT EXISTS ix_lead_group_notification_queue_lead_id ON lead_group_notification_queue(lead_id);
CREATE INDEX IF NOT EXISTS ix_lead_group_notification_queue_crm_lead_id ON lead_group_notification_queue(crm_lead_id);
CREATE INDEX IF NOT EXISTS ix_lead_group_notification_queue_status ON lead_group_notification_queue(status);
CREATE INDEX IF NOT EXISTS ix_lead_group_notification_queue_sent_at ON lead_group_notification_queue(sent_at);
CREATE INDEX IF NOT EXISTS ix_lead_group_notification_queue_created_at ON lead_group_notification_queue(created_at);
"""

def run_migration() -> None:
    db_url = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/crm_whatsapp")
    logger.info(f"Running migration add_lead_group_notification_queue against DB: {db_url}")
    engine = create_engine(db_url)
    with engine.begin() as connection:
        connection.execute(text(CREATE_TABLE_SQL))
    logger.info("Migration add_lead_group_notification_queue completed successfully ✅")

if __name__ == "__main__":
    run_migration()
