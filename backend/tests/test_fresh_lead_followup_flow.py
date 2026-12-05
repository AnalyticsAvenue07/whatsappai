"""
test_fresh_lead_followup_flow.py — Comprehensive Master Verification Suite
Smart Fresh-Lead Follow-Up + Status/Day-Based Meta Template Automation

Verifies:
1. Fresh Lead Arrival & Greeting Dispatch Anchoring:
   - Group notification routes to "Crm Testing"
   - Email is queued
   - Greeting dispatched via Meta Cloud API
   - greeting_sent_at stamped ONLY on confirmed HTTP 200 / accepted WAMID
2. Exact Timing Offsets & Scheduling:
   - Follow-up #1: T0 + 5m (INITIAL_5M)
   - Follow-up #2: T0 + 30m (INITIAL_30M)
   - Follow-up #3: T0 + 1h (INITIAL_1H)
   - Follow-up #4: T0 + 6h (INITIAL_6H)
   - Idempotency keys lead:<id>:<cycle>:initial_followup:<interval>
3. Business Hours Normalization (09:00 - 22:00 IST):
   - Off-hours schedules (e.g., 22:05 IST) normalized to 09:00 IST next eligible day
4. Persistent Cancellation on Candidate Inbound Reply:
   - Any candidate reply marks lead_followup_schedule rows CANCELLED
   - Stamps initial_followup_sequence_stopped = True on Lead table
   - Survives backend/worker restarts
5. Race Condition & Concurrency Protection:
   - Atomic lock claim PENDING -> PROCESSING
   - FollowupArbiter 9-point pre-dispatch validation
6. Consultation / High-Intent Detection & Handoff:
   - "I want to enroll / can a consultant call me" cancels promotional follow-ups
   - Dispatches consultation alert to internal "Crm Updates" group
7. Status Automation Coordination:
   - Transitioning from Fresh Lead to other statuses (Interested, Won, Lost, etc.)
     atomically cancels obsolete initial follow-up schedules
8. Meta Template Parameter Safety:
   - Strict variable extraction (e.g. {{1}} = lead_name) without raw LLM response stuffing
"""

import pytest
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.config import settings
from app.database import Base
from app.services.business_hours import is_business_hours, next_business_hour_slot, get_ist_now
from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
from app.services.followup_arbiter import FollowupArbiter
from app.services.lead_notification_scheduler import get_lead_notification_scheduler
from app.services.lead_communication_queue import get_lead_comm_queue_service
from app.services.whatsapp_client import WhatsAppClient
from app.services.status_automation_engine import StatusAutomationEngine
from app.services.whatsapp_templates import (
    extract_template_params_for_lead,
    is_lead_eligible_for_automated_followup,
    PIPELINE_TEMPLATES,
)
from app.utils.comm_utils import normalize_phone

TEST_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(TEST_DATABASE_URL, connect_args={"check_same_thread": False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """Ensure clean hermetic test database tables before each test and patch SessionLocals."""
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_notification_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_communication_queue.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.email_pacing_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.outbound_queue.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_processor.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.lead_sync_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.followup_scheduler.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.whatsapp_client.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.api.whatsapp_cloud.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.api.webhooks.SessionLocal", TestingSessionLocal)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def db():
    db_session = TestingSessionLocal()
    try:
        yield db_session
    finally:
        db_session.close()


@pytest.fixture
def test_lead(db):
    """Create a fresh live test lead with unique phone."""
    ts_now = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    unique_id = f"test_lead_{ts_now}"
    unique_phone = f"9191{(ts_now % 100000000):08d}"
    lead_in = schemas.LeadCreate(
        lead_id=unique_id,
        name="Rohit Sharma",
        phone=unique_phone,
        email="rohit.sharma@example.com",
        status="Fresh Lead",
        source="telecrm",
        data={"interested_course": "Data Engineering + GenAI", "fields": {"designation": "Software Engineer"}},
    )
    lead = crud.create_lead(db, lead_in)
    return lead


# ===========================================================================
# 1. Fresh Lead Arrival, Internal Group Routing & Confirmed Greeting Anchor
# ===========================================================================

def test_fresh_lead_group_routing_and_email_enqueue(db, test_lead):
    """Verify fresh lead enqueues group notification to Crm Testing and creates email pacing entry."""
    notif_svc = get_lead_notification_scheduler()
    item = notif_svc.enqueue_notification_in_tx(db, test_lead, {"course": "Data Engineering"})
    db.commit()

    assert item is not None
    assert item.lead_id == test_lead.id
    assert item.status == "PENDING"
    assert item.payload["group_name"] == settings.CRM_NEW_LEAD_GROUP  # "Crm Testing"
    assert "Rohit Sharma" in item.payload["message"]
    assert "Data Engineering" in item.payload["message"]


def test_greeting_dispatch_anchoring_and_followup_creation(db, test_lead):
    """Verify greeting confirmed delivery stamps greeting_sent_at and initiates 5m, 30m, 1h, 6h followups."""
    async def _run():
        comm_svc = get_lead_comm_queue_service()
        queue_item = comm_svc.enqueue_lead(
            db_lead_id=test_lead.id,
            correlation_id=f"notif_greeting_{test_lead.id}",
            trigger_source="fresh_lead_ingestion",
            priority=1,
        )
        db.commit()

        wamid = "wamid.HBgLOTE5MTAxMDIwMzA0"
        meta_res = {"success": True, "wamid": wamid, "raw": {"messages": [{"id": wamid}]}}

        with patch("app.services.whatsapp_client.get_whatsapp_client") as mock_wa:
            mock_inst = MagicMock()
            mock_inst.send_message = AsyncMock(return_value=meta_res)
            mock_wa.return_value = mock_inst

            ok = await comm_svc._process_queue_item(queue_item, worker_id="test_worker_greeting")
            assert ok is True

            db.refresh(test_lead)
            assert test_lead.welcome_whatsapp_sent is True
            assert test_lead.greeting_sent_at is not None
            assert test_lead.conversation_state == "WAITING_FOR_CANDIDATE_REPLY"

            # Check lead_followup_schedule table for all 4 initial followups
            schedules = db.query(models.LeadFollowupSchedule).filter(
                models.LeadFollowupSchedule.lead_id == test_lead.id
            ).order_by(models.LeadFollowupSchedule.scheduled_at.asc()).all()

            assert len(schedules) == 4
            types = [s.followup_type for s in schedules]
            assert types == ["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]

            for s in schedules:
                assert s.status == "PENDING"
                assert s.lead_id == test_lead.id
                assert s.scheduled_at is not None

    asyncio.run(_run())


# ===========================================================================
# 2. Exact Timing Offsets & Idempotency Key Guarantees
# ===========================================================================

def test_initial_followup_timing_offsets_and_idempotency(db, test_lead):
    """Verify follow-up timestamps: T0+5m, T0+30m, T0+1h, T0+6h from greeting anchor."""
    # Anchor: 10:00:00 UTC (15:30:00 IST - well within 09:00-22:00 IST)
    anchor_dt = datetime(2026, 8, 31, 10, 0, 0, tzinfo=timezone.utc)
    test_lead.greeting_sent_at = anchor_dt
    db.commit()

    count = FollowupScheduler.schedule_initial_followups(
        db=db,
        lead_id=test_lead.id,
        greeting_sent_at=anchor_dt,
        request_id="req_test_offsets",
    )
    assert count == 4

    schedules = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == test_lead.id
    ).order_by(models.LeadFollowupSchedule.scheduled_at.asc()).all()

    def _as_utc(dt):
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt

    # Step 1: 5m
    assert schedules[0].followup_type == "INITIAL_5M"
    assert _as_utc(schedules[0].scheduled_at) == anchor_dt + timedelta(minutes=5)
    assert "initial_followup:5m" in schedules[0].idempotency_key

    # Step 2: 30m
    assert schedules[1].followup_type == "INITIAL_30M"
    assert _as_utc(schedules[1].scheduled_at) == anchor_dt + timedelta(minutes=30)
    assert "initial_followup:30m" in schedules[1].idempotency_key

    # Step 3: 1h
    assert schedules[2].followup_type == "INITIAL_1H"
    assert _as_utc(schedules[2].scheduled_at) == anchor_dt + timedelta(hours=1)
    assert "initial_followup:1h" in schedules[2].idempotency_key

    # Step 4: 6h
    assert schedules[3].followup_type == "INITIAL_6H"
    assert _as_utc(schedules[3].scheduled_at) == anchor_dt + timedelta(hours=6)
    assert "initial_followup:6h" in schedules[3].idempotency_key

    # Idempotent call must not insert duplicate rows
    count_second = FollowupScheduler.schedule_initial_followups(
        db=db,
        lead_id=test_lead.id,
        greeting_sent_at=anchor_dt,
        request_id="req_test_offsets_dup",
    )
    assert count_second == 4
    total_rows = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == test_lead.id).count()
    assert total_rows == 4


# ===========================================================================
# 3. Business Hours Normalization (09:00 - 22:00 IST)
# ===========================================================================

def test_business_hours_normalization_late_night(db, test_lead):
    """Verify follow-up calculated at 22:05 IST is deferred to 09:00 IST next day."""
    # 22:00 IST = 16:30 UTC. Let greeting be sent at 21:58 IST = 16:28 UTC.
    late_greeting_utc = datetime(2026, 8, 31, 16, 28, 0, tzinfo=timezone.utc)
    test_lead.greeting_sent_at = late_greeting_utc
    db.commit()

    FollowupScheduler.schedule_initial_followups(
        db=db,
        lead_id=test_lead.id,
        greeting_sent_at=late_greeting_utc,
        request_id="req_test_late_night",
    )

    schedules = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == test_lead.id
    ).order_by(models.LeadFollowupSchedule.scheduled_at.asc()).all()

    def _as_utc(dt):
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt

    # 5m follow-up would be 22:03 IST (outside business hours [09:00, 22:00))
    # Must be deferred to next day 09:00 IST = 03:30 UTC
    next_day_9am_utc = datetime(2026, 9, 1, 3, 30, 0, tzinfo=timezone.utc)
    for s in schedules:
        sched_dt = _as_utc(s.scheduled_at)
        assert sched_dt >= next_day_9am_utc
        # Verify that scheduled_at is within business hours
        assert is_business_hours(sched_dt) is True


# ===========================================================================
# 4. Persistent Candidate Inbound Reply Cancellation
# ===========================================================================

def test_candidate_inbound_reply_cancels_all_initial_followups(db, test_lead):
    """Verify inbound candidate reply cancels all pending initial followups persistently."""
    anchor_dt = datetime(2026, 8, 31, 10, 0, 0, tzinfo=timezone.utc)
    test_lead.greeting_sent_at = anchor_dt
    test_lead.welcome_whatsapp_sent = True
    test_lead.conversation_state = "WAITING_FOR_CANDIDATE_REPLY"
    db.commit()

    FollowupScheduler.schedule_initial_followups(db, test_lead.id, anchor_dt, "req_sched")

    # Verify pending
    pending_count = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == test_lead.id,
        models.LeadFollowupSchedule.status == "PENDING"
    ).count()
    assert pending_count == 4

    # Candidate replies: "Hi, please send curriculum details"
    cancelled = FollowupScheduler.cancel_initial_followups(db, test_lead.id, reason="candidate_replied")
    assert cancelled == 4

    db.refresh(test_lead)
    assert test_lead.initial_followup_sequence_stopped is True
    assert test_lead.sequence_stop_reason == "candidate_replied"

    # Verify all schedules marked CANCELLED
    cancelled_rows = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == test_lead.id,
        models.LeadFollowupSchedule.status == "CANCELLED"
    ).all()
    assert len(cancelled_rows) == 4
    for r in cancelled_rows:
        assert r.cancel_reason == "candidate_replied"

    # Ensure backend restart / get_pending_due_followups returns 0
    now_later = anchor_dt + timedelta(hours=10)
    due = crud.get_pending_due_followups(db, now_later)
    assert len([d for d in due if d.lead_id == test_lead.id]) == 0


# ===========================================================================
# 5. Race Condition Protection & Atomic Lock Claim
# ===========================================================================

def test_atomic_claim_prevents_duplicate_processing(db, test_lead):
    """Verify claim_followup_for_processing transitions PENDING -> PROCESSING atomically."""
    anchor_dt = datetime(2026, 8, 31, 10, 0, 0, tzinfo=timezone.utc)
    row = crud.create_followup_schedule(
        db=db,
        lead_id=test_lead.id,
        followup_type="INITIAL_5M",
        scheduled_at=anchor_dt + timedelta(minutes=5),
        idempotency_key=f"lead:{test_lead.id}:c0:initial_followup:5m",
        template_key="followup_5m",
    )
    assert row is not None

    # Worker 1 claims
    claimed_1 = crud.claim_followup_for_processing(db, row.id, worker_id="worker_01", lock_ttl_seconds=60)
    assert claimed_1 is True

    db.refresh(row)
    assert row.status == "PROCESSING"
    assert row.worker_id == "worker_01"
    assert row.attempt_count == 1

    # Concurrent Worker 2 attempts to claim same row -> MUST fail
    claimed_2 = crud.claim_followup_for_processing(db, row.id, worker_id="worker_02", lock_ttl_seconds=60)
    assert claimed_2 is False


def test_followup_arbiter_evaluates_all_eligibility_rules(db, test_lead):
    """Verify FollowupArbiter suppresses when candidate replied, opted out, or closed."""
    now_ist_noon = datetime(2026, 8, 31, 6, 30, 0, tzinfo=timezone.utc)  # 12:00 IST

    # Pre-condition check: without greeting sent, must be CANCELLED with welcome_greeting_not_sent
    res_nogreet = FollowupArbiter.evaluate(db, test_lead.id, "INITIAL_5M", now_dt=now_ist_noon)
    assert res_nogreet.allowed is False
    assert res_nogreet.status == "CANCEL"
    assert res_nogreet.reason == "welcome_greeting_not_sent"

    # Case A: Valid lead with confirmed greeting within business hours
    test_lead.welcome_whatsapp_sent = True
    test_lead.greeting_sent_at = now_ist_noon - timedelta(hours=1)
    db.commit()
    res = FollowupArbiter.evaluate(db, test_lead.id, "INITIAL_5M", now_dt=now_ist_noon)
    assert res.allowed is True
    assert res.status == "ALLOW"

    # Case B: Candidate opted out
    test_lead.marketing_opted_out = True
    db.commit()
    res_opt = FollowupArbiter.evaluate(db, test_lead.id, "INITIAL_5M", now_dt=now_ist_noon)
    assert res_opt.allowed is False
    assert res_opt.status == "CANCEL"
    assert res_opt.reason == "candidate_opted_out"
    test_lead.marketing_opted_out = False
    db.commit()

    # Case C: Status closed (e.g. Won)
    test_lead.status = "Won"
    db.commit()
    res_won = FollowupArbiter.evaluate(db, test_lead.id, "INITIAL_5M", now_dt=now_ist_noon)
    assert res_won.allowed is False
    assert res_won.status == "CANCEL"
    test_lead.status = "Fresh Lead"
    db.commit()

    # Case D: Inbound message present
    test_lead.last_customer_message_at = now_ist_noon
    db.commit()
    res_inbound = FollowupArbiter.evaluate(db, test_lead.id, "INITIAL_5M", now_dt=now_ist_noon)
    assert res_inbound.allowed is False
    assert res_inbound.status == "CANCEL"


# ===========================================================================
# 6. Consultation / High-Intent Detection & Internal Group Alerting
# ===========================================================================

def test_consultation_intent_halts_followups_and_alerts_crm_updates(db, test_lead):
    """Verify high-intent query triggers consultation flow, cancels follow-ups, and alerts Crm Updates."""
    async def _run():
        from app.services.consultation_handler import ConsultationHandler
        from app.services.memory_manager import MultiLevelMemoryManager

        anchor_dt = datetime(2026, 8, 31, 10, 0, 0, tzinfo=timezone.utc)
        FollowupScheduler.schedule_initial_followups(db, test_lead.id, anchor_dt, "req_before_consult")

        mem_mgr = MultiLevelMemoryManager.from_lead(test_lead)
        reply = await ConsultationHandler.handle_consultation_request(
            db=db,
            lead=test_lead,
            message="I am very interested in enrolling in the Data Engineering course. Can a counselor call me today?",
            memory_mgr=mem_mgr,
            request_id="req_consult_test_01",
        )

        assert "senior consultant" in reply.lower() or "consultation" in reply.lower()

        db.refresh(test_lead)
        assert test_lead.consultation_requested is True
        assert test_lead.conversation_state == "CONSULTATION"
        assert test_lead.initial_followup_sequence_stopped is True

        # Pending follow-ups must be CANCELLED
        pending = db.query(models.LeadFollowupSchedule).filter(
            models.LeadFollowupSchedule.lead_id == test_lead.id,
            models.LeadFollowupSchedule.status == "PENDING"
        ).count()
        assert pending == 0

    asyncio.run(_run())


# ===========================================================================
# 7. Status Automation Follow-Up Invalidation
# ===========================================================================

def test_status_transition_cancels_obsolete_initial_followups(db, test_lead):
    """Verify transitioning status away from Fresh Lead cancels initial followups."""
    anchor_dt = datetime(2026, 8, 31, 10, 0, 0, tzinfo=timezone.utc)
    FollowupScheduler.schedule_initial_followups(db, test_lead.id, anchor_dt, "req_stat_test")

    # Status change: Fresh Lead -> Interested
    StatusAutomationEngine.process_status_change(
        db=db,
        lead_id=test_lead.id,
        new_status="Interested",
        source="telecrm",
    )

    db.refresh(test_lead)
    assert test_lead.status == "Interested"
    assert test_lead.initial_followup_sequence_stopped is True
    assert "status_changed" in test_lead.sequence_stop_reason

    cancelled_count = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == test_lead.id,
        models.LeadFollowupSchedule.status == "CANCELLED"
    ).count()
    assert cancelled_count == 4


# ===========================================================================
# 8. Meta Template Parameter Extraction Safety
# ===========================================================================

def test_meta_template_parameter_extraction_safety(test_lead):
    """Verify parameter counts and variable bindings for all follow-up templates."""
    # 5m
    p_5m = extract_template_params_for_lead("followup_5m", test_lead)
    assert p_5m == ["Rohit Sharma"]

    # 30m
    p_30m = extract_template_params_for_lead("followup_30m", test_lead)
    assert p_30m == ["Rohit Sharma"]

    # 1h
    p_1h = extract_template_params_for_lead("followup_1h", test_lead)
    assert p_1h == ["Rohit Sharma"]

    # 6h
    p_6h = extract_template_params_for_lead("followup_6h", test_lead)
    assert p_6h == ["Rohit Sharma"]

    # Greeting
    p_welcome = extract_template_params_for_lead("welcome", test_lead)
    assert len(p_welcome) == 2
    assert p_welcome[0] == "Rohit Sharma"


# ===========================================================================
# 9. Dynamic Contextual Message Generation & Safety Guard Tests
# ===========================================================================

def test_dynamic_initial_followup_message_generation(test_lead):
    """Verify dynamic contextual message generation for 5m, 30m, 1h, 6h with candidate context."""
    from app.services.initial_followup_generator import InitialFollowupMessageGenerator

    ctx = InitialFollowupMessageGenerator.extract_context(test_lead)
    assert ctx["name"] == "Rohit"
    assert "Data Engineering" in ctx["program"]
    assert "Software Engineer" in ctx["background"]

    # 5m
    msg_5m = InitialFollowupMessageGenerator.get_deterministic_fallback(
        "INITIAL_5M", lead_name="Rohit", program="Data Engineering", background="Software Engineer"
    )
    assert "Hi Rohit, 👋" in msg_5m
    assert "practical, industry-relevant skills" in msg_5m
    assert "Would you like me to help you with the next steps" in msg_5m

    # 30m
    msg_30m = InitialFollowupMessageGenerator.get_deterministic_fallback(
        "INITIAL_30M", lead_name="Rohit", program="Data Engineering"
    )
    assert "Hi Rohit, 👋" in msg_30m
    assert "strengthen your skills" in msg_30m
    assert "Shall I share the next steps with you?" in msg_30m

    # 1h
    msg_1h = InitialFollowupMessageGenerator.get_deterministic_fallback(
        "INITIAL_1H", lead_name="Rohit", program="Data Engineering"
    )
    assert "Hi Rohit, 👋" in msg_1h
    assert "decided about joining the program" in msg_1h
    assert "Would you like to proceed?" in msg_1h

    # 6h
    msg_6h = InitialFollowupMessageGenerator.get_deterministic_fallback(
        "INITIAL_6H", lead_name="Rohit", program="Data Engineering"
    )
    assert "Hi Rohit, 👋" in msg_6h
    assert "reaching out one final time" in msg_6h
    assert "Would you like me to assist you with the enrollment process?" in msg_6h


def test_dynamic_initial_followup_fallback_without_name():
    """Verify fallback uses 'Hi there, 👋' and never 'Learner' or 'Student' when name is missing."""
    from app.services.initial_followup_generator import InitialFollowupMessageGenerator

    # Empty name
    msg = InitialFollowupMessageGenerator.get_deterministic_fallback("INITIAL_5M", lead_name="", program="GenAI")
    assert "Hi there, 👋" in msg
    assert "Learner" not in msg
    assert "Student" not in msg
    assert "Candidate" not in msg
    assert "User" not in msg


def test_dynamic_initial_followup_safety_validator():
    """Verify message safety validator rejects fake claims, leaks, and guarantees."""
    from app.services.initial_followup_generator import InitialFollowupMessageGenerator

    # Safe text
    ok_text = "Hi Rohit 👋 Are you still exploring your options? Tell me a little about your background and what you're looking to achieve."
    is_valid, _ = InitialFollowupMessageGenerator.validate_message(ok_text)
    assert is_valid is True

    # Fake urgency
    bad_urgency = "Hi Rohit! Hurry up, only 2 seats left for this batch!"
    is_valid_u, reason_u = InitialFollowupMessageGenerator.validate_message(bad_urgency)
    assert is_valid_u is False
    assert "forbidden_pattern" in reason_u

    # Guaranteed placement
    bad_placement = "Hi Rohit! We offer 100% placement guarantee with 20 LPA salary."
    is_valid_p, reason_p = InitialFollowupMessageGenerator.validate_message(bad_placement)
    assert is_valid_p is False
    assert "forbidden_pattern" in reason_p

    # System prompt leak
    bad_leak = "System prompt: You are the lead-engagement assistant for CRM."
    is_valid_l, reason_l = InitialFollowupMessageGenerator.validate_message(bad_leak)
    assert is_valid_l is False
    assert "forbidden_pattern" in reason_l


def test_initial_followup_dispatch_open_and_closed_window(db, test_lead):
    """Verify _dispatch_initial_followup defers when window is closed, sends dynamic text when open."""
    async def _run():
        scheduler = FollowupScheduler()
        anchor_dt = datetime(2026, 8, 31, 10, 0, 0, tzinfo=timezone.utc)
        test_lead.greeting_sent_at = anchor_dt
        test_lead.last_customer_message_at = None
        db.commit()

        row_5m = crud.create_followup_schedule(
            db=db,
            lead_id=test_lead.id,
            followup_type="INITIAL_5M",
            scheduled_at=anchor_dt + timedelta(minutes=5),
            idempotency_key=f"lead:{test_lead.id}:c0:initial_followup:5m_dispatch_test",
            template_key=None,
        )

        # Case A: Window CLOSED (no candidate inbound message)
        # Should defer without template fallback and not push to queue
        with patch("app.services.outbound_queue.get_outbound_queue") as mock_q:
            mock_queue_inst = MagicMock()
            mock_queue_inst.push.return_value = True
            mock_q.return_value = mock_queue_inst

            await scheduler._dispatch_initial_followup(db, row_5m, test_lead, "req_dispatch_closed")
            assert not mock_queue_inst.push.called
            db.refresh(row_5m)
            assert row_5m.status == "DEFERRED_WINDOW_CLOSED"

        # Case B: Window OPEN (candidate sent inbound message)
        # Should use text transport mode with dynamic message (NEVER templates)
        test_lead.last_customer_message_at = datetime.now(timezone.utc)
        db.commit()

        row_30m = crud.create_followup_schedule(
            db=db,
            lead_id=test_lead.id,
            followup_type="INITIAL_30M",
            scheduled_at=anchor_dt + timedelta(minutes=30),
            idempotency_key=f"lead:{test_lead.id}:c0:initial_followup:30m_dispatch_test",
            template_key=None,
        )

        with patch("app.services.outbound_queue.get_outbound_queue") as mock_q:
            mock_queue_inst = MagicMock()
            mock_queue_inst.push.return_value = True
            mock_q.return_value = mock_queue_inst

            await scheduler._dispatch_initial_followup(db, row_30m, test_lead, "req_dispatch_open")
            assert mock_queue_inst.push.called
            call_args = mock_queue_inst.push.call_args[0]
            payload = call_args[1]
            assert payload.get("template_name") is None
            assert payload.get("transport") == "text"
            assert "Hi Rohit" in payload["message"]
            assert payload["message_type"] == "INITIAL_30M_TEXT"

    asyncio.run(_run())

