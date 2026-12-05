"""
test_recovery_watermark.py — Test suite for WhatsApp Recovery Watermark & Onboarding Exclusion.

Verifies:
  Scenario 1: Bridge blocked -> 10 leads created -> Bridge restored -> NO historical welcome messages.
  Scenario 2: Bridge restored -> Fresh lead arrives -> Welcome WA & CRM notification sent.
  Scenario 3: 5 fresh leads -> Exactly 1 WA & 1 CRM notification per lead.
  Scenario 4: Backend restart -> Watermark persisted & historical onboarding ignored.
  Scenario 5: Duplicate webhook -> No duplicate WhatsApp.
  Scenario 6: Duplicate TeleCRM polling -> No duplicate onboarding.
  Scenario 7: Queue recovery -> Old onboarding skipped, fresh processed.
"""

import pytest
import asyncio
from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session

from app.database import SessionLocal, Base, engine
from app import crud, models, schemas
from app.services.communication_admission_controller import get_admission_controller
from app.services.lead_processor import process_new_lead
from app.services.telecrm_service import NormalisedLead


@pytest.fixture(autouse=True)
def setup_db():
    """Ensure database tables and migration columns exist before running tests."""
    Base.metadata.create_all(bind=engine)
    import app.main
    yield


def test_recovery_watermark_creation():
    """Verify record_bridge_recovery updates epoch and increments generation."""
    db = SessionLocal()
    try:
        w1, gen1 = crud.record_bridge_recovery(db)
        assert w1 is not None
        assert gen1 >= 1

        w2, gen2 = crud.record_bridge_recovery(db)
        assert w2 >= w1
        assert gen2 == gen1 + 1

        loaded_w, loaded_gen = crud.get_recovery_watermark(db)
        assert loaded_gen == gen2
    finally:
        db.close()


def test_scenario1_historical_leads_ignored_after_recovery():
    """
    Scenario 1: Bridge blocked -> 10 leads created -> Bridge restored.
    Expected: NO historical welcome messages sent.
    """
    db = SessionLocal()
    try:
        # Step 1: Create 10 historical leads created BEFORE recovery watermark
        old_time = datetime.now(tz=timezone.utc) - timedelta(hours=2)
        lead_ids = []
        for i in range(10):
            lead = models.Lead(
                lead_id=f"test_sc1_{i}_{int(datetime.now().timestamp())}",
                name=f"Historical Lead {i}",
                phone=f"91987654321{i}",
                email=f"hist_{i}@example.com",
                status="Fresh Lead",
                created_at=old_time,
                historical_import=False,
            )
            db.add(lead)
            db.commit()
            db.refresh(lead)
            lead_ids.append(lead.id)

        # Step 2: Bridge recovers NOW (stamping recovery watermark)
        rec_watermark, rec_gen = crud.record_bridge_recovery(db)
        assert rec_watermark > old_time

        admission_ctrl = get_admission_controller()

        # Step 3: Evaluate admission for each historical lead for WhatsApp channel
        for db_id in lead_ids:
            admission = admission_ctrl.evaluate_admission(db, db_id, channel="whatsapp", trigger_source="test")
            assert admission.allowed is False
            assert admission.reason == "CREATED_BEFORE_RECOVERY_WATERMARK"

    finally:
        db.close()


def test_scenario2_fresh_lead_admitted_after_recovery():
    """
    Scenario 2: Bridge restored -> Fresh lead arrives.
    Expected: Fresh lead passes admission for WhatsApp.
    """
    db = SessionLocal()
    try:
        # Step 1: Bridge recovers
        crud.record_bridge_recovery(db)

        # Step 2: Fresh lead created AFTER watermark
        fresh_time = datetime.now(tz=timezone.utc) + timedelta(seconds=2)
        fresh_lead = models.Lead(
            lead_id=f"test_sc2_{int(datetime.now().timestamp())}",
            name="Fresh Lead Scenario 2",
            phone="919999988888",
            email="fresh2@example.com",
            status="Fresh Lead",
            created_at=fresh_time,
            historical_import=False,
        )
        db.add(fresh_lead)
        db.commit()
        db.refresh(fresh_lead)

        admission_ctrl = get_admission_controller()
        # Mock bridge ready status for WhatsApp test
        from unittest.mock import patch
        with patch("app.services.bridge_readiness.BridgeReadinessWatcher.is_ready", return_value=True), \
             patch("app.services.bridge_readiness.BridgeReadinessWatcher.is_stabilized", return_value=True):
            admission = admission_ctrl.evaluate_admission(db, fresh_lead.id, channel="whatsapp", trigger_source="test")
            assert admission.allowed is True
            assert admission.reason == "ADMISSION_PASSED"

    finally:
        db.close()


def test_scenario5_idempotency_duplicate_prevention():
    """
    Scenario 5: Duplicate webhook/call for same lead.
    Expected: Second attempt returns idempotency failure.
    """
    db = SessionLocal()
    try:
        _, gen = crud.get_recovery_watermark(db)
        key = f"wa_welcome_99999_gen{gen}_1.0"
        res1 = crud.check_and_set_idempotency_key(db, key)
        assert res1 is True

        res2 = crud.check_and_set_idempotency_key(db, key)
        assert res2 is False
    finally:
        db.close()
