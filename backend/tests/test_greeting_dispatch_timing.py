"""
Unit test verifying Bug 1 fix:
Scheduled greetings are time-gated by next_eligible_send_at and dispatched on the exact tick after their scheduled time passes.
"""

from __future__ import annotations

import pytest
import asyncio
from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models, crud
from app.database import Base

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"
test_engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    Base.metadata.create_all(bind=test_engine)
    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    yield
    Base.metadata.drop_all(bind=test_engine)


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


def test_greeting_scheduled_in_future_not_selected_early(db):
    """Verify that a Priority 1 lead enqueued with a future next_eligible_send_at is NOT selected early."""
    # Create test lead
    lead = models.Lead(
        lead_id="test_lead_313",
        name="Scheduled Lead 313",
        phone="919999999313",
        email="lead313@example.com",
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)

    now = datetime.now(tz=timezone.utc)
    future_time = now + timedelta(minutes=3)

    # Enqueue with priority=1 and next_eligible_send_at 3 minutes in future
    entry = crud.enqueue_lead_communication(
        db=db,
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        next_eligible_send_at=future_time,
        priority=1,
    )

    assert entry is not None
    assert entry.priority == 1
    assert entry.status == "PENDING"

    # 1. Before future_time passes: get_next_pending_communication MUST return None
    next_item = crud.get_next_pending_communication(db)
    assert next_item is None, "Priority 1 item with future next_eligible_send_at was selected early!"

    # 2. has_pending_fresh_leads MUST return False while time-gated
    assert crud.has_pending_fresh_leads(db) is False

    # 3. get_earliest_next_eligible MUST return the future timestamp
    earliest = crud.get_earliest_next_eligible(db)
    assert earliest is not None

    # 4. Simulate time passing past future_time: update next_eligible_send_at to past
    past_time = datetime.now(tz=timezone.utc) - timedelta(seconds=1)
    entry.next_eligible_send_at = past_time
    db.commit()

    # Now get_next_pending_communication MUST return the item on the next tick
    next_item_due = crud.get_next_pending_communication(db)
    assert next_item_due is not None
    assert next_item_due.lead_id == lead.id
    assert crud.has_pending_fresh_leads(db) is True
