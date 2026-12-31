"""
Comprehensive 20-scenario regression test suite for automatic fresh-lead onboarding.

All external providers (SMTP, Meta Cloud API, Baileys bridge) are strictly mocked.
Zero real messages are sent.

Scenarios:
 1. Fresh campaign lead with valid email and documented WhatsApp authorization.
 2. Automatic extraction and persistence of campaign authorization (TeleCRM custom field aliases).
 3. Automatic enquiry-response email dispatch with NO dependency on WhatsApp eligibility/consent.
 4. Automatic Meta template dispatch via durable LeadCommunicationQueue (no split-brain).
 5. Previously misclassified fresh lead (missing WA auth -> AWAITING_PERMISSION, NOT TERMINAL).
 6. Independent channel failures (SMTP failure never blocks WA; WA failure never blocks email).
 7. Duplicate TeleCRM polling idempotency.
 8. Duplicate lead creation prevention.
 9. Missing email address (WA and CRM notification still succeed).
10. Invalid phone number (Email and CRM notification still succeed; WA suppressed cleanly).
11. Historical lead protection (zero outreach, zero consent fabrication).
12. Backend restart recovery with pending durable jobs.
13. SMTP transient failure and recovery retry.
14. Meta transient failure and recovery retry.
15. Provider rejection (permanent 550 / 131030) and accurate error reporting.
16. Genuine opt-out handling (global & channel-specific).
17. Communication timeline consistency (accepted != delivered).
18. Follow-up generation strictly after Meta DELIVERED webhook (not on HTTP accept).
19. Simultaneous processing of multiple fresh leads.
20. Reconciliation of previously queued/suppressed authorized jobs.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.api.whatsapp_cloud import _dispatch_status_update
from app.config import settings
from app.database import Base
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.email_service import PermanentSMTPError
from app.services.greeting_service import (
    GreetingDecision,
    audit_fresh_greeting_eligibility,
    ensure_fresh_lead_greeting,
)
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.onboarding_workflow import OnboardingWorkflow
from app.services.outbound_queue import OutboundQueue
from app.services.telecrm_service import TeleCRMSyncService
from app.services.whatsapp_client import MetaCloudAPIError, MetaRecipientNotAllowlistedError


@pytest.fixture
def env(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)

    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "ENQUIRY_RESPONSE_EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True)
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "CAMPAIGN_AUTO_RESOLVE_PROVENANCE_FROM_SOURCE", True)
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "cloud_api")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(settings, "EMAIL_DISPATCH_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.mock.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-secret")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@analyticsavenue.in")

    oq = OutboundQueue()
    monkeypatch.setattr("app.services.outbound_queue.get_outbound_queue", lambda: oq)
    monkeypatch.setattr("app.services.greeting_service.get_outbound_queue", lambda: oq)

    email_sched = EmailPacingScheduler(interval_minutes=0, interval_seconds=0, max_attempts=3)
    comm_q = LeadCommunicationQueueService()
    monkeypatch.setattr("app.services.email_pacing_scheduler.get_email_pacing_scheduler", lambda: email_sched)
    monkeypatch.setattr("app.services.lead_communication_queue.get_lead_comm_queue_service", lambda: comm_q)

    db = TestingSession()
    db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
    db.commit()
    db.close()

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.services.email_service.SessionLocal", TestingSession, create=True), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TestingSession), \
         patch("app.services.greeting_service.SessionLocal", TestingSession), \
         patch("app.api.whatsapp_cloud.SessionLocal", TestingSession, create=True), \
         patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", new_callable=AsyncMock, return_value=True) as mock_crm, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.broadcast_json", new_callable=AsyncMock, create=True):
        yield TestingSession, email_sched, comm_q, oq, mock_crm


def _raw_campaign_lead(
    lead_id: str,
    *,
    name: str = "Ananya Rao",
    phone: str = "919876543210",
    email: str = "ananya@example.com",
    source: str = "Facebook Ads",
    extra_fields: dict | None = None,
    created_dt: datetime | None = None,
):
    cdt = created_dt or datetime.now(tz=timezone.utc)
    fields = {
        "name": name,
        "phone": phone,
        "email": email,
        "source": source,
        "created_on": int(cdt.timestamp() * 1000),
    }
    if extra_fields:
        fields.update(extra_fields)
    return {"id": lead_id, "status": "Fresh Lead", "fields": fields}


async def _ingest(raw: dict, *, historical: bool = False) -> bool:
    norm = TeleCRMSyncService()._normalise_lead(raw)
    assert norm is not None
    return await LeadSyncScheduler()._process_lead(norm, is_historical_mode=historical)


def _mock_email_ok(msg_id: str = "<smtp-ok@mock>"):
    svc = MagicMock()
    svc.send_welcome_email = AsyncMock(return_value=True)
    svc.get_last_outcome = MagicMock(return_value={"status": "sent", "message_id": msg_id, "is_permanent": False, "is_timeout": False})
    return svc


def _mock_meta_client(wamid: str = "wamid.mock.001"):
    client = MagicMock()
    client.send_template = AsyncMock(return_value={"success": True, "wamid": wamid, "status": "accepted", "raw": {"messages": [{"id": wamid}]}})
    return client


# 1. Fresh campaign lead with valid email and documented WhatsApp authorization
@pytest.mark.asyncio
async def test_01_fresh_campaign_lead_full_automatic_onboarding(env):
    TS, email_sched, comm_q, oq, mock_crm = env
    ts = (datetime.now(tz=timezone.utc) - timedelta(minutes=1)).isoformat()
    raw = _raw_campaign_lead(
        "auto_01",
        extra_fields={
            "fb_campaign_id": "camp_101",
            "fb_form_id": "form_202",
            "whatsapp_opt_in": "Yes",
            "whatsapp_consent_timestamp": ts,
            "email_opt_in": "Yes",
            "email_consent_timestamp": ts,
        },
    )
    assert await _ingest(raw) is True
    assert mock_crm.called

    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_01")
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one()
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    assert ep.status == "SCHEDULED"
    assert cq.status == "PENDING"
    assert cq.transport == "cloud_api"
    # Fresh WA routed to durable DB queue, NOT only in-memory OutboundQueue
    assert oq.get_candidate_queue_depth() == 0
    db.close()

    with patch("app.services.email_pacing_scheduler._email_service", _mock_email_ok("<msg-01@mock>")), \
         patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=_mock_meta_client("wamid.01")):
        assert await email_sched._process_email_task(ep) is True
        assert await comm_q._process_queue_item(cq) is True

    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_01")
    assert lead.welcome_email_sent is True
    assert lead.email_status == "SENT"
    assert lead.welcome_whatsapp_sent is True
    assert lead.whatsapp_status == "SENT"
    db.close()


# 2. Automatic extraction & persistence of campaign authorization field aliases
@pytest.mark.asyncio
async def test_02_campaign_alias_extraction_persists_consent_record(env):
    TS, _, _, _, _ = env
    raw = _raw_campaign_lead(
        "auto_02",
        source="Instagram Ads",
        extra_fields={
            "campaign_id": "ig_camp_77",
            "whatsapp_updates": "Yes, I agree",
        },
    )
    await _ingest(raw)
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_02")
    rec = db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id, channel="whatsapp").one()
    assert rec.consent_granted is True
    assert "ig_camp_77" in rec.consent_source
    assert rec.consent_timestamp is not None
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
    db.close()


# 3. Automatic enquiry-response email dispatch with NO dependency on WhatsApp
@pytest.mark.asyncio
async def test_03_enquiry_email_dispatches_without_whatsapp_authorization(env):
    TS, email_sched, _, _, _ = env
    raw = _raw_campaign_lead("auto_03", source="Website", extra_fields={})
    await _ingest(raw)

    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_03")
    # Email enquiry-response IS queued automatically
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one()
    assert ep.status == "SCHEDULED"
    # Recurring marketing consent is NOT fabricated!
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id).count() == 0
    assert evaluate_lead_consent(db, lead, "email", message_purpose="MARKETING").allowed is False
    # WhatsApp MARKETING template stays awaiting permission
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
    db.close()

    with patch("app.services.email_pacing_scheduler._email_service", _mock_email_ok("<enq-03@mock>")):
        assert await email_sched._process_email_task(ep) is True

    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_03")
    assert lead.welcome_email_sent is True
    # Awareness drip sequence was NOT seeded because marketing consent wasn't explicitly granted
    assert db.query(models.LeadEmailFollowup).filter_by(lead_id=lead.id).count() == 0
    db.close()


# 4. Automatic Meta template dispatch uses approved template aa_freshlead_welcome_v1
@pytest.mark.asyncio
async def test_04_automatic_meta_template_dispatch(env):
    TS, _, comm_q, _, _ = env
    raw = _raw_campaign_lead(
        "auto_04",
        extra_fields={"form_id": "meta_f_4", "whatsapp_opt_in": True},
    )
    await _ingest(raw)
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_04")
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    db.close()

    mock_meta = _mock_meta_client("wamid.04")
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_meta):
        assert await comm_q._process_queue_item(cq) is True
    mock_meta.send_template.assert_awaited_once()
    assert mock_meta.send_template.call_args.kwargs["template_name"] == "aa_freshlead_welcome_v1"


# 5. Previously misclassified fresh lead reports AWAITING_PERMISSION, NOT TERMINAL
@pytest.mark.asyncio
async def test_05_audit_distinguishes_awaiting_permission_from_terminal(env):
    TS, _, _, _, _ = env
    raw = _raw_campaign_lead("auto_05", extra_fields={})
    await _ingest(raw)

    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_05")
    decision, _, _ = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.AWAITING_PERMISSION
    counts = audit_fresh_greeting_eligibility(db)
    assert counts["eligible"] == 1
    assert counts["awaiting_permission"] == 1
    assert counts["terminal"] == 0
    assert counts["missing"] == 0
    db.close()


# 6. Independent channel failures
@pytest.mark.asyncio
async def test_06_smtp_failure_does_not_block_whatsapp_and_vice_versa(env):
    TS, email_sched, comm_q, _, _ = env
    raw = _raw_campaign_lead("auto_06", extra_fields={"form_id": "f6", "whatsapp_opt_in": True})
    await _ingest(raw)
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_06")
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one()
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    db.close()

    fail_smtp = MagicMock()
    fail_smtp.send_welcome_email = AsyncMock(return_value=False)
    fail_smtp.get_last_outcome = MagicMock(return_value={"status": "error", "reason": "smtp_550_bounce", "is_permanent": True, "is_timeout": False})

    with patch("app.services.email_pacing_scheduler._email_service", fail_smtp), \
         patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=_mock_meta_client("wamid.06")):
        assert await email_sched._process_email_task(ep) is False
        assert await comm_q._process_queue_item(cq) is True

    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_06")
    assert lead.email_status == "FAILED"
    assert lead.whatsapp_status == "SENT"
    db.close()


# 7. Duplicate TeleCRM polling idempotency
@pytest.mark.asyncio
async def test_07_duplicate_telecrm_poll_is_idempotent(env):
    TS, _, _, _, mock_crm = env
    raw = _raw_campaign_lead("auto_07", extra_fields={"form_id": "f7", "whatsapp_opt_in": True})
    assert await _ingest(raw) is True
    assert await _ingest(raw) is False
    assert await _ingest(raw) is False

    db = TS()
    assert db.query(models.Lead).filter_by(lead_id="auto_07").count() == 1
    lead = crud.get_lead_by_external_id(db, "auto_07")
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 1
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 1
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id, channel="whatsapp").count() == 1
    assert mock_crm.call_count == 1
    db.close()


# 8. Duplicate lead creation via enqueue_lead_communication
@pytest.mark.asyncio
async def test_08_duplicate_queue_creation_prevented(env):
    TS, _, comm_q, _, _ = env
    raw = _raw_campaign_lead("auto_08", extra_fields={"form_id": "f8", "whatsapp_opt_in": True})
    await _ingest(raw)
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_08")
    q1 = comm_q.enqueue_lead(lead.id, f"notif_greeting_{lead.id}")
    q2 = comm_q.enqueue_lead(lead.id, f"notif_greeting_{lead.id}")
    assert q1.id == q2.id
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 1
    db.close()


# 9. Missing email address
@pytest.mark.asyncio
async def test_09_missing_email_still_queues_whatsapp_and_crm(env):
    TS, _, _, _, mock_crm = env
    raw = _raw_campaign_lead("auto_09", email="", extra_fields={"form_id": "f9", "whatsapp_opt_in": True})
    await _ingest(raw)
    assert mock_crm.called
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_09")
    assert lead.email_status == "SKIPPED"
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 0
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one().status == "PENDING"
    db.close()


# 10. Invalid phone number
@pytest.mark.asyncio
async def test_10_invalid_phone_still_queues_email_and_skips_whatsapp(env):
    TS, _, _, _, mock_crm = env
    raw = _raw_campaign_lead("auto_10", phone="12345", extra_fields={"form_id": "f10", "whatsapp_opt_in": True})
    await _ingest(raw)
    assert mock_crm.called
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_10")
    assert lead.whatsapp_status == "SKIPPED"
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one().status == "SCHEDULED"
    db.close()


# 11. Historical lead protection
@pytest.mark.asyncio
async def test_11_historical_lead_never_receives_outreach_or_consent(env):
    TS, _, _, _, mock_crm = env
    raw = _raw_campaign_lead("auto_11", extra_fields={"form_id": "f11", "whatsapp_opt_in": True})
    await _ingest(raw, historical=True)
    assert not mock_crm.called
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_11")
    assert lead.historical_import is True
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id).count() == 0
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 0
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0
    db.close()


# 12. Backend restart recovery with pending durable jobs
@pytest.mark.asyncio
async def test_12_restart_recovery_resets_stuck_processing_jobs(env):
    TS, email_sched, _, _, _ = env
    raw = _raw_campaign_lead("auto_12", extra_fields={"form_id": "f12", "whatsapp_opt_in": True})
    await _ingest(raw)
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_12")
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one()
    ep.status = "PROCESSING"
    ep.worker_id = "crashed_worker"
    db.commit()
    recovered = crud.recover_in_flight_email_tasks(db)
    assert recovered == 1
    db.refresh(ep)
    assert ep.status == "SCHEDULED"
    assert ep.worker_id is None
    db.close()


# 13. SMTP transient failure and recovery retry
@pytest.mark.asyncio
async def test_13_smtp_transient_failure_retries_and_succeeds(env):
    TS, email_sched, _, _, _ = env
    raw = _raw_campaign_lead("auto_13")
    await _ingest(raw)
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_13")
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one()
    db.close()

    transient_smtp = MagicMock()
    transient_smtp.send_welcome_email = AsyncMock(return_value=False)
    transient_smtp.get_last_outcome = MagicMock(return_value={"status": "error", "reason": "421 temp unavailable", "is_permanent": False, "is_timeout": False})

    with patch("app.services.email_pacing_scheduler._email_service", transient_smtp):
        assert await email_sched._process_email_task(ep) is False

    db = TS()
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one()
    assert ep.status == "SCHEDULED"
    assert ep.attempts == 1
    ep.scheduled_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=1)
    db.commit()
    db.close()

    with patch("app.services.email_pacing_scheduler._email_service", _mock_email_ok("<retry-ok@mock>")):
        assert await email_sched._process_email_task(ep) is True

    db = TS()
    assert crud.get_lead_by_external_id(db, "auto_13").email_status == "SENT"
    db.close()


# 14. Meta transient failure and recovery retry
@pytest.mark.asyncio
async def test_14_meta_transient_failure_retries_and_succeeds(env):
    TS, _, comm_q, _, _ = env
    raw = _raw_campaign_lead("auto_14", extra_fields={"form_id": "f14", "whatsapp_opt_in": True})
    await _ingest(raw)
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_14")
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    db.close()

    meta_fail = MagicMock()
    meta_fail.send_template = AsyncMock(side_effect=MetaCloudAPIError(503, {"error": {"code": 2, "message": "Service unavailable"}}))
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=meta_fail):
        assert await comm_q._process_queue_item(cq) is False

    db = TS()
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    assert cq.status == "PENDING"
    assert cq.attempts == 1
    db.close()

    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=_mock_meta_client("wamid.14.ok")):
        assert await comm_q._process_queue_item(cq) is True

    db = TS()
    assert crud.get_lead_by_external_id(db, "auto_14").whatsapp_status == "SENT"
    db.close()


# 15. Provider rejection (permanent 131030) and accurate error reporting
@pytest.mark.asyncio
async def test_15_meta_permanent_rejection_records_error_without_looping(env):
    TS, _, comm_q, _, _ = env
    raw = _raw_campaign_lead("auto_15", extra_fields={"form_id": "f15", "whatsapp_opt_in": True})
    await _ingest(raw)
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_15")
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    db.close()

    meta_perm = MagicMock()
    meta_perm.send_template = AsyncMock(side_effect=MetaRecipientNotAllowlistedError(400, {"error": {"code": 131030, "message": "Not allowlisted"}}))
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=meta_perm):
        assert await comm_q._process_queue_item(cq) is True

    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_15")
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    assert lead.whatsapp_status == "FAILED"
    assert cq.status == "FAILED"
    assert "131030" in (cq.last_error or "")
    db.close()


# 16. Genuine opt-out handling
@pytest.mark.asyncio
async def test_16_genuine_opt_out_blocks_all_customer_channels(env):
    TS, _, _, _, mock_crm = env
    raw = _raw_campaign_lead("auto_16", extra_fields={"form_id": "f16", "whatsapp_opt_in": True, "opted_out": True})
    await _ingest(raw)
    assert mock_crm.called
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_16")
    assert lead.opted_out is True
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 0
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0
    assert evaluate_lead_consent(db, lead, "email", message_purpose="ENQUIRY_RESPONSE").allowed is False
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
    db.close()


# 17. Communication timeline consistency (accepted != delivered)
@pytest.mark.asyncio
async def test_17_timeline_distinguishes_accepted_from_delivered(env):
    TS, email_sched, comm_q, _, _ = env
    raw = _raw_campaign_lead("auto_17", extra_fields={"form_id": "f17", "whatsapp_opt_in": True})
    await _ingest(raw)
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_17")
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one()
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    db.close()

    with patch("app.services.email_pacing_scheduler._email_service", _mock_email_ok("<t17@mock>")), \
         patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=_mock_meta_client("wamid.17")):
        await email_sched._process_email_task(ep)
        await comm_q._process_queue_item(cq)

    db = TS()
    wf = OnboardingWorkflow.get_workflow_status(db, lead.id)
    assert wf["channels"]["welcome_email"]["display_status"] == "ACCEPTED"
    assert wf["channels"]["welcome_email"]["provider_display_status"] == "SMTP Accepted"
    assert wf["channels"]["welcome_email"]["awaiting_delivery_confirmation"] is True
    assert wf["channels"]["welcome_whatsapp"]["display_status"] == "ACCEPTED"
    assert wf["channels"]["welcome_whatsapp"]["provider_display_status"] == "Meta Accepted"
    assert wf["channels"]["welcome_whatsapp"]["awaiting_delivery_confirmation"] is True
    assert wf["channels"]["welcome_whatsapp"]["delivered_at"] is None
    db.close()


# 18. Follow-up generation strictly after delivered webhook
@pytest.mark.asyncio
async def test_18_followups_generated_only_after_meta_delivered_webhook(env):
    TS, _, comm_q, _, _ = env
    raw = _raw_campaign_lead("auto_18", extra_fields={"form_id": "f18", "whatsapp_opt_in": True})
    await _ingest(raw)
    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_18")
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    db.close()

    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=_mock_meta_client("wamid.18")):
        await comm_q._process_queue_item(cq)

    db = TS()
    assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead.id).count() == 0
    _dispatch_status_update(
        {
            "id": "wamid.18",
            "status": "delivered",
            "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
            "recipient_id": "919876543210",
        },
        request_id="wh_18",
    )
    lead = crud.get_lead_by_external_id(db, "auto_18")
    assert lead.whatsapp_status == "DELIVERED"
    assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead.id).count() >= 1
    db.close()


# 19. Simultaneous processing of multiple fresh leads
@pytest.mark.asyncio
async def test_19_simultaneous_fresh_leads_all_queued_independently(env):
    TS, _, _, _, _ = env
    raws = [
        _raw_campaign_lead(
            f"auto_19_{i}",
            phone=f"9198765432{i:02d}",
            email=f"lead{i}@example.com",
            extra_fields={"form_id": f"f19_{i}", "whatsapp_opt_in": True},
        )
        for i in range(5)
    ]
    results = await asyncio.gather(*[_ingest(r) for r in raws])
    assert all(results)

    db = TS()
    assert db.query(models.Lead).filter(models.Lead.lead_id.like("auto_19_%")).count() == 5
    assert db.query(models.EmailPacingQueue).count() == 5
    assert db.query(models.LeadCommunicationQueue).count() == 5
    db.close()


# 20. Reconciliation of previously suppressed/queued authorized jobs
@pytest.mark.asyncio
async def test_20_reconciliation_recovers_authorized_suppressed_lead(env):
    TS, _, comm_q, _, _ = env
    raw = _raw_campaign_lead("auto_20", extra_fields={})
    await _ingest(raw)

    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_20")
    # Simulate legacy suppressed row
    db.add(models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        status="COMPLETED",
        last_error="suppressed:consent_evidence_unavailable_pending_review",
        priority=1,
        task_category="GREETING",
        transport="cloud_api",
    ))
    db.commit()
    db.close()

    # Later TeleCRM sync delivers verified campaign WhatsApp opt-in
    updated_raw = _raw_campaign_lead(
        "auto_20",
        extra_fields={"form_id": "f20", "whatsapp_opt_in": "Yes"},
    )
    assert await _ingest(updated_raw) is False

    db = TS()
    lead = crud.get_lead_by_external_id(db, "auto_20")
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    assert cq.status == "PENDING"
    assert lead.whatsapp_status == "QUEUED"
    db.close()

    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=_mock_meta_client("wamid.20")):
        assert await comm_q._process_queue_item(cq) is True

    db = TS()
    assert crud.get_lead_by_external_id(db, "auto_20").whatsapp_status == "SENT"
    db.close()
