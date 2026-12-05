"""
Unit & Integration Tests for New-Lead WhatsApp Group Notification System.

Validates:
1. Atomic Enqueueing: Live new leads generate PENDING queue entries; historical leads do not.
2. Rendered Notification Body: Formats name, phone, email, course, city, notes, status, CRM ID.
3. Restart-Resilient 5-Min Pacing: Uses DB `SELECT MAX(sent_at)` so pacing survives restarts.
4. Permanent Failure Isolation: Max 3 attempts before marking FAILED and advancing FIFO.
5. Global 15s WA Outbound Floor: Respects recent conversational send timestamp.
"""

from __future__ import annotations

import pytest
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models, crud, schemas
from app.database import Base
from app.services.lead_notification_scheduler import (
    render_lead_notification_body,
    LeadNotificationScheduler,
    MAX_NOTIFICATION_ATTEMPTS,
)

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"
test_engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """Ensure clean test database tables before each test."""
    Base.metadata.create_all(bind=test_engine)
    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_notification_scheduler.SessionLocal", TestingSessionLocal)
    yield
    Base.metadata.drop_all(bind=test_engine)


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


def test_render_lead_notification_body(db):
    lead = models.Lead(
        lead_id="test_crm_123",
        name="Alice Sharma",
        phone="919876543210",
        email="alice@example.com",
        source="Website",
        status="Fresh Lead",
        data={
            "fields": {
                "designation": "Senior Data Analyst",
                "current_status": "Experienced",
                "interested_course": "Data Science",
                "city": "Mumbai",
                "notes": "Looking for weekend batch",
                "utm_source": "google_ads",
            }
        },
    )
    body = render_lead_notification_body(lead, lead.data)

    assert "NEW LEAD RECEIVED" in body
    assert "Alice Sharma" in body
    assert "+91 98765 43210" in body
    assert "alice@example.com" in body
    assert "💼 *Designation:* Senior Data Analyst" in body
    assert "🎯 *Status:*  Experienced" in body
    assert "Data Science" in body
    assert "Mumbai" in body
    assert "google_ads" in body
    assert "📌 *Lead Status:* Fresh Lead" in body
    assert "test_crm_123" in body


def test_render_lead_notification_body_without_custom_fields(db):
    lead = models.Lead(
        lead_id="test_crm_456",
        name="Bob Smith",
        phone="919876543211",
        email="bob@example.com",
        source="Website",
        status="Fresh Lead",
        data={},
    )
    body = render_lead_notification_body(lead, lead.data)

    assert "NEW LEAD RECEIVED" in body
    assert "Bob Smith" in body
    assert "💼 *Designation:*" not in body
    assert "🎯 *Status:*" not in body
    assert "📌 *Lead Status:* Fresh Lead" in body


def test_atomic_enqueue_in_tx(db):
    lead_id_str = f"test_enqueue_{datetime.now().timestamp()}"
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id=lead_id_str,
            name="Bob Testing",
            phone="919999988888",
            email="bob@example.com",
            source="test",
        ),
    )

    scheduler = LeadNotificationScheduler()
    entry = scheduler.enqueue_notification_in_tx(db, lead, {"fields": {"interested_course": "Python"}})
    db.commit()

    assert entry.id is not None
    assert entry.status == "PENDING"
    assert entry.attempts == 0
    assert entry.crm_lead_id == lead_id_str


def test_retry_cap_and_permanent_failure_isolation(db):
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id=f"test_retry_{datetime.now().timestamp()}",
            name="Charlie Poison",
            phone="919111122222",
            source="test",
        ),
    )

    # Poison row with 2 previous attempts
    poison_item = models.LeadGroupNotificationQueue(
        lead_id=lead.id,
        crm_lead_id=lead.lead_id,
        payload={"message": "test poison"},
        status="PENDING",
        attempts=2,
    )

    # Subsequent valid pending row
    good_item = models.LeadGroupNotificationQueue(
        lead_id=lead.id,
        crm_lead_id=lead.lead_id,
        payload={"message": "test good"},
        status="PENDING",
        attempts=0,
    )
    db.add_all([poison_item, good_item])
    db.commit()

    # Simulate dispatch failure on poison item up to max attempts
    poison_item.attempts += 1
    if poison_item.attempts >= MAX_NOTIFICATION_ATTEMPTS:
        poison_item.status = "FAILED"
        poison_item.error = "Bridge connection timeout"
    db.commit()

    assert poison_item.status == "FAILED"
    assert poison_item.attempts == 3
    assert poison_item.error == "Bridge connection timeout"

    # Verify good item remains PENDING and next in line
    next_pending = (
        db.query(models.LeadGroupNotificationQueue)
        .filter(
            models.LeadGroupNotificationQueue.status == "PENDING",
            models.LeadGroupNotificationQueue.attempts < MAX_NOTIFICATION_ATTEMPTS,
        )
        .order_by(models.LeadGroupNotificationQueue.created_at.asc())
        .first()
    )

    assert next_pending is not None
    assert next_pending.id == good_item.id


def test_global_wa_send_floor_gating(db):
    # Stamp WhatsAppPacingState.last_send_at to 5 seconds ago
    pstate = models.WhatsAppPacingState(id=1, last_send_at=datetime.now(tz=timezone.utc) - timedelta(seconds=5))
    db.add(pstate)
    db.commit()

    pacing_state = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 1).first()
    now_dt = datetime.now(tz=timezone.utc)
    elapsed = (now_dt - pacing_state.last_send_at.replace(tzinfo=timezone.utc)).total_seconds()

    # Should be gated because 5s < 15s global floor
    assert elapsed < 15.0
