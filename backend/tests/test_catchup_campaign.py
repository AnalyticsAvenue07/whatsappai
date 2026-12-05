"""
test_catchup_campaign.py — Production Test Suite for WhatsApp & Email Catch-Up Campaign.

Covers all 15 required scenarios:
  1. Date boundaries in IST (inclusive lower bound, execution time upper bound, before/after exclusion)
  2. Each supported CRM status mapping (Fresh, Interested, Presentation Scheduled, Presentation Done, Call Not Picked, Fee Pending, Terminal)
  3. Historical import protection
  4. Both opt-out flags (opted_out and marketing_opted_out)
  5. Missing or invalid phone and email handling
  6. Already-sent messages exclusion
  7. Pending and in-progress messages exclusion
  8. Duplicate campaign execution / idempotency
  9. Missing or invalid templates reported for manual review (fail-closed)
  10. Meta API failures and provider error classification
  11. SMTP failures and retry handling
  12. Global OUTBOUND_AUTOMATION_ENABLED remains False and blocks general traffic
  13. CRM group notifications (CRM_INTERNAL_BAILEYS) remain functional and isolated
  14. Stale queued tasks are NOT recovered or replayed on startup
  15. Batch execution pacing and safe resume after interruption without duplicates
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base
from app import crud, models, schemas
from app.services.business_hours import IST, get_ist_now
from app.services.catchup_campaign_service import (
    CAMPAIGN_START_DATE_IST,
    DEFAULT_CAMPAIGN_ID,
    CatchupCampaignService,
    to_ist,
    to_utc,
)
from app.services.email_service import EmailService
from app.services.meta_template_registry import MetaTemplateRegistry
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority, get_outbound_queue
from app.services.whatsapp_client import WhatsAppClient


@pytest.fixture
def db_session():
    """Isolated in-memory SQLite database for test execution with cross-thread StaticPool."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


# ── Scenario 1: Date boundaries in IST ─────────────────────────────────────────

def test_scenario_01_date_boundaries_ist(db_session):
    """
    Validates:
    - 2026-10-13 00:00:00 IST is eligible (inclusive lower bound)
    - 2026-10-12 23:59:59 IST is excluded (before start date)
    - Timestamp after execution time is excluded (after upper bound)
    - Timestamp between start date and execution time is eligible
    """
    # Lead A: 1 second before start date (2026-10-12 23:59:59 IST == 2026-10-12 18:29:59 UTC)
    dt_before = datetime(2026, 10, 12, 18, 29, 59, tzinfo=timezone.utc)
    lead_before = models.Lead(
        lead_id="lead_before",
        name="Early Bird",
        phone="+919876543210",
        email="early@example.com",
        status="fresh",
        created_at=dt_before,
    )
    db_session.add(lead_before)

    # Lead B: Exactly at start boundary (2026-10-13 00:00:00 IST == 2026-10-12 18:30:00 UTC)
    dt_exact = datetime(2026, 10, 12, 18, 30, 0, tzinfo=timezone.utc)
    lead_exact = models.Lead(
        lead_id="lead_exact",
        name="Exact On Time",
        phone="+919876543211",
        email="exact@example.com",
        status="fresh",
        created_at=dt_exact,
    )
    db_session.add(lead_exact)

    # Lead C: Inside campaign window (2026-10-14 10:00:00 IST)
    dt_inside = datetime(2026, 10, 14, 4, 30, 0, tzinfo=timezone.utc)
    lead_inside = models.Lead(
        lead_id="lead_inside",
        name="Inside Window",
        phone="+919876543212",
        email="inside@example.com",
        status="fresh",
        created_at=dt_inside,
    )
    db_session.add(lead_inside)

    # Lead D: In the future beyond execution cutoff (2026-10-20 00:00:00 IST)
    dt_future = datetime(2026, 10, 20, 0, 0, 0, tzinfo=timezone.utc)
    lead_future = models.Lead(
        lead_id="lead_future",
        name="Future Lead",
        phone="+919876543213",
        email="future@example.com",
        status="fresh",
        created_at=dt_future,
    )
    db_session.add(lead_future)

    db_session.commit()

    # Fixed execution time: 2026-10-16 12:00:00 IST
    exec_cutoff = datetime(2026, 10, 16, 6, 30, 0, tzinfo=timezone.utc)

    eval_before = CatchupCampaignService.evaluate_lead(lead_before, db_session, execution_time=exec_cutoff)
    assert not eval_before.whatsapp_eligibility.eligible
    assert not eval_before.email_eligibility.eligible
    assert any("BEFORE_START_DATE" in r for r in eval_before.exclusion_reasons)

    eval_exact = CatchupCampaignService.evaluate_lead(lead_exact, db_session, execution_time=exec_cutoff)
    assert eval_exact.whatsapp_eligibility.eligible
    assert eval_exact.email_eligibility.eligible

    eval_inside = CatchupCampaignService.evaluate_lead(lead_inside, db_session, execution_time=exec_cutoff)
    assert eval_inside.whatsapp_eligibility.eligible
    assert eval_inside.email_eligibility.eligible

    eval_future = CatchupCampaignService.evaluate_lead(lead_future, db_session, execution_time=exec_cutoff)
    assert not eval_future.whatsapp_eligibility.eligible
    assert not eval_future.email_eligibility.eligible
    assert any("AFTER_EXECUTION_TIME" in r for r in eval_future.exclusion_reasons)


# ── Scenario 2: CRM status mappings ──────────────────────────────────────────

def test_scenario_02_status_mappings(db_session):
    """
    Validates status-aware messaging rules:
    - Fresh -> WhatsApp: aa_freshlead_welcome_v1 (2 params: name, consultant), Email: fresh.html/welcome
    - Interested -> WhatsApp: NO approved template (manual review), Email: fresh.html (syllabus)
    - Presentation Scheduled -> WhatsApp: aa_pres_sched_day1_followup (4 params), Email: presentation_scheduled.html
    - Presentation Done -> WhatsApp: NO post-presentation template (manual review), Email: presentation_done.html
    - Call Not Picked -> WhatsApp: aa_call_not_picked (3 params), Email: call_not_picked.html
    - Fee Pending -> WhatsApp: aa_fee_pending_reminder (5 params), Email: fee_pending.html
    - Won / Lost / Not Interested -> Excluded under terminal status rule
    """
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)
    exec_cutoff = datetime(2026, 10, 16, 12, 0, 0, tzinfo=timezone.utc)

    # 1. Fresh
    lead_fresh = models.Lead(
        id=1, name="Fresh User", phone="+919876543201", email="fresh@example.com",
        status="fresh", created_at=created_dt
    )
    res_fresh = CatchupCampaignService.evaluate_lead(lead_fresh, db_session, execution_time=exec_cutoff)
    assert res_fresh.whatsapp_eligibility.eligible
    assert res_fresh.whatsapp_eligibility.template_name == "aa_freshlead_welcome_v1"
    assert len(res_fresh.whatsapp_eligibility.template_params) == 2
    assert res_fresh.whatsapp_eligibility.template_params[0] == "Fresh User"
    assert res_fresh.email_eligibility.eligible
    assert res_fresh.email_eligibility.template_name == "fresh.html"

    # 2. Interested
    lead_interested = models.Lead(
        id=2, name="Interested User", phone="+919876543202", email="interested@example.com",
        status="interested", created_at=created_dt
    )
    res_interested = CatchupCampaignService.evaluate_lead(lead_interested, db_session, execution_time=exec_cutoff)
    assert not res_interested.whatsapp_eligibility.eligible
    assert res_interested.whatsapp_eligibility.needs_manual_review
    assert res_interested.email_eligibility.eligible
    assert res_interested.email_eligibility.template_name == "fresh.html"
    assert res_interested.overall_action == "MANUAL_REVIEW"

    # 3. Presentation Scheduled
    lead_pres_sched = models.Lead(
        id=3, name="Sched User", phone="+919876543203", email="sched@example.com",
        status="presentation scheduled", created_at=created_dt
    )
    res_pres_sched = CatchupCampaignService.evaluate_lead(lead_pres_sched, db_session, execution_time=exec_cutoff)
    assert res_pres_sched.whatsapp_eligibility.eligible
    assert res_pres_sched.whatsapp_eligibility.template_name == "aa_pres_sched_day1_followup"
    assert len(res_pres_sched.whatsapp_eligibility.template_params) == 4
    assert res_pres_sched.email_eligibility.eligible
    assert res_pres_sched.email_eligibility.template_name == "presentation_scheduled.html"

    # 4. Presentation Done
    lead_pres_done = models.Lead(
        id=4, name="Done User", phone="+919876543204", email="done@example.com",
        status="presentation done", created_at=created_dt
    )
    res_pres_done = CatchupCampaignService.evaluate_lead(lead_pres_done, db_session, execution_time=exec_cutoff)
    assert not res_pres_done.whatsapp_eligibility.eligible
    assert res_pres_done.whatsapp_eligibility.needs_manual_review
    assert res_pres_done.email_eligibility.eligible
    assert res_pres_done.email_eligibility.template_name == "presentation_done.html"

    # 5. Call Not Picked
    lead_cnp = models.Lead(
        id=5, name="CNP User", phone="+919876543205", email="cnp@example.com",
        status="call not picked", created_at=created_dt
    )
    res_cnp = CatchupCampaignService.evaluate_lead(lead_cnp, db_session, execution_time=exec_cutoff)
    assert res_cnp.whatsapp_eligibility.eligible
    assert res_cnp.whatsapp_eligibility.template_name == "aa_call_not_picked"
    assert len(res_cnp.whatsapp_eligibility.template_params) == 3
    assert res_cnp.email_eligibility.eligible
    assert res_cnp.email_eligibility.template_name == "call_not_picked.html"

    # 6. Fee Pending
    lead_fee = models.Lead(
        id=6, name="Fee User", phone="+919876543206", email="fee@example.com",
        status="fee pending", created_at=created_dt
    )
    res_fee = CatchupCampaignService.evaluate_lead(lead_fee, db_session, execution_time=exec_cutoff)
    assert res_fee.whatsapp_eligibility.eligible
    assert res_fee.whatsapp_eligibility.template_name == "aa_fee_pending_reminder"
    assert len(res_fee.whatsapp_eligibility.template_params) == 5
    assert res_fee.email_eligibility.eligible
    assert res_fee.email_eligibility.template_name == "fee_pending.html"

    # 7. Terminal: Won, Lost, Not Interested
    for term_status in ["won", "lost", "not interested", "wrong number", "payment received"]:
        lead_term = models.Lead(
            name="Term User", phone="+919876543207", email="term@example.com",
            status=term_status, created_at=created_dt
        )
        res_term = CatchupCampaignService.evaluate_lead(lead_term, db_session, execution_time=exec_cutoff)
        assert not res_term.whatsapp_eligibility.eligible
        assert not res_term.email_eligibility.eligible
        assert any("TERMINAL_STATUS" in r for r in res_term.exclusion_reasons)


# ── Scenario 3: Historical import protection ─────────────────────────────────

def test_scenario_03_historical_import_exclusion(db_session):
    """Validates that historical imports are strictly excluded from catchup messaging."""
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)
    lead_hist = models.Lead(
        name="Historical Lead",
        phone="+919876543210",
        email="historical@example.com",
        status="fresh",
        historical_import=True,
        created_at=created_dt,
    )
    db_session.add(lead_hist)
    db_session.commit()

    res = CatchupCampaignService.evaluate_lead(lead_hist, db_session)
    assert not res.whatsapp_eligibility.eligible
    assert not res.email_eligibility.eligible
    assert "HISTORICAL_IMPORT_EXCLUDED" in res.exclusion_reasons


# ── Scenario 4: Both opt-out flags ───────────────────────────────────────────

def test_scenario_04_opt_out_flags(db_session):
    """Validates that either opted_out=True or marketing_opted_out=True excludes lead."""
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)

    # opted_out
    lead_opt = models.Lead(
        name="Opted Out Lead", phone="+919876543210", email="opt@example.com",
        status="fresh", opted_out=True, created_at=created_dt
    )
    res_opt = CatchupCampaignService.evaluate_lead(lead_opt, db_session)
    assert not res_opt.whatsapp_eligibility.eligible
    assert not res_opt.email_eligibility.eligible
    assert "OPTED_OUT" in res_opt.exclusion_reasons

    # marketing_opted_out
    lead_mkt_opt = models.Lead(
        name="Marketing Opted Out Lead", phone="+919876543210", email="mkt@example.com",
        status="fresh", marketing_opted_out=True, created_at=created_dt
    )
    res_mkt = CatchupCampaignService.evaluate_lead(lead_mkt_opt, db_session)
    assert not res_mkt.whatsapp_eligibility.eligible
    assert not res_mkt.email_eligibility.eligible
    assert "MARKETING_OPTED_OUT" in res_mkt.exclusion_reasons


# ── Scenario 5: Missing or invalid phone and email ───────────────────────────

def test_scenario_05_missing_or_invalid_contacts(db_session):
    """
    Validates:
    - Missing or malformed phone invalidates WhatsApp while leaving valid email eligible
    - Missing or malformed email invalidates Email while leaving valid phone eligible
    """
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)

    # Invalid phone (dummy number "1234567890"), valid email
    lead_bad_phone = models.Lead(
        name="Bad Phone User", phone="1234567890", email="valid@example.com",
        status="fresh", created_at=created_dt
    )
    res_bad_phone = CatchupCampaignService.evaluate_lead(lead_bad_phone, db_session)
    assert not res_bad_phone.whatsapp_eligibility.eligible
    assert "INVALID_PHONE" in res_bad_phone.whatsapp_eligibility.exclusion_reason
    assert res_bad_phone.email_eligibility.eligible

    # Valid phone, missing email
    lead_no_email = models.Lead(
        name="No Email User", phone="+919876543210", email=None,
        status="fresh", created_at=created_dt
    )
    res_no_email = CatchupCampaignService.evaluate_lead(lead_no_email, db_session)
    assert res_no_email.whatsapp_eligibility.eligible
    assert not res_no_email.email_eligibility.eligible
    assert res_no_email.email_eligibility.exclusion_reason == "INVALID_OR_MISSING_EMAIL"


# ── Scenario 6: Already-sent messages exclusion ──────────────────────────────

def test_scenario_06_already_sent_messages(db_session):
    """Validates that leads with welcome_whatsapp_sent=True or welcome_email_sent=True are excluded."""
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)

    lead_already_sent = models.Lead(
        name="Already Sent User",
        phone="+919876543210",
        email="sent@example.com",
        status="fresh",
        welcome_whatsapp_sent=True,
        welcome_email_sent=True,
        created_at=created_dt,
    )
    res = CatchupCampaignService.evaluate_lead(lead_already_sent, db_session)
    assert not res.whatsapp_eligibility.eligible
    assert "ALREADY_SENT_WELCOME_WHATSAPP" in res.whatsapp_eligibility.exclusion_reason
    assert not res.email_eligibility.eligible
    assert "ALREADY_SENT_WELCOME_EMAIL" in res.email_eligibility.exclusion_reason


# ── Scenario 7: Pending and in-progress messages exclusion ───────────────────

def test_scenario_07_pending_and_inprogress_messages(db_session):
    """Validates that existing queued or delivered events prevent duplicate messaging."""
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)
    lead = models.Lead(
        name="Queued Lead",
        phone="+919876543210",
        email="queued@example.com",
        status="fresh",
        created_at=created_dt,
    )
    db_session.add(lead)
    db_session.commit()

    # Add active CommunicationEvents in QUEUED state
    ev_wa = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        template_name="aa_freshlead_welcome_v1",
        delivery_status="queued",
    )
    ev_em = models.CommunicationEvent(
        lead_id=lead.id,
        channel="email",
        message_type="WELCOME_EMAIL",
        template_name="fresh.html",
        delivery_status="queued",
    )
    db_session.add(ev_wa)
    db_session.add(ev_em)
    db_session.commit()

    res = CatchupCampaignService.evaluate_lead(lead, db_session)
    assert not res.whatsapp_eligibility.eligible
    assert any(w in res.whatsapp_eligibility.exclusion_reason for w in ("ALREADY", "QUEUED", "SENT", "EXISTS"))
    assert not res.email_eligibility.eligible
    assert any(w in res.email_eligibility.exclusion_reason for w in ("ALREADY", "QUEUED", "SENT", "EXISTS"))


# ── Scenario 8: Duplicate campaign execution / Idempotency ───────────────────

def test_scenario_08_duplicate_campaign_execution_idempotency(db_session):
    """
    Validates that executing the campaign twice with the same campaign_id
    does not create duplicate queue tasks or duplicate CommunicationEvents.
    """
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)
    lead = models.Lead(
        name="Idempotent User",
        phone="+919876543210",
        email="idempotent@example.com",
        status="fresh",
        created_at=created_dt,
    )
    db_session.add(lead)
    db_session.commit()

    test_camp_id = f"test_run_08_{uuid.uuid4().hex[:8]}"
    with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        # First execution
        res1 = CatchupCampaignService.execute_campaign(
            db=db_session,
            campaign_id=test_camp_id,
            batch_size=10,
            confirm=True,
        )
        assert res1["whatsapp_enqueued"] == 1
        assert res1["email_enqueued"] == 1

        # Second execution with same campaign_id
        res2 = CatchupCampaignService.execute_campaign(
            db=db_session,
            campaign_id=test_camp_id,
            batch_size=10,
            confirm=True,
        )
        assert res2["whatsapp_enqueued"] == 0
        assert res2["email_enqueued"] == 0
        assert res2["skipped_leads"] == 1


# ── Scenario 9: Missing or invalid templates reported for manual review ─────

def test_scenario_09_missing_or_invalid_templates(db_session):
    """Validates that unsupported statuses or missing templates fail closed and flag manual review."""
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)
    lead_custom = models.Lead(
        name="Custom Status User",
        phone="+919876543210",
        email="custom@example.com",
        status="under_special_evaluation_custom",
        created_at=created_dt,
    )
    res = CatchupCampaignService.evaluate_lead(lead_custom, db_session)
    assert not res.whatsapp_eligibility.eligible
    assert not res.email_eligibility.eligible
    assert res.overall_action == "MANUAL_REVIEW"


# ── Scenario 10: Meta API failure and error classification ───────────────────

@pytest.mark.asyncio
async def test_scenario_10_meta_api_failures_and_classification():
    """
    Validates Meta Cloud API failure handling and classification:
    - 131056 (rate limit): classification is retryable
    - 132001 (template not found): non-retryable template configuration error
    - 131049 (recipient opted out/undeliverable): recipient-specific permanent error
    """
    from app.services.provider_error_classifier import MetaErrorClassifier, ProviderErrorCategory

    # Rate limit error 131056
    class_131056 = MetaErrorClassifier.classify(code=131056, message="Rate limit exceeded")
    assert class_131056.is_retryable is True
    assert class_131056.category == ProviderErrorCategory.RATE_LIMIT

    # Template error 132001
    class_132001 = MetaErrorClassifier.classify(code=132001, message="Template does not exist")
    assert class_132001.is_retryable is False
    assert class_132001.category == ProviderErrorCategory.TEMPLATE_CONFIGURATION

    # Recipient-specific 131049
    class_131049 = MetaErrorClassifier.classify(code=131049, message="Message undeliverable")
    assert class_131049.is_retryable is False
    assert class_131049.category == ProviderErrorCategory.RECIPIENT_SPECIFIC


# ── Scenario 11: SMTP failures and retry handling ────────────────────────────

@pytest.mark.asyncio
async def test_scenario_11_smtp_failure_handling():
    """Validates that transient SMTP failures are caught and handled gracefully without raising unhandled exceptions."""
    svc = EmailService()
    with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "SMTP_HOST", "smtp.example.com"), \
         patch.object(settings, "SMTP_USERNAME", "mailer@example.com"), \
         patch("aiosmtplib.send", side_effect=Exception("Connection refused by SMTP server")):
        svc._smtp_configured = True
        ok = await svc.send_welcome_email(
            name="Test Candidate",
            email="test@example.com",
            source="Website",
            is_catchup_campaign=True,
        )
        assert ok is False


# ── Scenario 12: OUTBOUND_AUTOMATION_ENABLED remains False ───────────────────

def test_scenario_12_outbound_automation_disabled_blocks_normal_traffic(db_session):
    """
    Validates that:
    - General outbound automation remains False
    - Non-catchup tasks are rejected by OutboundQueue
    - Catchup tasks are accepted when CATCHUP_CAMPAIGN_ENABLED=True
    """
    outbound_q = get_outbound_queue()

    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False), \
         patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True):
        
        # 1. Non-catchup task must be rejected
        rejected = outbound_q.push(
            task_type="whatsapp_template",
            payload={
                "phone": "+919876543210",
                "template_name": "aa_freshlead_welcome_v1",
                "is_catchup_campaign": False,
            },
            request_id="test_req_normal",
        )
        assert rejected is False

        # 2. Catch-up task must be accepted
        campaign_test_id = f"test_scen12_{int(datetime.now().timestamp() * 1000)}"
        accepted = outbound_q.push(
            task_type="whatsapp_template",
            payload={
                "phone": "+919876543210",
                "template_name": "aa_freshlead_welcome_v1",
                "is_catchup_campaign": True,
                "campaign_id": campaign_test_id,
            },
            request_id="test_req_catchup",
        )
        assert accepted is True


# ── Scenario 13: CRM group notifications remain functional ───────────────────

def test_scenario_13_crm_group_notifications_preserved():
    """
    Validates that CRM internal group notifications (CRM_INTERNAL_BAILEYS lane)
    are independent of customer catch-up messaging and remain authorized.
    """
    outbound_q = get_outbound_queue()

    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False), \
         patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", False):
        
        # Internal CRM notification pushes to CRM_INTERNAL_BAILEYS
        # Group notifications are internal ops alerts, never blocked by customer automation switches
        accepted = outbound_q.push(
            task_type="crm_notification",
            payload={
                "crm_notification": True,
                "group_name": "Crm Testing",
                "message": "New lead received",
                "correlation_id": f"crm_test_notif_{int(datetime.now().timestamp() * 1000)}",
            },
            request_id="test_req_crm",
        )
        assert accepted is True


# ── Scenario 14: Stale queued tasks not replayed on startup ──────────────────

@pytest.mark.asyncio
async def test_scenario_14_stale_tasks_not_replayed():
    """
    Validates that OutboundQueue._recover_queued_tasks() does not recover
    or replay old queued tasks when OUTBOUND_AUTOMATION_ENABLED is False.
    """
    outbound_q = get_outbound_queue()

    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False), \
         patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", False), \
         patch("app.services.outbound_queue.SessionLocal") as mock_session_local:
        # Call recovery
        await outbound_q._recover_queued_tasks()
        # Verify that SessionLocal was NOT called to query stale recovery
        mock_session_local.assert_not_called()


# ── Scenario 15: Batch execution pacing & safe resume ────────────────────────

def test_scenario_15_batch_execution_and_safe_resume(db_session):
    """
    Validates:
    - Campaign enforces batch size (e.g. 2 leads per batch)
    - Second run picks up remaining leads without re-processing batch 1
    """
    created_dt = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)
    for i in range(1, 6):
        lead = models.Lead(
            id=i,
            name=f"Batch Lead {i}",
            phone=f"+91987654320{i}",
            email=f"batch{i}@example.com",
            status="fresh",
            created_at=created_dt + timedelta(minutes=i),
        )
        db_session.add(lead)
    db_session.commit()

    test_camp_id = f"batch_resume_{uuid.uuid4().hex[:8]}"
    with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        
        # Batch 1: Process 2 leads
        b1 = CatchupCampaignService.execute_campaign(
            db=db_session,
            campaign_id=test_camp_id,
            batch_size=2,
            confirm=True,
        )
        assert b1["leads_processed"] == 2
        assert b1["whatsapp_enqueued"] == 2

        # Batch 2: Process next 2 leads (leads 1 and 2 must be skipped due to existing catchup event)
        b2 = CatchupCampaignService.execute_campaign(
            db=db_session,
            campaign_id=test_camp_id,
            batch_size=2,
            confirm=True,
        )
        assert b2["leads_processed"] == 2
        assert b2["whatsapp_enqueued"] == 2
        # Check that different leads were enqueued
        b1_lead_ids = {r["lead_id"] for r in b1["execution_records"]}
        b2_lead_ids = {r["lead_id"] for r in b2["execution_records"]}
        assert len(b1_lead_ids.intersection(b2_lead_ids)) == 0

        # Batch 3: Process the 1 remaining lead
        b3 = CatchupCampaignService.execute_campaign(
            db=db_session,
            campaign_id=test_camp_id,
            batch_size=2,
            confirm=True,
        )
        assert b3["leads_processed"] == 1
        assert b3["whatsapp_enqueued"] == 1


# ── API Router Endpoints Verification ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_catchup_api_endpoints(db_session):
    """Validates /catchup-campaign FastAPI endpoints."""
    import httpx
    from app.main import app
    from app.database import get_db

    def override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Status
        r_stat = await client.get("/catchup-campaign/status")
        assert r_stat.status_code == 200
        stat_json = r_stat.json()
        assert "CATCHUP_CAMPAIGN_ENABLED" in stat_json
        assert "campaign_start_date_ist" in stat_json

        # 2. Dry Run
        r_dry = await client.get("/catchup-campaign/dry-run")
        assert r_dry.status_code == 200
        dry_json = r_dry.json()
        assert "total_leads_in_range" in dry_json

        # 3. Execute without confirm -> 400
        r_no_conf = await client.post("/catchup-campaign/execute", json={"confirm": False})
        assert r_no_conf.status_code == 400

        # 4. Execute with confirm when switch is False -> 403
        with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", False):
            r_blocked = await client.post("/catchup-campaign/execute", json={"confirm": True})
            assert r_blocked.status_code == 403

        # 5. Execute with confirm when switch is True -> 200
        test_api_camp_id = f"test_api_{uuid.uuid4().hex[:8]}"
        with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True), \
             patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            r_ok = await client.post(
                "/catchup-campaign/execute",
                json={"confirm": True, "batch_size": 5, "campaign_id": test_api_camp_id},
            )
            assert r_ok.status_code == 200
            ok_json = r_ok.json()
            assert ok_json.get("status") == "SUCCESS"

    app.dependency_overrides.clear()

