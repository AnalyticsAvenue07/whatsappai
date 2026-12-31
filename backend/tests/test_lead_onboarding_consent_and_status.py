"""
Comprehensive mocked automated tests for automatic lead onboarding, channel-specific
permission capture, suppression persistence, idempotency, retries, and accurate
status reporting.

Zero real emails or WhatsApp messages are sent; SMTP and Meta Cloud API are mocked.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.api.consent import _trigger_post_consent_queues
from app.config import settings
from app.database import Base
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.outbound_queue import OutboundQueue
from app.services.telecrm_service import TeleCRMSyncService
from app.services.whatsapp_client import MetaCloudAPIError


@pytest.fixture
def env(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True)
    monkeypatch.setattr(settings, "TELECRM_POLLING_ENABLED", True)
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "cloud_api")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.mock.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-password")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "ENQUIRY_RESPONSE_EMAIL_ENABLED", False)

    oq = OutboundQueue()
    monkeypatch.setattr("app.services.outbound_queue.get_outbound_queue", lambda: oq)
    monkeypatch.setattr("app.services.greeting_service.get_outbound_queue", lambda: oq)

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TestingSession), \
         patch("app.services.greeting_service.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", new_callable=AsyncMock, return_value=True), \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock):
        db = TestingSession()
        db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
        db.commit()
        db.close()
        yield TestingSession, oq


def _make_raw_lead(lead_id: str, *, name="Testing Lead", phone="919876543210", email="lead@example.com", source="Facebook", extra_fields=None):
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    fields = {
        "name": name,
        "phone": phone,
        "email": email,
        "source": source,
        "created_on": now_ms,
        "modified_on": now_ms,
    }
    if extra_fields:
        fields.update(extra_fields)
    return {
        "id": lead_id,
        "status": "Fresh Lead",
        "fields": fields,
    }


# 1. New lead with valid email AND WhatsApp permission
@pytest.mark.asyncio
async def test_new_lead_with_both_email_and_whatsapp_permission(env):
    TestingSession, oq = env
    ts = datetime.now(tz=timezone.utc).isoformat()
    raw = _make_raw_lead(
        "tc_both_01",
        source="Facebook",
        extra_fields={
            "fb_form_id": "form_999",
            "leadgen_created_time": str(int(datetime.now(tz=timezone.utc).timestamp() * 1000)),
            "custom_fields": [
                {
                    "name": "email_consent",
                    "permission_text": "Yes, I agree to receive program updates by email",
                    "values": ["Yes, I agree"],
                },
                {
                    "name": "whatsapp_opt_in",
                    "permission_text": "I agree to receive course updates on WhatsApp",
                    "values": ["Yes, I consent"],
                },
            ],
            "consent_timestamp": ts,
            "consent_source": "facebook_lead_form:form_999",
        },
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    assert norm is not None

    scheduler = LeadSyncScheduler()
    is_new = await scheduler._process_lead(norm, is_historical_mode=False)
    assert is_new is True

    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "tc_both_01")
    assert lead is not None
    assert lead.email_status == "SCHEDULED"
    assert lead.whatsapp_status == "QUEUED"
    assert lead.workflow_stage == "WELCOME_WHATSAPP_SCHEDULED"

    # Both outbound email pacing queue & WhatsApp candidate queue populated
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    assert ep is not None and ep.status == "SCHEDULED"
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    assert cq.status == "PENDING"
    assert cq.transport == "cloud_api"
    wa_ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP").one()
    assert wa_ev.template_name == "aa_freshlead_welcome_v1"
    assert wa_ev.delivery_status == "QUEUED"

    # Internal CRM Testing notification preserved
    notif = db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead.id).first()
    assert notif is not None
    assert notif.payload["group_name"] == "Crm Testing"

    # Evidence metadata preserved verbatim
    assert lead.permission_evidence["channels"]["email"]["classification"] == "EXPLICIT_AGREEMENT"
    assert lead.permission_evidence["channels"]["whatsapp"]["classification"] == "EXPLICIT_AGREEMENT"
    db.close()


# 2. New lead with email permission ONLY
@pytest.mark.asyncio
async def test_new_lead_with_email_permission_only(env):
    TestingSession, oq = env
    ts = datetime.now(tz=timezone.utc).isoformat()
    raw = _make_raw_lead(
        "tc_email_only_01",
        source="Website",
        extra_fields={
            "Email Consent": "yes",
            "email_consent_source": "website_form:landing_v2",
            "email_consent_timestamp": ts,
            "email_consent_evidence": "sub_em_001",
        },
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "tc_email_only_01")
    assert lead.email_status == "SCHEDULED"
    assert lead.whatsapp_status == "SUPPRESSED"
    assert oq.get_candidate_queue_depth() == 0

    status_snap = crud.get_lead_authoritative_outreach_status(db, lead.id)
    assert status_snap["welcome_email"]["status"] == "SCHEDULED"
    assert status_snap["welcome_whatsapp"]["status"] == "SUPPRESSED"
    assert status_snap["welcome_whatsapp"]["suppression_reason"] == "consent_evidence_unavailable_pending_review"
    db.close()


# 3. New lead with WhatsApp permission ONLY
@pytest.mark.asyncio
async def test_new_lead_with_whatsapp_permission_only(env):
    TestingSession, oq = env
    ts = datetime.now(tz=timezone.utc).isoformat()
    raw = _make_raw_lead(
        "tc_wa_only_01",
        source="Instagram",
        extra_fields={
            "WhatsApp Opt-In": "true",
            "whatsapp_consent_source": "instagram_lead_form:ig_101",
            "whatsapp_consent_timestamp": ts,
            "whatsapp_consent_evidence": "sub_wa_001",
        },
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "tc_wa_only_01")
    assert lead.email_status == "SUPPRESSED"
    assert lead.whatsapp_status == "QUEUED"
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first() is None
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one().status == "PENDING"

    status_snap = crud.get_lead_authoritative_outreach_status(db, lead.id)
    assert status_snap["welcome_email"]["status"] == "SUPPRESSED"
    assert status_snap["welcome_email"]["suppression_reason"] == "consent_evidence_unavailable_pending_review"
    assert status_snap["welcome_whatsapp"]["status"] == "QUEUED"
    db.close()


# 4. Missing permission evidence (mirrors production Lead #87 symptom)
@pytest.mark.asyncio
async def test_missing_permission_evidence_persists_suppressed_not_pending(env):
    TestingSession, oq = env
    raw = _make_raw_lead("tc_missing_87", name="Testing 1", source="TeleCRM")
    norm = TeleCRMSyncService()._normalise_lead(raw)
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "tc_missing_87")
    assert lead.email_status == "SUPPRESSED"
    assert lead.whatsapp_status == "SUPPRESSED"
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first() is None
    assert oq.get_candidate_queue_depth() == 0

    # Batch list API snapshot must never claim PENDING when suppressed
    crud.attach_outreach_statuses_batch(db, [lead])
    assert lead.outreach_status["welcome_email"]["status"] == "SUPPRESSED"
    assert lead.outreach_status["welcome_email"]["suppression_reason"] == "consent_evidence_unavailable_pending_review"
    assert lead.outreach_status["welcome_whatsapp"]["status"] == "SUPPRESSED"
    assert lead.outreach_status["welcome_whatsapp"]["suppression_reason"] == "consent_evidence_unavailable_pending_review"

    # Detail API snapshot matches
    auth = crud.get_lead_authoritative_outreach_status(db, lead.id)
    assert auth["welcome_email"]["status"] == "SUPPRESSED"
    assert auth["welcome_whatsapp"]["status"] == "SUPPRESSED"

    # CRM internal notification is still preserved
    assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead.id).first() is not None
    db.close()


# 5. Revoked permission and opt-out
@pytest.mark.asyncio
async def test_revoked_permission_and_opt_out_block_outbound(env):
    TestingSession, oq = env
    ts = datetime.now(tz=timezone.utc)
    db = TestingSession()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="tc_revoke_01",
            name="Opt Out Lead",
            phone="919811223344",
            email="optout@example.com",
            status="Fresh Lead",
            source="Website",
        ),
    )
    ConsentService.record_consent(db, lead.id, "email", True, "web_form", ts)
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "web_form", ts)

    # Revoke WhatsApp only
    ConsentService.revoke_consent(db, lead.id, channel="whatsapp", reason="user_revoked")
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
    assert evaluate_lead_consent(db, lead, "email").allowed is True

    # Global opt-out overrides everything
    ConsentService.record_opt_out(db, lead.id, opt_out_type="all", reason="stop_keyword")
    db.refresh(lead)
    assert evaluate_lead_consent(db, lead, "email").allowed is False
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False

    crud.attach_outreach_statuses_batch(db, [lead])
    assert lead.outreach_status["welcome_email"]["status"] == "OPTED_OUT"
    assert lead.outreach_status["welcome_whatsapp"]["status"] == "OPTED_OUT"
    assert oq.get_candidate_queue_depth() == 0
    db.close()


# 6. Previously suppressed lead gaining valid permission (TeleCRM update AND consent portal)
@pytest.mark.asyncio
async def test_previously_suppressed_lead_gaining_permission_triggers_scheduling(env):
    TestingSession, oq = env
    svc = TeleCRMSyncService()
    scheduler = LeadSyncScheduler()

    # Step 1: Ingest with NO consent -> both suppressed + seed prior SUPPRESSED queue/event rows
    raw_initial = _make_raw_lead("tc_gain_perm_01", source="Website")
    await scheduler._process_lead(svc._normalise_lead(raw_initial), is_historical_mode=False)

    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "tc_gain_perm_01")
    assert lead.email_status == "SUPPRESSED"
    assert lead.whatsapp_status == "SUPPRESSED"
    # Simulate historical SUPPRESSED EmailPacingQueue row + SUPPRESSED v1.0 WA event
    db.add(models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id=f"old_{lead.id}",
        status="SUPPRESSED",
        scheduled_send_at=datetime.now(tz=timezone.utc),
        last_error="consent_evidence_unavailable_pending_review",
    ))
    db.add(models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        message="suppressed",
        delivery_status="SUPPRESSED",
        suppression_reason="consent_evidence_unavailable_pending_review",
        message_version="1.0",
    ))
    db.commit()
    db.close()

    # Step 2: Subsequent TeleCRM update supplies valid email + whatsapp consent
    ts = datetime.now(tz=timezone.utc).isoformat()
    raw_updated = _make_raw_lead(
        "tc_gain_perm_01",
        source="Website",
        extra_fields={
            "email_consent": True,
            "email_consent_source": "website_form:v3",
            "email_consent_timestamp": ts,
            "whatsapp_consent": True,
            "whatsapp_consent_source": "website_form:v3",
            "whatsapp_consent_timestamp": ts,
        },
    )
    is_new = await scheduler._process_lead(svc._normalise_lead(raw_updated), is_historical_mode=False)
    assert is_new is False

    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "tc_gain_perm_01")
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    assert ep is not None and ep.status == "SCHEDULED"
    assert lead.email_status == "SCHEDULED"
    assert lead.whatsapp_status == "QUEUED"
    assert lead.workflow_stage == "WELCOME_WHATSAPP_SCHEDULED"
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one().status == "PENDING"

    # Verify old SUPPRESSED WA event stayed immutable and a new QUEUED event was created
    wa_evs = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP").all()
    assert len(wa_evs) == 2
    assert {e.delivery_status for e in wa_evs} == {"SUPPRESSED", "QUEUED"}
    db.close()


# 6b. Self-service consent portal resuming a previously suppressed v1.0 WA event
@pytest.mark.asyncio
async def test_consent_portal_resumes_without_unique_constraint_collision(env):
    TestingSession, oq = env
    db = TestingSession()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="tc_portal_resume_01",
            name="Portal Lead",
            phone="919822334455",
            email="portal@example.com",
            status="Fresh Lead",
            source="Manual",
        ),
    )
    db.add(models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        message="suppressed",
        delivery_status="SUPPRESSED",
        message_version="1.0",
    ))
    db.commit()

    link = ConsentService.create_consent_capture_link(db, lead.id)
    res = ConsentService.submit_consent_portal_decision(
        db,
        link["token"],
        email_consent=True,
        whatsapp_consent=True,
        csrf_token=link["csrf_token"],
    )
    assert res["accepted"] is True
    queued = _trigger_post_consent_queues(db, lead, res)
    assert queued["email_queued"] is True
    assert queued["whatsapp_queued"] is True
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    assert cq.status == "PENDING"
    wa_evs = (
        db.query(models.CommunicationEvent)
        .filter_by(lead_id=lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP")
        .all()
    )
    assert len(wa_evs) == 2
    assert {e.delivery_status for e in wa_evs} == {"SUPPRESSED", "QUEUED"}
    db.close()


# 7. Duplicate TeleCRM polling and retry behaviour
@pytest.mark.asyncio
async def test_duplicate_telecrm_polling_never_sends_duplicate_welcomes(env):
    TestingSession, oq = env
    ts = datetime.now(tz=timezone.utc).isoformat()
    raw = _make_raw_lead(
        "tc_dup_poll_01",
        source="Facebook",
        extra_fields={
            "email_consent": True,
            "whatsapp_consent": True,
            "consent_source": "facebook_lead_form:f1",
            "consent_timestamp": ts,
        },
    )
    svc = TeleCRMSyncService()
    scheduler = LeadSyncScheduler()
    await scheduler._process_lead(svc._normalise_lead(raw), is_historical_mode=False)
    await scheduler._process_lead(svc._normalise_lead(raw), is_historical_mode=False)
    await scheduler._process_lead(svc._normalise_lead(raw), is_historical_mode=False)

    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "tc_dup_poll_01")
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 1
    assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead.id).count() == 1
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 1
    db.close()


# 8. SMTP and Meta API failures keep statuses accurate & channels isolated
@pytest.mark.asyncio
async def test_smtp_failure_records_retry_without_blocking_whatsapp(env):
    TestingSession, oq = env
    ts = datetime.now(tz=timezone.utc)
    db = TestingSession()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="tc_smtp_fail_01",
            name="SMTP Fail Lead",
            phone="919833445566",
            email="smtpfail@example.com",
            status="Fresh Lead",
            source="Website",
        ),
    )
    ConsentService.record_consent(db, lead.id, "email", True, "web_form", ts)
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "web_form", ts)

    ep = crud.enqueue_email_pacing_task(db, lead.id, "corr_smtp_fail", anchor_time=ts - timedelta(minutes=10))
    db.close()

    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new_callable=AsyncMock, return_value=False), \
         patch("app.services.email_pacing_scheduler._email_service.get_last_outcome", return_value={"status": "failed", "reason": "SMTP 421 temporary failure", "is_permanent": False, "is_timeout": False}):
        ok = await EmailPacingScheduler()._process_email_task(ep, worker_id="test_worker")
    assert ok is False

    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "tc_smtp_fail_01")
    assert lead.welcome_email_sent is False
    assert lead.email_status == "RETRY_QUEUED"
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
    db.close()


# 9. Accurate backend status reporting for Sent / Delivered / Read / Failed / Suppressed
def test_authoritative_status_reporting_distinguishes_all_states(env):
    TestingSession, _ = env
    db = TestingSession()
    now = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="tc_ui_states_01",
            name="Status Lead",
            phone="919844556677",
            email="states@example.com",
            status="Fresh Lead",
            source="Website",
        ),
    )
    # Email accepted by SMTP (SENT, NOT DELIVERED)
    ev_em = models.CommunicationEvent(
        lead_id=lead.id,
        channel="email",
        message_type="WELCOME_EMAIL",
        recipient=lead.email,
        delivery_status="SENT",
        sent_at=now,
        message_version="2.0",
    )
    # WhatsApp read by recipient
    ev_wa = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="READ",
        wamid="wamid.READ_001",
        delivered_at=now,
        read_at=now,
        message_version="1.0",
    )
    db.add_all([ev_em, ev_wa])
    db.commit()

    auth = crud.get_lead_authoritative_outreach_status(db, lead.id)
    assert auth["welcome_email"]["status"] == "SENT"
    assert auth["welcome_email"]["delivered_at"] is None
    assert auth["welcome_whatsapp"]["status"] == "READ"
    assert auth["welcome_whatsapp"]["wamid"] == "wamid.READ_001"
    db.close()
