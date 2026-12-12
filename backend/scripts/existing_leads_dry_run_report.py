"""
Read-only dry-run audit for existing leads in PostgreSQL.

Evaluates email and WhatsApp consent independently via ConsentService without
modifying rows, fabricating consent, or queueing live outbound messages.
Outputs strictly PII-free summary JSON.

Usage (from backend/ directory):
    python scripts/existing_leads_dry_run_report.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

backend_dir = Path(__file__).resolve().parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from app.database import SessionLocal  # noqa: E402
from app.services.consent_service import ConsentService  # noqa: E402


def main() -> None:
    db = SessionLocal()
    try:
        report = ConsentService.evaluate_existing_leads_dry_run(db)
        print(json.dumps(report, indent=2))
    finally:
        db.close()


if __name__ == "__main__":
    main()
