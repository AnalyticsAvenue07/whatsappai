"""
apply_historical_cutoff.py — One-time Migration Script.

Ensures that ALL existing past records in the CRM database are marked as historical
so they will NEVER receive automated Meta WhatsApp follow-up templates or drips.
Only newly arrived leads created after the activation cutoff will enter follow-up sequences.
"""

import sys
from pathlib import Path
from datetime import datetime, timezone

# Add backend directory to sys.path
backend_dir = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(backend_dir))

from app.database import SessionLocal
from app import models
from app.config import settings

def apply_historical_cutoff():
    db = SessionLocal()
    try:
        cutoff_str = getattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-08-26T17:00:00+05:30")
        try:
            cutoff_dt = datetime.fromisoformat(cutoff_str)
            if cutoff_dt.tzinfo is None:
                cutoff_dt = cutoff_dt.replace(tzinfo=timezone.utc)
        except Exception:
            cutoff_dt = datetime.now(tz=timezone.utc)

        print(f"Applying Historical Protection Cutoff: {cutoff_dt.isoformat()}")

        # 1. Fetch all leads created before cutoff timestamp or currently in DB
        leads_to_update = db.query(models.Lead).filter(
            models.Lead.created_at < cutoff_dt
        ).all()

        total_marked = 0
        for lead in leads_to_update:
            lead.historical_import = True
            lead.communication_pending = False
            total_marked += 1

        db.commit()
        print(f"Successfully marked {total_marked} existing leads as historical_import=True!")

        # 2. Verify TeleCRMSyncState has initial_sync_completed = True
        state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
        if not state:
            state = models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE")
            db.add(state)
        else:
            state.initial_sync_completed = True
            state.lock_state = "LIVE_MODE"
        db.commit()
        print("TeleCRMSyncState updated to LIVE_MODE.")

        # 3. Print verification stats
        total_leads = db.query(models.Lead).count()
        historical_leads = db.query(models.Lead).filter(models.Lead.historical_import == True).count()
        live_leads = db.query(models.Lead).filter(models.Lead.historical_import == False).count()
        print(f"\nVerification Results:")
        print(f"  Total Leads in DB       : {total_leads}")
        print(f"  Historical Leads (Safe) : {historical_leads}")
        print(f"  Upcoming / Live Leads   : {live_leads}")

    finally:
        db.close()

if __name__ == "__main__":
    apply_historical_cutoff()
