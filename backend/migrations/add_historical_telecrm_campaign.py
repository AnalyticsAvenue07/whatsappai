"""
Migration: add_historical_telecrm_campaign
========================================
Creates the tables required for the dedicated Historical TeleCRM Outreach Campaign:
  - lead_consent_records
  - historical_campaign_runs
  - historical_campaign_channel_pacing
  - historical_campaign_events

Usage (run from backend/ directory):
    python migrations/add_historical_telecrm_campaign.py

Idempotent: safe to run repeatedly on live PostgreSQL without printing credentials.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

backend_dir = Path(__file__).resolve().parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from app.database import Base, engine
from app import models  # noqa: F401 - register models on Base.metadata
from app.database_migration import apply_migrations

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def run_migration() -> None:
    """Apply idempotent schema creation and migrations for historical TeleCRM campaign."""
    logger.info("Running migration add_historical_telecrm_campaign...")
    Base.metadata.create_all(bind=engine)
    apply_migrations(engine)
    logger.info("Migration add_historical_telecrm_campaign completed successfully.")


if __name__ == "__main__":
    run_migration()
