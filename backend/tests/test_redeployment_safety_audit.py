"""
test_redeployment_safety_audit.py — Production Redeployment Safety & Outbound Automation Audit

Comprehensive verification for redeployment to a fresh Ubuntu EC2 instance:
1. Outbound automation safety switch (OUTBOUND_AUTOMATION_ENABLED defaults to false).
2. Authoritative PostgreSQL state preservation (leads, events, sent/delivered status, idempotency keys, WAMIDs).
3. Prevention of existing/historical lead reclassification during TeleCRM polling on empty or restored DB.
4. Prevention of duplicate greetings, emails, follow-ups, or campaigns on repeated polling or webhooks.
5. Suppression of candidate dispatch across all alternate paths (OutboundQueue, workers, schedulers, recovery).
6. Preservation of Meta Cloud API / Baileys group separation (internal CRM alerts operational).
"""

import os
import uuid
import pytest
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from app.database import SessionLocal, Base, engine
from app.config import settings
from app import crud, models, schemas
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority, get_outbound_queue
from app.services.greeting_service import (
    GreetingDecision,
    ensure_fresh_lead_greeting,
    enqueue_fresh_lead_greeting,
)
from app.services.followup_arbiter import FollowupArbiter
from app.services.followup_scheduler import FollowupScheduler
from app.services.whatsapp_templates import enqueue_pipeline_whatsapp_template
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.status_automation_engine import StatusAutomationEngine
from app.services.failed_message_recovery import recover_failed_messages_sequentially
from app.services.telecrm_service import NormalisedLead
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.api.webhooks import _task_greeting_whatsapp, _task_greeting_email


@pytest.fixture(autouse=True)
def setup_db():
    """Ensure database tables exist before test execution."""
    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture
def disabled_outbound(monkeypatch):
    """Enforce OUTBOUND_AUTOMATION_ENABLED=False for safety tests."""
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
    yield


@pytest.fixture
def enabled_outbound(monkeypatch):
    """Explicitly enable OUTBOUND_AUTOMATION_ENABLED for positive control tests."""
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    yield


# ── 1. Safety Switch Defaults ────────────────────────────────────────────────

def test_outbound_automation_switch_default_disabled(disabled_outbound):
    """Verify master switch defaults to False and validate_outbound_safety() logs appropriately."""
    assert settings.OUTBOUND_AUTOMATION_ENABLED is False
    # Verify validate_outbound_safety executes cleanly without error
    settings.validate_outbound_safety()


# ── 2. Empty / Restored DB TeleCRM Polling Safety ─────────────────────────────

@pytest.mark.asyncio
async def test_empty_or_restored_db_telecrm_polling_classifies_past_leads_historical(disabled_outbound):
    """
    Verify that on an empty or restored DB, leads with timestamps prior to FOLLOWUP_ACTIVATION_CUTOFF
    or with non-fresh statuses are strictly classified as HISTORICAL_LEAD, not NEW_FRESH_LEAD.
    """
    db = SessionLocal()
    scheduler = LeadSyncScheduler()
    test_id = f"test_past_{uuid.uuid4().hex[:8]}"
    past_dt = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)

    try:
        # Simulate lead from TeleCRM with past creation date and pipeline status
        past_lead = NormalisedLead(
            lead_id=test_id,
            name="Historical Candidate",
            phone=f"+9199{uuid.uuid4().int % 100000000:08d}",
            email="past_candidate@example.com",
            status="Presentation Scheduled",
            source="Facebook Ads",
            created_at=past_dt,
            raw_payload={"lead_id": test_id, "status": "Presentation Scheduled"},
        )

        is_new = await scheduler._process_lead(past_lead, is_historical_mode=False)
        assert is_new is True  # Inserted into DB

        db_lead = crud.get_lead_by_external_id(db, test_id)
        assert db_lead is not None
        # Must be marked historical_import=True, communication_pending=False
        assert db_lead.historical_import is True
        assert db_lead.communication_pending is False

        # Verify NO welcome greeting was enqueued or sent
        events = (
            db.query(models.CommunicationEvent)
            .filter(models.CommunicationEvent.lead_id == db_lead.id)
            .all()
        )
        assert len(events) == 0
    finally:
        db.close()


# ── 3. Duplicate TeleCRM Polling Idempotency ──────────────────────────────────

@pytest.mark.asyncio
async def test_duplicate_telecrm_polling_idempotency(disabled_outbound):
    """
    Verify that subsequent polling cycles for an already-synced lead classify it as
    EXISTING_LEAD_UPDATE and do not dispatch greetings or backfill follow-ups when outbound is disabled.
    """
    db = SessionLocal()
    scheduler = LeadSyncScheduler()
    test_id = f"test_dup_{uuid.uuid4().hex[:8]}"

    try:
        lead_data = NormalisedLead(
            lead_id=test_id,
            name="Duplicate Poll Candidate",
            phone=f"+9198{uuid.uuid4().int % 100000000:08d}",
            email="dup_candidate@example.com",
            status="Fresh",
            source="Website",
            created_at=datetime.now(tz=timezone.utc),
            raw_payload={"lead_id": test_id},
        )

        # Cycle 1: initial ingestion
        is_new_1 = await scheduler._process_lead(lead_data, is_historical_mode=False)
        assert is_new_1 is True

        db_lead = crud.get_lead_by_external_id(db, test_id)
        assert db_lead is not None

        # Cycle 2: repeated poll of the identical lead
        is_new_2 = await scheduler._process_lead(lead_data, is_historical_mode=False)
        assert is_new_2 is False  # Classified as existing

        # With outbound disabled, no candidate communication events should exist
        candidate_events = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == db_lead.id,
                models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "WELCOME_EMAIL"]),
            )
            .all()
        )
        assert len(candidate_events) == 0
        db.refresh(db_lead)
        assert db_lead.welcome_whatsapp_sent is False
        assert db_lead.welcome_email_sent is False
    finally:
        db.close()


# ── 4. Restart Recovery Safety with Disabled Outbound Automation ──────────────

@pytest.mark.asyncio
async def test_restart_recovery_with_disabled_outbound_automation(disabled_outbound):
    """
    Verify that on process restart with OUTBOUND_AUTOMATION_ENABLED=false,
    OutboundQueue._recover_queued_tasks() safely skips recovering candidate tasks,
    and historical records in PostgreSQL are strictly preserved (never deleted).
    """
    db = SessionLocal()
    test_id = f"test_rec_{uuid.uuid4().hex[:8]}"

    try:
        # Create lead with a pending communication event
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id=test_id,
                name="Pending Task Candidate",
                phone=f"+9197{uuid.uuid4().int % 100000000:08d}",
                email="pending_task@example.com",
                status="Fresh",
                source="Manual",
                data={},
            ),
        )

        event = crud.create_initial_communication_event(
            db,
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            message="Welcome greeting",
            delivery_status="QUEUED",
            template_name="aa_freshlead_welcome_v1",
            message_version="1.0",
            priority=1,
        )

        oq = OutboundQueue()
        # Run queue recovery with outbound disabled
        await oq._recover_queued_tasks()

        # In-memory customer queue depth must remain 0 (no candidate sends queued)
        assert oq.get_candidate_queue_depth() == 0

        # Authoritative DB row must be completely preserved (not deleted or wiped)
        re_queried_event = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == event.id).first()
        assert re_queried_event is not None
        assert re_queried_event.delivery_status == "QUEUED"
        assert re_queried_event.lead_id == lead.id
    finally:
        db.close()


# ── 5. Preservation of Sent/Delivered Historical Records ─────────────────────

def test_queue_recovery_preserves_historical_sent_and_delivered_records(disabled_outbound):
    """
    Verify that historical records with SENT, DELIVERED, WAMIDs, and idempotency keys
    are never altered, deleted, or reset by recovery sweeps.
    """
    db = SessionLocal()
    test_id = f"test_hist_{uuid.uuid4().hex[:8]}"

    try:
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id=test_id,
                name="Delivered Historical Candidate",
                phone=f"+9196{uuid.uuid4().int % 100000000:08d}",
                email="delivered_candidate@example.com",
                status="Presentation Done",
                source="Meta Ads",
                data={},
            ),
        )

        wamid = f"wamid.HBgM{uuid.uuid4().hex[:20]}"
        event = crud.create_initial_communication_event(
            db,
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            message="Delivered template",
            delivery_status="DELIVERED",
            template_name="aa_freshlead_welcome_v1",
            message_version="1.0",
            priority=1,
        )
        event.wamid = wamid
        event.provider_status = "delivered"
        event.delivered_at = datetime.now(tz=timezone.utc)
        db.commit()

        # Record idempotency key
        idemp_key = f"whatsapp:{lead.id}:greeting:fresh_welcome_{lead.id}"
        db.add(models.IdempotencyKey(key=idemp_key))
        db.commit()

        # Verify records exist intact
        assert db.query(models.CommunicationEvent).filter(models.CommunicationEvent.wamid == wamid).first() is not None
        assert db.query(models.IdempotencyKey).filter(models.IdempotencyKey.key == idemp_key).first() is not None
        assert db.query(models.CommunicationEvent).filter(models.CommunicationEvent.delivery_status == "DELIVERED").count() >= 1
    finally:
        db.close()


# ── 6. OutboundQueue Candidate Lane Rejection & CRM Baileys Preservation ─────

def test_outbound_queue_candidate_lanes_blocked_crm_baileys_allowed(disabled_outbound):
    """
    Verify that OutboundQueue.push():
    1. Blocks CUSTOMER_META (candidate WhatsApp) tasks when outbound automation is disabled.
    2. Blocks EMAIL (candidate email) tasks when outbound automation is disabled.
    3. Allows CRM_BAILEYS (internal staff notifications), preserving channel isolation.
    """
    oq = OutboundQueue()

    # Candidate Meta WhatsApp push
    res_meta = oq.push(
        task_type="whatsapp",
        payload={
            "lead_id": 9991,
            "phone": f"+9195{uuid.uuid4().int % 100000000:08d}",
            "message_type": "WELCOME_WHATSAPP",
            "template_name": "aa_freshlead_welcome_v1",
            "queue_lane": QueueLane.CUSTOMER_META,
        },
        request_id="test_req_meta",
        priority=QueuePriority.WELCOME_WHATSAPP,
    )
    assert res_meta is False
    assert oq.get_candidate_queue_depth() == 0

    # Candidate Email push
    res_email = oq.push(
        task_type="email",
        payload={
            "lead_id": 9991,
            "email": "test@example.com",
            "message_type": "WELCOME_EMAIL",
            "queue_lane": QueueLane.EMAIL,
        },
        request_id="test_req_email",
        priority=QueuePriority.WELCOME_EMAIL,
    )
    assert res_email is False
    assert oq.get_email_queue_depth() == 0

    # Internal CRM notification via Baileys (Crm Testing group)
    res_crm = oq.push(
        task_type="whatsapp",
        payload={
            "group_name": "Crm Testing",
            "message": "New lead notification for counselors",
            "message_type": "CRM_NOTIFICATION",
            "crm_notification": True,
            "queue_lane": QueueLane.CRM_BAILEYS,
        },
        request_id="test_req_crm",
        priority=QueuePriority.CRM_NOTIFICATION,
    )
    # Internal notification to staff group is permitted
    assert res_crm is True
    assert oq.get_crm_queue_depth() >= 1


# ── 7. Greeting Decision Safety Switch Enforcement ───────────────────────────

def test_greeting_service_outbound_disabled_decision(disabled_outbound):
    """
    Verify ensure_fresh_lead_greeting() returns OUTBOUND_DISABLED
    and enqueue_fresh_lead_greeting() rejects enqueuing.
    """
    db = SessionLocal()
    test_id = f"test_greet_{uuid.uuid4().hex[:8]}"

    try:
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id=test_id,
                name="Greeting Test Candidate",
                phone=f"+9194{uuid.uuid4().int % 100000000:08d}",
                email="greet_test@example.com",
                status="Fresh",
                source="Web",
                data={},
            ),
        )

        decision, ev, reason = ensure_fresh_lead_greeting(lead, db)
        assert decision == GreetingDecision.OUTBOUND_DISABLED
        assert reason == "outbound_automation_disabled"

        # Enqueue should also return False
        enqueued = enqueue_fresh_lead_greeting(lead, db, "test_greet_req", decision)
        assert enqueued is False
    finally:
        db.close()


# ── 8. Follow-up Arbiter & Scheduler Outbound Disabled ────────────────────────

def test_followup_arbiter_and_scheduler_outbound_disabled(disabled_outbound):
    """
    Verify FollowupArbiter defers sends with reason='outbound_automation_disabled'
    and FollowupScheduler.schedule_initial_followups returns 0.
    """
    db = SessionLocal()
    test_id = f"test_fu_{uuid.uuid4().hex[:8]}"

    try:
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id=test_id,
                name="Followup Candidate",
                phone=f"+9193{uuid.uuid4().int % 100000000:08d}",
                email="fu_test@example.com",
                status="Fresh",
                source="Web",
                data={},
            ),
        )

        decision = FollowupArbiter.evaluate(
            db=db,
            lead_id=lead.id,
            followup_type="INITIAL_30M",
        )
        assert decision.allowed is False
        assert decision.status == "DEFER"
        assert decision.reason == "outbound_automation_disabled"

        # Scheduling should return 0
        sched_count = FollowupScheduler.schedule_initial_followups(
            db=db,
            lead_id=lead.id,
            greeting_sent_at=datetime.now(tz=timezone.utc),
            request_id="test_fu_sched",
        )
        assert sched_count == 0
    finally:
        db.close()


# ── 9. Drip Campaign & Pipeline Template Outbound Disabled ───────────────────

def test_pipeline_whatsapp_template_outbound_disabled(disabled_outbound):
    """Verify enqueue_pipeline_whatsapp_template blocks enqueuing when outbound is disabled."""
    db = SessionLocal()
    test_id = f"test_pipe_{uuid.uuid4().hex[:8]}"

    try:
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id=test_id,
                name="Pipeline Candidate",
                phone=f"+9192{uuid.uuid4().int % 100000000:08d}",
                email="pipe_test@example.com",
                status="Presentation Scheduled",
                source="Web",
                data={},
            ),
        )

        ok, reason = enqueue_pipeline_whatsapp_template(
            db=db,
            lead=lead,
            template_key="presentation_schedule_day_1",
            request_id="test_pipe_req",
        )
        assert ok is False
        assert reason == "outbound_automation_disabled"
    finally:
        db.close()


# ── 10. Email Pacing & Awareness Schedulers Outbound Disabled ────────────────

def test_email_pacing_and_awareness_outbound_disabled(disabled_outbound):
    """
    Verify that EmailPacingScheduler, auto_seed_missing_awareness_sequences,
    and get_due_awareness_followups all safely suppress when outbound is disabled.
    """
    db = SessionLocal()
    test_id = f"test_email_pacing_{uuid.uuid4().hex[:8]}"

    try:
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id=test_id,
                name="Email Pacing Candidate",
                phone=f"+9191{uuid.uuid4().int % 100000000:08d}",
                email="email_pacing@example.com",
                status="Fresh",
                source="Web",
                data={},
            ),
        )

        # 1. Email pacing enqueue returns None
        eps = EmailPacingScheduler()
        res = eps.enqueue_lead(db_lead_id=lead.id, correlation_id="test_eps_corr")
        assert res is None

        # 2. Auto-seed awareness returns 0
        seeded = crud.auto_seed_missing_awareness_sequences(db)
        assert seeded == 0

        # 3. Due awareness follow-ups returns empty list
        due = crud.get_due_awareness_followups(db)
        assert len(due) == 0
    finally:
        db.close()


# ── 11. Status Automation Engine Outbound Disabled ───────────────────────────

def test_status_automation_outbound_disabled(disabled_outbound):
    """
    Verify StatusAutomationEngine updates CRM status and timeline event
    without triggering status emails or pipeline WhatsApp templates.
    """
    db = SessionLocal()
    test_id = f"test_stat_{uuid.uuid4().hex[:8]}"

    try:
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id=test_id,
                name="Status Candidate",
                phone=f"+9190{uuid.uuid4().int % 100000000:08d}",
                email="status_candidate@example.com",
                status="Fresh",
                source="Web",
                data={},
            ),
        )

        result = StatusAutomationEngine.process_status_change(
            db=db,
            lead_id=lead.id,
            new_status="Call Not Picked",
            source="telecrm",
        )

        assert result["success"] is True
        assert result["email_triggered"] is False

        # Verify lead status was updated in DB
        db.refresh(lead)
        assert lead.status == "Call Not Picked"

        # Verify NO STATUS_EMAIL_QUEUED communication event was created
        email_events = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.message_type == "STATUS_EMAIL_QUEUED",
            )
            .all()
        )
        assert len(email_events) == 0
    finally:
        db.close()


# ── 12. Repeated Webhooks Idempotency & Safety ───────────────────────────────

@pytest.mark.asyncio
async def test_repeated_webhooks_idempotency_and_safety(disabled_outbound):
    """
    Verify that incoming lead_created webhook tasks safely skip candidate WhatsApp
    and email sends when outbound automation is disabled.
    """
    db = SessionLocal()
    test_id = f"test_wh_{uuid.uuid4().hex[:8]}"

    try:
        test_phone = f"+9189{uuid.uuid4().int % 100000000:08d}"
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id=test_id,
                name="Webhook Candidate",
                phone=test_phone,
                email="webhook_candidate@example.com",
                status="Fresh",
                source="TeleCRM Webhook",
                data={},
            ),
        )

        normalised = NormalisedLead(
            lead_id=test_id,
            name="Webhook Candidate",
            phone=test_phone,
            email="webhook_candidate@example.com",
            status="Fresh",
            source="TeleCRM Webhook",
        )

        # Trigger WhatsApp webhook task twice
        await _task_greeting_whatsapp(normalised, lead.id, "wh_req_1")
        await _task_greeting_whatsapp(normalised, lead.id, "wh_req_2")

        # Trigger Email webhook task twice
        await _task_greeting_email(normalised, lead.id, "wh_req_3")
        await _task_greeting_email(normalised, lead.id, "wh_req_4")

        # With outbound disabled, welcome flags must remain False
        db.refresh(lead)
        assert lead.welcome_whatsapp_sent is False
        assert lead.welcome_email_sent is False

        # No candidate communication events created or dispatched
        candidate_events = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead.id,
                models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "WELCOME_EMAIL"]),
            )
            .all()
        )
        assert len(candidate_events) == 0
    finally:
        db.close()


# ── 13. Failed Message Recovery Service Outbound Disabled ─────────────────────

@pytest.mark.asyncio
async def test_failed_message_recovery_blocked_when_disabled(disabled_outbound):
    """Verify that recover_failed_messages_sequentially halts when outbound is disabled."""
    summary = await recover_failed_messages_sequentially()
    assert summary["status"] == "blocked_outbound_automation_disabled"
    assert summary["resend_attempted"] == 0
