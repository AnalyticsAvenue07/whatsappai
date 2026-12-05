"""
Regression test suite for Onboarding Pipeline Forensic Fixes.
Validates:
  1. Fresh leads enqueued with priority 1 receive queue_position=1 and immediate eligibility (no pacing delay).
  2. get_next_pending_communication() ensures fresh pending leads preempt low-priority processing orphans.
  3. _process_queue_item() handles recovery watermark checks without raising NameError ('norm_lead').
  4. cascade_queue_eligibility() excludes priority=1 fresh leads from time-gating.
"""

import pytest
from datetime import datetime, timedelta, timezone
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


def test_fresh_lead_queue_position_and_immediate_eligibility(db_session):
    """
    BUG-1 & BUG-2 Fix Verification:
    When 10 recovery tasks (priority=2) exist in the queue,
    a newly enqueued fresh lead (priority=1) MUST receive:
    - priority = 1
    - queue_position = 1 (calculated within priority 1 tier)
    - next_eligible_send_at = None (immediate execution)
    """
    # 1. Add 10 recovery tasks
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

    # 2. Enqueue fresh lead
    fresh_lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="fresh_manual_lead_1",
            name="Fresh Lead Manual",
            phone="+919999911111",
            email="fresh_manual@example.com",
        ),
    )
    entry = crud.enqueue_lead_communication(
        db_session, fresh_lead.id, correlation_id="corr_fresh_manual", priority=1
    )

    assert entry is not None
    assert entry.priority == 1
    assert entry.queue_position == 1  # Corrected from position 11
    assert entry.next_eligible_send_at is None  # Immediate eligibility


def test_fresh_lead_preempts_recovery_orphan(db_session):
    """
    BUG-3 Fix Verification:
    An orphaned processing task exists with priority=2 (Recovery).
    A new fresh lead (priority=1) arrives.
    get_next_pending_communication MUST return the fresh lead, preempting the recovery orphan.
    """
    # 1. Recovery lead in PROCESSING state (orphan)
    rec_lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="rec_orphan_1",
            name="Recovery Orphan",
            phone="+919888800000",
            email="orphan@example.com",
        ),
    )
    orphan_entry = crud.enqueue_lead_communication(
        db_session, rec_lead.id, correlation_id="corr_orphan", priority=2
    )
    crud.update_communication_queue_status(db_session, orphan_entry.id, status="PROCESSING")

    # 2. Fresh lead enqueued (priority=1, PENDING)
    fresh_lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="fresh_preempt_1",
            name="Fresh Preempt",
            phone="+919999922222",
            email="preempt@example.com",
        ),
    )
    crud.enqueue_lead_communication(
        db_session, fresh_lead.id, correlation_id="corr_preempt", priority=1
    )

    # 3. Fetch next pending communication
    next_item = crud.get_next_pending_communication(db_session)
    assert next_item is not None
    assert next_item.lead_id == fresh_lead.id
    assert next_item.priority == 1


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_watermark_recovery_skip_no_nameerror(db_session, monkeypatch):
    """
    BUG-4 Fix Verification:
    Processing a lead item created before the recovery watermark MUST NOT raise
    NameError: name 'norm_lead' is not defined.
    """
    # Set recovery watermark to current time + 1 hour
    now = datetime.now(tz=timezone.utc)
    state = models.TeleCRMSyncState(
        id=1,
        bridge_recovery_epoch=now + timedelta(hours=1),
        recovery_generation=1,
    )
    db_session.add(state)
    db_session.commit()

    # Create lead created in the past (before watermark)
    past_lead = models.Lead(
        lead_id="past_lead_1",
        name="Past Lead",
        phone="+919777700000",
        email="past@example.com",
        created_at=now - timedelta(hours=2),
        historical_import=False,
    )
    db_session.add(past_lead)
    db_session.commit()

    queue_entry = models.LeadCommunicationQueue(
        lead_id=past_lead.id,
        correlation_id="corr_past",
        status="PENDING",
        priority=1,
        queue_position=1,
        created_at=now - timedelta(hours=2),
    )
    db_session.add(queue_entry)
    db_session.commit()

    entry_id = queue_entry.id

    # Mock SessionLocal to return new sessions bound to our test engine
    db_session.expire_all()
    monkeypatch.setattr("app.services.lead_communication_queue.SessionLocal", lambda: db_session)

    service = LeadCommunicationQueueService()
    # Execute processing — must complete cleanly without NameError exception
    success = await service._process_queue_item(queue_entry, worker_id="test_worker")
    assert success is True

    # Check updated queue status in DB
    updated_entry = db_session.query(models.LeadCommunicationQueue).filter(
        models.LeadCommunicationQueue.id == entry_id
    ).first()
    assert updated_entry is not None
    assert updated_entry.status == "SKIPPED_BRIDGE_RECOVERY"


def test_cascade_eligibility_excludes_fresh_leads(db_session):
    """
    BUG-6 Fix Verification:
    cascade_queue_eligibility() MUST ONLY stamp timestamps on recovery tasks (priority > 1)
    and leave fresh leads (priority = 1) untouched.
    """
    # Add fresh lead
    fl = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="fresh_cascade_1",
            name="Fresh Cascade",
            phone="+919666600000",
            email="fresh_casc@example.com",
        ),
    )
    fl_entry = crud.enqueue_lead_communication(
        db_session, fl.id, correlation_id="corr_fl_casc", priority=1
    )

    # Add recovery lead
    rl = crud.create_lead(
        db_session,
        schemas.LeadCreate(
            lead_id="rec_cascade_1",
            name="Rec Cascade",
            phone="+919555500000",
            email="rec_casc@example.com",
        ),
    )
    rl_entry = crud.enqueue_lead_communication(
        db_session, rl.id, correlation_id="corr_rl_casc", priority=2
    )

    # Perform cascade
    crud.cascade_queue_eligibility(
        db_session, completed_lead_id=999, min_delay_secs=300, max_delay_secs=600
    )

    db_session.refresh(fl_entry)
    db_session.refresh(rl_entry)

    # Fresh lead remains unaffected (next_eligible_send_at is None)
    assert fl_entry.next_eligible_send_at is None

    # Recovery task receives future timestamp
    assert rl_entry.next_eligible_send_at is not None
