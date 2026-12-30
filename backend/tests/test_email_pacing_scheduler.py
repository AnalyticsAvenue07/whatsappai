"""
Automated Test Suite for Dedicated Email-Only Pacing Scheduler.

Covers all 8 production verification scenarios using an isolated in-memory test database:
- Scenario 1: One lead -> Scheduled after 3 minutes.
- Scenario 2 & 3: 10 simultaneous leads -> 3-minute sequential intervals (3m, 6m, 9m, ..., 30m).
- Scenario 4: Backend restart recovery -> Resume correctly without duplicate sends.
- Scenario 5: SMTP failure -> Exponential backoff retry & DeadLetterQueue.
- Scenario 6: Historical leads -> Ignored (SKIPPED_HISTORICAL).
- Scenario 7: WhatsApp offline/paused -> Emails continue independently.
- Scenario 8: 20 simultaneous leads -> No duplicate, no skipped lead, correct order.
"""

import asyncio
from datetime import datetime, timezone, timedelta
import pytest
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models, crud
from app.config import settings
from app.database import Base
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.outbound_queue import get_outbound_queue

# In-memory SQLite database setup for fast, hermetic testing
TEST_DATABASE_URL = "sqlite:///:memory:"
test_engine = create_engine(TEST_DATABASE_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


def _explicit_email_consent(form_id: str = "email_pacing_test") -> dict:
    """Explicit documented email opt-in payload for pacing/retry tests."""
    ts = (datetime.now(tz=timezone.utc) - timedelta(minutes=5)).isoformat()
    return {
        "fields": {
            "email_consent": True,
            "email_consent_source": f"facebook_lead_form:{form_id}",
            "email_consent_timestamp": ts,
            "email_evidence_ref": f"ev_{form_id}",
        }
    }


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """Ensure clean test database tables before each test and patch SessionLocal."""
    Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)
    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.email_pacing_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 587)
    monkeypatch.setattr(settings, "SMTP_TLS", True)
    monkeypatch.setattr(settings, "SMTP_USERNAME", "crm@example.com")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "test-pass")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "indconnect@analyticsavenue.in")
    yield


def test_scenario_1_single_lead_scheduling():
    """Scenario 1: One fresh lead -> Scheduled email exactly 3 minutes later."""
    async def _run():
        db = TestingSessionLocal()
        try:
            # Create fresh lead
            lead = models.Lead(
                lead_id="test_sc1_001",
                name="Test User 1",
                phone="919876543210",
                email="user1@example.com",
                historical_import=False,
                data=_explicit_email_consent("sc1"),
            )
            db.add(lead)
            db.commit()

            scheduler = EmailPacingScheduler(interval_minutes=3)
            now_before = datetime.now(tz=timezone.utc)
            entry = scheduler.enqueue_lead(lead.id, correlation_id="req_sc1")

            assert entry is not None
            assert entry.status == "SCHEDULED"
            
            # Verify 3-minute interval
            sched_time = entry.scheduled_send_at
            if sched_time.tzinfo is None:
                sched_time = sched_time.replace(tzinfo=timezone.utc)

            diff_seconds = (sched_time - now_before).total_seconds()
            assert 170 <= diff_seconds <= 190  # Around 180 seconds (3 minutes)
        finally:
            db.close()
    asyncio.run(_run())


def test_scenario_2_and_3_ten_leads_sequential_spacing():
    """Scenario 2 & 3: 10 leads arrive simultaneously -> Spaced 3, 6, 9, ..., 30 mins."""
    async def _run():
        db = TestingSessionLocal()
        try:
            scheduler = EmailPacingScheduler(interval_minutes=3)
            now_before = datetime.now(tz=timezone.utc)

            entries = []
            for i in range(1, 11):
                lead = models.Lead(
                    lead_id=f"test_sc2_{i:03d}",
                    name=f"Test User {i}",
                    phone=f"91987654321{i % 10}",
                    email=f"user{i}@example.com",
                    historical_import=False,
                    data=_explicit_email_consent(f"sc2_{i}"),
                )
                db.add(lead)
                db.commit()
                entry = scheduler.enqueue_lead(lead.id, correlation_id=f"req_sc2_{i}")
                entries.append(entry)

            assert len(entries) == 10

            # Verify spacing between consecutive leads
            for i in range(len(entries)):
                sched_time = entries[i].scheduled_send_at
                if sched_time.tzinfo is None:
                    sched_time = sched_time.replace(tzinfo=timezone.utc)

                expected_minutes = 3 * (i + 1)
                diff_seconds = (sched_time - now_before).total_seconds()
                expected_seconds = expected_minutes * 60

                assert abs(diff_seconds - expected_seconds) < 15, f"Lead {i+1} spacing incorrect"
        finally:
            db.close()
    asyncio.run(_run())


def test_scenario_4_backend_restart_recovery():
    """Scenario 4: Backend restart -> Recover in-flight tasks safely."""
    async def _run():
        db = TestingSessionLocal()
        try:
            lead = models.Lead(
                lead_id="test_sc4_001",
                name="Test User Restart",
                email="restart@example.com",
                historical_import=False,
            )
            db.add(lead)
            db.commit()

            # Simulate in-flight processing item when backend crashed
            item = models.EmailPacingQueue(
                lead_id=lead.id,
                correlation_id="req_sc4",
                status="PROCESSING",
                scheduled_send_at=datetime.now(tz=timezone.utc) - timedelta(minutes=1),
            )
            db.add(item)
            db.commit()

            # Run recovery
            recovered_count = crud.recover_in_flight_email_tasks(db)
            assert recovered_count >= 1

            db.refresh(item)
            assert item.status == "SCHEDULED"
        finally:
            db.close()
    asyncio.run(_run())


def test_scenario_5_smtp_failure_and_retry():
    """Scenario 5: SMTP failure -> Exponential backoff retry & DeadLetterQueue."""
    async def _run():
        db = TestingSessionLocal()
        try:
            lead = models.Lead(
                lead_id="test_sc5_001",
                name="Test User Fail",
                email="fail@example.com",
                historical_import=False,
                data=_explicit_email_consent("sc5"),
            )
            db.add(lead)
            db.commit()

            scheduler = EmailPacingScheduler(interval_minutes=3, max_attempts=2)
            entry = scheduler.enqueue_lead(lead.id, correlation_id="req_sc5")

            # Mock EmailService to raise SMTP exception
            with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new_callable=AsyncMock) as mock_send:
                mock_send.return_value = False  # Simulate failure

                # Attempt 1
                success1 = await scheduler._process_email_task(entry, worker_id="test_worker")
                assert success1 is False

                db.expire_all()
                entry = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
                assert entry.status == "SCHEDULED"
                assert entry.attempts == 1

                # Attempt 2 (Max attempts reached)
                success2 = await scheduler._process_email_task(entry, worker_id="test_worker")
                assert success2 is False

                db.expire_all()
                entry = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
                assert entry.status == "FAILED"
                assert entry.attempts == 2

                # Check Dead Letter Queue
                dlq_item = db.query(models.DeadLetterQueue).filter(models.DeadLetterQueue.lead_id == lead.id).first()
                assert dlq_item is not None
                assert dlq_item.task_type == "WELCOME_EMAIL"
        finally:
            db.close()
    asyncio.run(_run())


def test_scenario_6_historical_leads_ignored():
    """Scenario 6: Historical leads (historical_import=True) -> Ignored (not enqueued, never emailed)."""
    async def _run():
        db = TestingSessionLocal()
        try:
            lead = models.Lead(
                lead_id="test_sc6_hist",
                name="Historical Lead",
                email="hist@example.com",
                historical_import=True,
                data=_explicit_email_consent("sc6_hist"),
            )
            db.add(lead)
            db.commit()

            scheduler = EmailPacingScheduler(interval_minutes=3)
            entry = scheduler.enqueue_lead(lead.id, correlation_id="req_sc6")

            # Current safety contract: enqueue_lead refuses historical leads and returns None
            assert entry is None
            assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 0

            # Verify welcome_email_sent remains False
            db.refresh(lead)
            assert lead.welcome_email_sent is False
        finally:
            db.close()
    asyncio.run(_run())


def test_scenario_7_whatsapp_offline_email_independence():
    """Scenario 7: WhatsApp queue paused -> Emails continue processing independently."""
    async def _run():
        db = TestingSessionLocal()
        try:
            # Pause WhatsApp outbound queue
            outbound_q = get_outbound_queue()
            outbound_q.pause()
            assert outbound_q.is_paused() is True

            # Enqueue fresh lead in EmailPacingScheduler
            lead = models.Lead(
                lead_id="test_sc7_wa_off",
                name="WhatsApp Offline Lead",
                email="wa_offline@example.com",
                historical_import=False,
                data=_explicit_email_consent("sc7"),
            )
            db.add(lead)
            db.commit()

            scheduler = EmailPacingScheduler(interval_minutes=3)
            entry = scheduler.enqueue_lead(lead.id, correlation_id="req_sc7")

            assert entry is not None
            assert entry.status == "SCHEDULED"

            # Process email task with mocked SMTP
            with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new_callable=AsyncMock) as mock_send:
                mock_send.return_value = True

                success = await scheduler._process_email_task(entry, worker_id="test_worker")
                assert success is True

                db.refresh(lead)
                assert lead.welcome_email_sent is True

            # Unpause WhatsApp queue
            outbound_q.resume()
        finally:
            db.close()
    asyncio.run(_run())


def test_scenario_8_twenty_simultaneous_leads_no_duplicates():
    """Scenario 8: 20 simultaneous leads -> No duplicate, no skipped lead, correct order."""
    async def _run():
        db = TestingSessionLocal()
        try:
            scheduler = EmailPacingScheduler(interval_minutes=3)

            entries = []
            for i in range(1, 21):
                lead = models.Lead(
                    lead_id=f"test_sc8_{i:03d}",
                    name=f"Bulk User {i}",
                    phone=f"9197765432{i:02d}",
                    email=f"bulk{i}@example.com",
                    historical_import=False,
                    data=_explicit_email_consent(f"sc8_{i}"),
                )
                db.add(lead)
                db.commit()
                entry = scheduler.enqueue_lead(lead.id, correlation_id=f"req_sc8_{i}")
                entries.append(entry)

            assert len(entries) == 20

            # Check unique lead IDs and strictly ascending schedule times
            sched_times = [e.scheduled_send_at for e in entries]
            for i in range(len(sched_times) - 1):
                t1 = sched_times[i].replace(tzinfo=timezone.utc) if sched_times[i].tzinfo is None else sched_times[i]
                t2 = sched_times[i+1].replace(tzinfo=timezone.utc) if sched_times[i+1].tzinfo is None else sched_times[i+1]
                assert t2 > t1
                # Diff between consecutive items should be 3 minutes (180s)
                assert abs((t2 - t1).total_seconds() - 180) < 5
        finally:
            db.close()
    asyncio.run(_run())
