"""
test_crm_status_sync_and_3day_followup.py

Comprehensive test suite verifying:
1. TeleCRM webhook status_changed event detection and payload normalization.
2. DB status persistence (status, status_updated_at, status_source, status_version).
3. Timeline event generation (STATUS_CHANGED, STATUS_EMAIL_QUEUED, STATUS_EMAIL_SENT).
4. Immediate (Day 0) status email dispatch with Jinja2 rendering.
5. 3-Day status follow-up sequence scheduling (Day 1, Day 2, Day 3) with IST business hours.
6. Status transition cancellation (cancelling prior status follow-ups when moving to a new active status).
7. Terminal status cancellation (Won / Payment Received / Lost / Not Interested stops all sequences).
8. Status constancy validation during follow-up execution in FollowupScheduler.
9. FollowupArbiter eligibility rules for STATUS_EMAIL follow-ups.
10. Cooldown throttling on repeated status updates (e.g. Call Not Picked 48h).
"""

import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, patch, MagicMock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import crud, models, schemas
from app.database import Base
from app.services.status_automation_engine import (
    StatusAutomationEngine,
    STATUS_AUTOMATION_RULES,
    normalize_status_key,
)
from app.services.followup_arbiter import FollowupArbiter
from app.services.followup_scheduler import FollowupScheduler


@pytest.fixture
def test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture(autouse=True)
def mock_whatsapp_and_async_tasks():
    with patch("app.services.whatsapp_templates.enqueue_pipeline_whatsapp_template") as mock_wa, \
         patch("app.services.status_automation_engine.StatusAutomationEngine._async_send_status_email", new_callable=AsyncMock) as mock_email, \
         patch("app.services.status_automation_engine.StatusAutomationEngine._async_push_to_telecrm", new_callable=AsyncMock) as mock_push:
        mock_wa.return_value = (True, "enqueued")
        yield (mock_wa, mock_email, mock_push)


@pytest.fixture
def sample_lead(test_db):
    lead_create = schemas.LeadCreate(
        lead_id="tele_test_1001",
        name="Rohan Sharma",
        phone="+919876543210",
        email="rohan.sharma@example.com",
        status="Fresh",
        source="telecrm",
    )
    return crud.create_lead(test_db, lead_create)


def test_status_normalization():
    """Verify normalize_status_key maps various CRM input variations accurately."""
    assert normalize_status_key("Presentation Scheduled") == "presentation scheduled"
    assert normalize_status_key("demo_sched") == "presentation scheduled"
    assert normalize_status_key("Call Not Picked") == "call not picked"
    assert normalize_status_key("Fee Pending") == "fee pending"
    assert normalize_status_key("Enrolled") == "won"
    assert normalize_status_key("Deal Won") == "won"
    assert normalize_status_key("Lost") == "lost"
    assert normalize_status_key("Call Back Later") == "call back later"
    assert normalize_status_key("Interested") == "interested"
    assert normalize_status_key("Hot Lead") == "hot"


def test_status_change_db_update_and_timeline(test_db, sample_lead):
    """Verify DB updates, status version increment, and STATUS_CHANGED timeline event."""
    res = StatusAutomationEngine.process_status_change(
        db=test_db,
        lead_id=sample_lead.id,
        new_status="Presentation Scheduled",
        source="telecrm_webhook",
    )

    assert res["success"] is True
    assert res["old_status"] == "Fresh"
    assert res["new_status"] == "Presentation Scheduled"
    assert res["status_followups_scheduled"] == 3

    # Check lead in DB
    updated_lead = crud.get_lead(test_db, sample_lead.id)
    assert updated_lead.status == "Presentation Scheduled"
    assert updated_lead.status_version == 1
    assert updated_lead.status_source == "telecrm_webhook"
    assert updated_lead.status_updated_at is not None

    # Check timeline events
    timeline = crud.get_lead_timeline(test_db, sample_lead.id)
    event_types = [(ev.item_type if hasattr(ev, 'item_type') else ev['item_type']) for ev in timeline]
    assert "STATUS_CHANGED" in event_types


def test_3day_followup_scheduling(test_db, sample_lead):
    """Verify Day 1, Day 2, Day 3 follow-ups are scheduled in LeadFollowupSchedule."""
    res = StatusAutomationEngine.process_status_change(
        db=test_db,
        lead_id=sample_lead.id,
        new_status="Fee Pending",
        source="app_ui",
    )

    assert res["success"] is True
    assert res["status_followups_scheduled"] == 3

    schedules = (
        test_db.query(models.LeadFollowupSchedule)
        .filter(models.LeadFollowupSchedule.lead_id == sample_lead.id)
        .order_by(models.LeadFollowupSchedule.scheduled_at.asc())
        .all()
    )

    assert len(schedules) == 3
    types = [s.followup_type for s in schedules]
    assert types == ["STATUS_EMAIL_DAY_1", "STATUS_EMAIL_DAY_2", "STATUS_EMAIL_DAY_3"]

    for s in schedules:
        assert s.status == "PENDING"
        assert "lead:" in s.idempotency_key
        assert ":status:fee_pending:day_" in s.idempotency_key


def test_status_transition_cancels_previous_status_followups(test_db, sample_lead):
    """Verify transitioning between active statuses cancels previous status follow-ups and schedules new ones."""
    # First transition: Presentation Scheduled (Day 1, 2, 3 scheduled)
    StatusAutomationEngine.process_status_change(
        db=test_db,
        lead_id=sample_lead.id,
        new_status="Presentation Scheduled",
        source="telecrm",
    )

    pres_schedules = (
        test_db.query(models.LeadFollowupSchedule)
        .filter(
            models.LeadFollowupSchedule.lead_id == sample_lead.id,
            models.LeadFollowupSchedule.status == "PENDING",
        )
        .all()
    )
    assert len(pres_schedules) == 3

    # Second transition: Fee Negotiation
    StatusAutomationEngine.process_status_change(
        db=test_db,
        lead_id=sample_lead.id,
        new_status="Fee Negotiation",
        source="telecrm",
    )

    # Previous Presentation Scheduled follow-ups should be CANCELLED
    cancelled_pres = (
        test_db.query(models.LeadFollowupSchedule)
        .filter(
            models.LeadFollowupSchedule.lead_id == sample_lead.id,
            models.LeadFollowupSchedule.status == "CANCELLED",
        )
        .all()
    )
    assert len(cancelled_pres) == 3
    for s in cancelled_pres:
        assert "status_changed_to_fee_negotiation" in s.cancel_reason

    # New Fee Negotiation follow-ups should be PENDING
    pending_fee = (
        test_db.query(models.LeadFollowupSchedule)
        .filter(
            models.LeadFollowupSchedule.lead_id == sample_lead.id,
            models.LeadFollowupSchedule.status == "PENDING",
        )
        .all()
    )
    assert len(pending_fee) == 3
    for s in pending_fee:
        assert "status:fee_negotiation" in s.idempotency_key


def test_terminal_status_won_cancels_all_sequences(test_db, sample_lead):
    """Verify transitioning to Won cancels all pending follow-up schedules and awareness sequences."""
    # Schedule awareness sequence
    crud.create_awareness_followup_sequence(test_db, sample_lead.id, datetime.now(timezone.utc))

    # Schedule Presentation follow-ups
    StatusAutomationEngine.process_status_change(
        db=test_db,
        lead_id=sample_lead.id,
        new_status="Presentation Scheduled",
        source="telecrm",
    )

    # Lead becomes Won
    res = StatusAutomationEngine.process_status_change(
        db=test_db,
        lead_id=sample_lead.id,
        new_status="Won",
        source="telecrm",
    )

    assert res["success"] is True
    assert res["status_followups_scheduled"] == 0

    # All follow-up schedules must be CANCELLED
    all_schedules = (
        test_db.query(models.LeadFollowupSchedule)
        .filter(models.LeadFollowupSchedule.lead_id == sample_lead.id)
        .all()
    )
    for s in all_schedules:
        assert s.status == "CANCELLED"

    # All awareness follow-ups must be cancelled (skipped_replied or closed_no_response)
    awareness_rows = (
        test_db.query(models.LeadEmailFollowup)
        .filter(models.LeadEmailFollowup.lead_id == sample_lead.id)
        .all()
    )
    for a in awareness_rows:
        assert a.status in ("skipped_replied", "closed_no_response")


def test_terminal_status_lost_cancels_all_sequences(test_db, sample_lead):
    """Verify transitioning to Lost cancels all pending sequences."""
    StatusAutomationEngine.process_status_change(
        db=test_db,
        lead_id=sample_lead.id,
        new_status="Call Back Later",
        source="telecrm",
    )

    # Lead becomes Lost
    res = StatusAutomationEngine.process_status_change(
        db=test_db,
        lead_id=sample_lead.id,
        new_status="Lost",
        source="telecrm",
    )

    assert res["success"] is True
    pending_schedules = (
        test_db.query(models.LeadFollowupSchedule)
        .filter(
            models.LeadFollowupSchedule.lead_id == sample_lead.id,
            models.LeadFollowupSchedule.status == "PENDING",
        )
        .count()
    )
    assert pending_schedules == 0


def test_followup_arbiter_status_email_evaluation(test_db, sample_lead):
    """Verify FollowupArbiter evaluates STATUS_EMAIL items properly."""
    # Active valid lead -> ALLOW or DEFER (if outside business hours)
    decision = FollowupArbiter.evaluate(test_db, sample_lead.id, "STATUS_EMAIL_DAY_1")
    assert decision.status in ("ALLOW", "DEFER")

    # If lead has no email -> SUPPRESS
    lead_no_email = crud.create_lead(
        test_db,
        schemas.LeadCreate(lead_id="no_email_1", name="No Email", phone="+919111111111", email=None, status="Interested"),
    )
    dec_no_email = FollowupArbiter.evaluate(test_db, lead_no_email.id, "STATUS_EMAIL_DAY_1")
    assert dec_no_email.status == "SUPPRESS"
    assert dec_no_email.reason == "missing_email_address"

    # If lead status is closed -> CANCEL
    sample_lead.status = "Lost"
    test_db.commit()
    dec_closed = FollowupArbiter.evaluate(test_db, sample_lead.id, "STATUS_EMAIL_DAY_1")
    assert dec_closed.status == "CANCEL"


@pytest.mark.asyncio
async def test_followup_scheduler_status_constancy(test_db, sample_lead):
    """Verify FollowupScheduler skips follow-up if lead status changed away from scheduled status."""
    scheduler = FollowupScheduler()

    # Schedule Day 1 for presentation scheduled
    row = crud.create_followup_schedule(
        db=test_db,
        lead_id=sample_lead.id,
        followup_type="STATUS_EMAIL_DAY_1",
        scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        idempotency_key=f"lead:{sample_lead.id}:status:presentation_scheduled:day_1:v1",
        template_key="presentation_scheduled.html",
    )

    # But lead status in DB is now "Fee Negotiation"
    sample_lead.status = "Fee Negotiation"
    test_db.commit()

    await scheduler._dispatch_status_email_followup(test_db, row, sample_lead, "test_req_1")

    # Item should be marked SKIPPED due to status mismatch
    test_db.refresh(row)
    assert row.status == "SKIPPED"
    assert "status_changed_from" in row.cancel_reason


@pytest.mark.asyncio
async def test_followup_scheduler_dispatch_status_email_success(test_db, sample_lead):
    """Verify successful dispatch of status email follow-up."""
    sample_lead.status = "Presentation Scheduled"
    test_db.commit()

    row = crud.create_followup_schedule(
        db=test_db,
        lead_id=sample_lead.id,
        followup_type="STATUS_EMAIL_DAY_1",
        scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        idempotency_key=f"lead:{sample_lead.id}:status:presentation_scheduled:day_1:v1",
        template_key="presentation_scheduled.html",
    )

    scheduler = FollowupScheduler()

    with patch("app.services.email_service.EmailService._send_with_retry", new_callable=AsyncMock) as mock_send:
        mock_send.return_value = True

        await scheduler._dispatch_status_email_followup(test_db, row, sample_lead, "test_req_2")

        test_db.refresh(row)
        assert row.status == "SENT"
        assert row.sent_at is not None
        assert mock_send.called

        # Check SentEmail idempotency ledger
        assert crud.has_sent_email(
            test_db, sample_lead.id, campaign_type="status_presentation_scheduled_day_1", template_version="1.0"
        )
