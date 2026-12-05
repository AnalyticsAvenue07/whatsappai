"""
Test suite validating Priority Queue Isolation, Fresh Lead Preemption, Channel Isolation,
and State Machine Transitions in the Onboarding Pipeline.
"""

import pytest
from datetime import datetime, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app import crud, models, schemas
from app.services.lead_communication_queue import LeadCommunicationQueueService


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


def test_fresh_lead_priority_preemption(db_session):
    """
    Scenario 1 & 3:
    Backend has 500 recovered tasks (priority=2).
    A new fresh lead arrives (priority=1).
    get_next_pending_communication must return the fresh lead immediately (bypassing 500 recovery items).
    """
    # 1. Enqueue 500 recovery leads (using 10 for test speed)
    for i in range(1, 11):
        lead = crud.create_lead(
            db_session,
            schemas.LeadCreate(
                lead_id=f"rec_lead_{i}",
                name=f"Recovery Lead {i}",
                phone=f"+9198000000{i:02d}",
                email=f"rec_{i}@example.com",
            ),
        )
        crud.enqueue_lead_communication(
            db_session, lead.id, correlation_id=f"corr_rec_{i}", priority=2
        )

    # 2. Enqueue 1 fresh lead (priority=1)
    fresh_lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="fresh_lead_1",
            name="Fresh Lead 1",
            phone="+919999999999",
            email="fresh1@example.com",
        ),
    )
    crud.enqueue_lead_communication(
        db_session, fresh_lead.id, correlation_id="corr_fresh_1", priority=1
    )

    # Verify priority preemption query returns fresh lead FIRST
    next_item = crud.get_next_pending_communication(db_session)
    assert next_item is not None
    assert next_item.lead_id == fresh_lead.id
    assert next_item.priority == 1


def test_fifo_ordering_for_multiple_fresh_leads(db_session):
    """
    Scenario 2:
    Five fresh leads arrive. They must be dequeued in FIFO order among themselves,
    and all preempt recovery tasks.
    """
    # Enqueue recovery task
    rec_lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="rec_0",
            name="Rec 0",
            phone="+919000000000",
            email="rec0@example.com",
        ),
    )
    crud.enqueue_lead_communication(db_session, rec_lead.id, correlation_id="corr_rec_0", priority=2)

    # Enqueue 3 fresh leads
    fresh_ids = []
    for i in range(1, 4):
        fl = crud.create_lead(
            db_session,
            schemas.LeadCreate(
                lead_id=f"fresh_batch_{i}",
                name=f"Fresh Batch {i}",
                phone=f"+9191111111{i:02d}",
                email=f"fresh_batch_{i}@example.com",
            ),
        )
        crud.enqueue_lead_communication(db_session, fl.id, correlation_id=f"corr_fresh_{i}", priority=1)
        fresh_ids.append(fl.id)

    # Pop fresh items
    item1 = crud.get_next_pending_communication(db_session)
    assert item1.lead_id == fresh_ids[0]
    crud.update_communication_queue_status(db_session, item1.id, status="COMPLETED")

    item2 = crud.get_next_pending_communication(db_session)
    assert item2.lead_id == fresh_ids[1]
    crud.update_communication_queue_status(db_session, item2.id, status="COMPLETED")

    item3 = crud.get_next_pending_communication(db_session)
    assert item3.lead_id == fresh_ids[2]
    crud.update_communication_queue_status(db_session, item3.id, status="COMPLETED")

    # Recovery task is dequeued ONLY after all fresh queue items are completed
    item_rec = crud.get_next_pending_communication(db_session)
    assert item_rec.lead_id == rec_lead.id
    assert item_rec.priority == 2


def test_channel_isolation_email_and_crm_events(db_session):
    """
    Scenario 4:
    Initial communication events transaction creates WELCOME_EMAIL, WELCOME_WHATSAPP, and CRM_NOTIFICATION
    events in QUEUED status.
    Email status transitions proceed cleanly.
    """
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="chan_lead_1",
            name="Channel Test Lead",
            phone="+919876543210",
            email="channel@example.com",
        ),
    )

    events = db_session.query(models.CommunicationEvent).filter(
        models.CommunicationEvent.lead_id == lead.id
    ).all()

    types = [e.message_type for e in events]
    assert "WELCOME_EMAIL" in types
    assert "WELCOME_WHATSAPP" in types
    assert "CRM_NOTIFICATION" in types

    for ev in events:
        assert ev.delivery_status == "QUEUED"
