"""
Migration: widen_status_columns_to_64
=====================================
Idempotently widens communication_events.delivery_status (previously VARCHAR(20)),
whatsapp_status, provider_status, email_status, and related lead/workflow status
columns to VARCHAR(64) so Meta provider statuses such as
``HELD_FOR_QUALITY_ASSESSMENT`` (27 chars) persist without truncation.

Safe to run repeatedly on live PostgreSQL databases. Automatically executed on
FastAPI startup via ``app.database_migration.apply_migrations``.

Usage (from backend/ directory):
    python migrations/widen_status_columns_to_64.py
"""

from __future__ import annotations

import logging
import os
import sys

# Ensure backend/ is importable when executed directly as a script
_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.database import engine
from app.database_migration import apply_migrations, verify_live_schema

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def run_migration() -> None:
    apply_migrations(engine)
    is_valid, details = verify_live_schema(engine)
    if not is_valid:
        logger.error(f"SCHEMA_VERIFICATION_FAILED | details={details}")
        sys.exit(1)
    logger.info(
        f"SCHEMA_VERIFICATION_PASSED | checked={len(details.get('checked_columns', {}))} columns"
    )


if __name__ == "__main__":
    run_migration()
