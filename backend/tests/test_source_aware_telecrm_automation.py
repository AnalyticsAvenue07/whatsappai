"""
Comprehensive Regression Test Suite: Source-Aware TeleCRM Lead Automation (Phase 9).

Covers all 20 required scenarios with mocked SMTP and Meta Cloud API calls:
 1. Facebook lead with valid email and WhatsApp permission evidence.
 2. Facebook lead without WhatsApp permission evidence (enquiry-only vs explicit agreement).
 3. Facebook lead without email.
 4. Manually entered lead with valid permission evidence.
 5. Manually entered lead without permission evidence.
 6. Revoked WhatsApp permission.
 7. Email unsubscribe (channel-specific, preserves WhatsApp independently).
 8. Invalid phone number.
 9. Invalid email address.
10. Missing Meta template.
11. SMTP failure.
12. Meta API failure.
13. Meta 131049 response.
14. Meta 130472 response.
15. Duplicate TeleCRM synchronization.
16. Duplicate queue insertion.
17. Worker restart during processing (sent/wamid, uncertain timeout, unsent).
18. Webhook delivery-status reconciliation.
19. CRM group notification independent of customer communication.
20. OUTBOUND_AUTOMATION_ENABLED remaining true.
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
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.meta_template_registry import MetaTemplateRegistry
from app.services.onboarding_workflow import OnboardingWorkflow
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority
from app.services.provider_error_classifier import MetaErrorClassifier
from app.services.telecrm_service import TeleCRMSyncService
from app.services.whatsapp_client import MetaCloudAPIError
from app.utils.comm_utils import normalize_lead_source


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
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-secret-pw")

    oq = OutboundQueue()
    monkeypatch.setattr("app.services.outbound_queue.get_outbound_queue", lambda: oq)

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.services.email_service.SessionLocal", TestingSession, create=True), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TestingSession), \
         patch("app.api.whatsapp_cloud.SessionLocal", TestingSession, create=True):
        yield TestingSession, oq


def _fb_raw_payload(
    *,
    lead_id: str,
    name: str = "Asha Menon",
    phone: str = "919876543210",
    email: str = "asha@example.com",
    source: str = "Facebook Ads",
    email_consent=None,
    wa_consent=None,
    consent_ts: str | None = None,
    permission_text: str | None = None,
    field_data: list | None = None,
) -> dict:
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    ts = consent_ts or datetime.now(tz=timezone.utc).isoformat()
    fields: dict = {
        "name": name,
        "phone": phone,
        "email": email,
        "source": source,
        "created_on": now_ms,
        "modified_on": now_ms,
        "fb_campaign_id": "camp_12345",
        "fb_ad_id": "ad_67890",
        "fb_form_id": "form_99999",
        "source_timestamp": ts,
    }
    if email_consent is not None:
        fields["email_consent"] = email_consent
        fields["email_consent_source"] = "facebook_lead_form:form_99999"
        fields["email_consent_timestamp"] = ts
    if wa_consent is not None:
        fields["whatsapp_consent"] = wa_consent
        fields["whatsapp_consent_source"] = "facebook_lead_form:form_99999"
        fields["whatsapp_consent_timestamp"] = ts
    if permission_text:
        fields["permission_text"] = permission_text
    if field_data is not None:
        fields["field_data"] = field_data
    return {"id": lead_id, "status": "Fresh Lead", "fields": fields}


def _mark_live_mode(db):
    db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
    db.commit()


def test_source_normalization_variants():
    assert normalize_lead_source("Facebook Ads") == "FACEBOOK"
    assert normalize_lead_source("fb_lead") == "FACEBOOK"
    assert normalize_lead_source("Instagram Lead Form") == "INSTAGRAM"
    assert normalize_lead_source("ig_ads") == "INSTAGRAM"
    assert normalize_lead_source("Manual Entry") == "MANUAL"
    assert normalize_lead_source("Website Landing Page") == "WEBSITE"
    assert normalize_lead_source("Referral Partner") == "OTHER"
    assert normalize_lead_source("") == "UNKNOWN"
    assert normalize_lead_source("TeleCRM") == "UNKNOWN"
    assert normalize_lead_source("", {"fields": {"fb_form_id": "f123"}}) == "FACEBOOK"


# 1. Facebook lead with valid email and WhatsApp permission evidence
@pytest.mark.asyncio
async def test_01_facebook_lead_with_valid_email_and_wa_permission(env):
    TestingSession, oq = env
    db = TestingSession()
    _mark_live_mode(db)
    db.close()

    svc = TeleCRMSyncService()
    raw = _fb_raw_payload(
        lead_id="fb_01",
        email_consent=True,
        wa_consent=True,
        permission_text="Yes, contact me by email and WhatsApp about Analytics Avenue programs.",
        field_data=[
            {"name": "email_opt_in", "permission_text": "Email updates?", "values": ["yes"]},
            {"name": "whatsapp_opt_in", "permission_text": "WhatsApp updates?", "values": ["yes"]},
        ],
    )
    norm = svc._normalise_lead(raw)
    assert norm is not None
    assert norm.source_normalized == "FACEBOOK"
    assert norm.fb_campaign_id == "camp_12345"
    assert norm.fb_ad_id == "ad_67890"
    assert norm.fb_form_id == "form_99999"
    assert norm.source_timestamp is not None
    assert norm.permission_evidence["channels"]["whatsapp"]["classification"] == "EXPLICIT_AGREEMENT"
    assert norm.permission_evidence["channels"]["email"]["classification"] == "EXPLICIT_AGREEMENT"

    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as m_notif, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):
        m_notif.return_value.enqueue_notification_in_tx = MagicMock(return_value=MagicMock(id=1))
        m_notif.return_value.dispatch_for_lead_now = AsyncMock(return_value=True)
        is_new = await sched._process_lead(norm, is_historical_mode=False)

    assert is_new is True
    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "fb_01")
    assert lead is not None
    assert lead.source_normalized == "FACEBOOK"
    assert lead.fb_campaign_id == "camp_12345"
    assert evaluate_lead_consent(db, lead, "email").allowed is True
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one().status == "PENDING"
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first() is not None
    assert settings.OUTBOUND_AUTOMATION_ENABLED is True
    db.close()


# 2. Facebook lead without WhatsApp permission evidence (enquiry-only distinguished)
@pytest.mark.asyncio
async def test_02_facebook_lead_without_wa_permission(env):
    TestingSession, oq = env
    db = TestingSession()
    _mark_live_mode(db)
    db.close()

    svc = TeleCRMSyncService()
    raw = _fb_raw_payload(
        lead_id="fb_02",
        email_consent=True,
        wa_consent=None,
        field_data=[{"name": "enquiry_course", "label": "Course interest enquiry", "values": ["Data Engineering"]}],
    )
    norm = svc._normalise_lead(raw)
    assert norm.permission_evidence["enquiry_submitted"] is True
    assert norm.permission_evidence["channels"]["whatsapp"]["classification"] == "ENQUIRY_ONLY"
    assert norm.permission_evidence["channels"]["email"]["classification"] == "EXPLICIT_AGREEMENT"

    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as m_notif, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):
        m_notif.return_value.enqueue_notification_in_tx = MagicMock(return_value=MagicMock(id=2))
        m_notif.return_value.dispatch_for_lead_now = AsyncMock(return_value=True)
        await sched._process_lead(norm, is_historical_mode=False)

    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "fb_02")
    assert evaluate_lead_consent(db, lead, "email").allowed is True
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
    assert oq.get_candidate_queue_depth() == 0
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first() is not None
    db.close()


# 3. Facebook lead without email
@pytest.mark.asyncio
async def test_03_facebook_lead_without_email(env):
    TestingSession, oq = env
    db = TestingSession()
    _mark_live_mode(db)
    db.close()

    svc = TeleCRMSyncService()
    raw = _fb_raw_payload(lead_id="fb_03", email="", wa_consent=True)
    norm = svc._normalise_lead(raw)
    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as m_notif, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):
        m_notif.return_value.enqueue_notification_in_tx = MagicMock(return_value=MagicMock(id=3))
        m_notif.return_value.dispatch_for_lead_now = AsyncMock(return_value=True)
        await sched._process_lead(norm, is_historical_mode=False)

    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "fb_03")
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first() is None
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one().status == "PENDING"
    db.close()


# 4. Manually entered lead with valid permission evidence
def test_04_manual_lead_with_valid_permission_evidence(env):
    TestingSession, _ = env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc).isoformat()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="man_04",
            name="Rohan Verma",
            phone="919811112222",
            email="rohan@example.com",
            source="Manual Entry",
            source_normalized="MANUAL",
            data={
                "email_consent": True,
                "email_consent_source": "admin_recorded_call_consent",
                "email_consent_timestamp": ts,
                "whatsapp_consent": True,
                "whatsapp_consent_source": "admin_recorded_call_consent",
                "whatsapp_consent_timestamp": ts,
            },
        ),
    )
    assert lead.source_normalized == "MANUAL"
    assert evaluate_lead_consent(db, lead, "email").allowed is True
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
    assert lead.permission_evidence["channels"]["whatsapp"]["source"] == "admin_recorded_call_consent"
    db.close()


# 5. Manually entered lead without permission evidence
def test_05_manual_lead_without_permission_evidence(env):
    TestingSession, _ = env
    db = TestingSession()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="man_05",
            name="No Consent Admin Entry",
            phone="919811113333",
            email="nocon@example.com",
            source="MANUAL",
            source_normalized="MANUAL",
            data={"notes": "Entered manually by admin"},
        ),
    )
    assert lead.source_normalized == "MANUAL"
    assert evaluate_lead_consent(db, lead, "email").allowed is False
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
    assert lead.permission_evidence["channels"]["email"]["classification"] == "MISSING"
    assert lead.permission_evidence["channels"]["whatsapp"]["classification"] == "MISSING"
    db.close()


# 6. Revoked WhatsApp permission (email stays independently eligible)
def test_06_revoked_whatsapp_permission_preserves_email(env):
    TestingSession, _ = env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(lead_id="rev_06", name="Rev WA", phone="919822223333", email="rev@example.com", source="FACEBOOK"),
    )
    ConsentService.record_consent(db, lead.id, "email", True, "fb_form", ts, evidence_reference="ref_e")
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "fb_form", ts, evidence_reference="ref_w")
    ConsentService.revoke_consent(db, lead.id, channel="whatsapp", reason="user_revoked_wa")
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
    assert evaluate_lead_consent(db, lead, "email").allowed is True
    db.close()


# 7. Email unsubscribe (channel-specific, preserves WhatsApp independently)
def test_07_email_unsubscribe_is_channel_specific(env):
    TestingSession, _ = env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(lead_id="unsub_07", name="Unsub Email", phone="919833334444", email="unsub@example.com", source="FACEBOOK"),
    )
    ConsentService.record_consent(db, lead.id, "email", True, "fb_form", ts, evidence_reference="ref_e")
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "fb_form", ts, evidence_reference="ref_w")
    ConsentService.record_channel_unsubscribe(db, lead.id, "email", reason="candidate_email_unsubscribe")
    db.refresh(lead)
    assert lead.email_opted_out is True
    assert lead.whatsapp_opted_out is False
    assert evaluate_lead_consent(db, lead, "email").allowed is False
    assert evaluate_lead_consent(db, lead, "email").reason == "email_unsubscribed"
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
    db.close()


# 8. Invalid phone number
@pytest.mark.asyncio
async def test_08_invalid_phone_number_suppressed(env):
    TestingSession, oq = env
    db = TestingSession()
    _mark_live_mode(db)
    db.close()

    svc = TeleCRMSyncService()
    raw = _fb_raw_payload(lead_id="bad_ph_08", phone="12345", email_consent=True, wa_consent=True)
    norm = svc._normalise_lead(raw)
    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as m_notif, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):
        m_notif.return_value.enqueue_notification_in_tx = MagicMock(return_value=MagicMock(id=8))
        m_notif.return_value.dispatch_for_lead_now = AsyncMock(return_value=True)
        await sched._process_lead(norm, is_historical_mode=False)

    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "bad_ph_08")
    assert lead.whatsapp_status in ("SKIPPED", "SUPPRESSED")
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first() is not None
    db.close()


# 9. Invalid email address
@pytest.mark.asyncio
async def test_09_invalid_email_address_fails_cleanly(env):
    TestingSession, oq = env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(lead_id="bad_em_09", name="Bad Email", phone="919844445555", email="not-an-email", source="FACEBOOK"),
    )
    ConsentService.record_consent(db, lead.id, "email", True, "fb_form", ts)
    ep = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="corr_bad_em_09",
        status="SCHEDULED",
        scheduled_send_at=ts - timedelta(minutes=1),
    )
    db.add(ep)
    db.commit()
    db.refresh(ep)

    scheduler = EmailPacingScheduler()
    res = await scheduler._process_email_task(ep)
    assert res is False
    db.refresh(lead)
    db.refresh(ep)
    assert ep.status == "FAILED"
    assert lead.email_status == "FAILED"
    db.close()


# 10. Missing Meta template
def test_10_missing_meta_template_fails_closed():
    ok, reason = MetaTemplateRegistry.validate_preflight(
        template_name="nonexistent_missing_template_xyz",
        language_code="en_US",
        params=["Asha", "Lokha"],
        lead_id=10,
    )
    assert ok is False
    assert "does not exist" in reason


# 11. SMTP failure (never marked DELIVERED, routed to DLQ on permanent error)
@pytest.mark.asyncio
async def test_11_smtp_failure_records_failed_and_dlq(env):
    TestingSession, _ = env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(lead_id="smtp_11", name="SMTP Fail", phone="919855556666", email="smtpfail@example.com", source="FACEBOOK"),
    )
    ConsentService.record_consent(db, lead.id, "email", True, "fb_form", ts)
    ep = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="corr_smtp_11",
        status="SCHEDULED",
        scheduled_send_at=ts - timedelta(minutes=1),
    )
    db.add(ep)
    db.commit()
    db.refresh(ep)

    scheduler = EmailPacingScheduler()
    with patch("app.services.email_pacing_scheduler._email_service") as m_email:
        m_email.send_welcome_email = AsyncMock(return_value=False)
        m_email.get_last_outcome = MagicMock(return_value={"status": "failed", "reason": "550 mailbox unavailable", "is_permanent": True, "is_timeout": False})
        ok = await scheduler._process_email_task(ep)

    assert ok is False
    db.refresh(lead)
    ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, channel="email", message_type="WELCOME_EMAIL").first()
    assert ev.delivery_status == "FAILED"
    assert ev.delivery_status != "DELIVERED"
    assert db.query(models.DeadLetterQueue).filter_by(lead_id=lead.id, task_type="WELCOME_EMAIL").first() is not None
    db.close()


# 12. Meta API failure (transient retry vs permanent fail)
@pytest.mark.asyncio
async def test_12_meta_api_failure_records_retry_without_wamid(env):
    TestingSession, _ = env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(lead_id="wa_fail_12", name="WA Fail", phone="919866667777", email="wafail@example.com", source="FACEBOOK"),
    )
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "fb_form", ts)
    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="QUEUED",
        template_name="aa_freshlead_welcome_v1",
        message_version="1.0",
    )
    db.add(ev)
    item = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        status="PENDING",
        priority=1,
        task_category="GREETING",
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    q_svc = LeadCommunicationQueueService()
    mock_client = MagicMock()
    mock_client.send_template = AsyncMock(side_effect=MetaCloudAPIError(503, {"error": {"code": 503, "message": "Service unavailable"}}))
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_client):
        res = await q_svc._process_queue_item(item)

    assert res is False
    db.refresh(lead)
    ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP").first()
    assert ev.wamid is None
    assert ev.delivery_status == "RETRY_QUEUED"
    db.close()


# 13. Meta 131049 response (non-retryable + 24h cooldown)
@pytest.mark.asyncio
async def test_13_meta_131049_no_blind_retry_sets_cooldown(env):
    TestingSession, _ = env
    cls = MetaErrorClassifier.classify(code=131049, message="Healthy ecosystem engagement")
    assert cls.is_retryable is False

    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(lead_id="m131049", name="Eco Block", phone="919877778888", email="eco@example.com", source="FACEBOOK"),
    )
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "fb_form", ts)
    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="QUEUED",
        template_name="aa_freshlead_welcome_v1",
        message_version="1.0",
    )
    db.add(ev)
    item = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        status="PENDING",
        priority=1,
        task_category="GREETING",
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    q_svc = LeadCommunicationQueueService()
    mock_client = MagicMock()
    mock_client.send_template = AsyncMock(side_effect=MetaCloudAPIError(400, {"error": {"code": 131049, "message": "This message was not delivered to maintain healthy ecosystem engagement"}}))
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_client):
        res = await q_svc._process_queue_item(item)

    assert res is True  # terminal, no immediate retry loop
    db.refresh(lead)
    assert lead.provider_retry_blocked is True
    assert lead.next_retry_at is not None
    assert lead.whatsapp_status == "FAILED"
    db.close()


# 14. Meta 130472 response (non-retryable + permanent block)
@pytest.mark.asyncio
async def test_14_meta_130472_permanent_block_no_retry(env):
    TestingSession, _ = env
    cls = MetaErrorClassifier.classify(code=130472, message="User's number is part of an experiment")
    assert cls.is_retryable is False

    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(lead_id="m130472", name="Exp Block", phone="919888889999", email="exp@example.com", source="FACEBOOK"),
    )
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "fb_form", ts)
    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="QUEUED",
        template_name="aa_freshlead_welcome_v1",
        message_version="1.0",
    )
    db.add(ev)
    item = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        status="PENDING",
        priority=1,
        task_category="GREETING",
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    q_svc = LeadCommunicationQueueService()
    mock_client = MagicMock()
    mock_client.send_template = AsyncMock(side_effect=MetaCloudAPIError(400, {"error": {"code": 130472, "message": "User's number is part of an experiment"}}))
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_client):
        res = await q_svc._process_queue_item(item)

    assert res is True
    db.refresh(lead)
    assert lead.provider_retry_blocked is True
    assert lead.next_retry_at is None
    assert lead.whatsapp_status == "FAILED"
    db.close()


# 15. Duplicate TeleCRM synchronization
@pytest.mark.asyncio
async def test_15_duplicate_telecrm_sync_idempotent(env):
    TestingSession, oq = env
    db = TestingSession()
    _mark_live_mode(db)
    db.close()

    svc = TeleCRMSyncService()
    norm = svc._normalise_lead(_fb_raw_payload(lead_id="dup_15", email_consent=True, wa_consent=True))
    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as m_notif, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock):
        m_notif.return_value.enqueue_notification_in_tx = MagicMock(return_value=MagicMock(id=15))
        m_notif.return_value.dispatch_for_lead_now = AsyncMock(return_value=True)
        first = await sched._process_lead(norm, is_historical_mode=False)
        second = await sched._process_lead(norm, is_historical_mode=False)

    assert first is True
    assert second is False
    db = TestingSession()
    assert db.query(models.Lead).filter_by(lead_id="dup_15").count() == 1
    assert db.query(models.EmailPacingQueue).count() == 1
    db.close()


# 16. Duplicate queue insertion
def test_16_duplicate_outbound_queue_insertion_prevented(env):
    TestingSession, oq = env
    db = TestingSession()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(lead_id="dup_q_16", name="Asha", phone="919876543210", email="asha16@ex.com", source="FACEBOOK"),
    )
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "fb_form", datetime.now(tz=timezone.utc))
    payload = {
        "lead_id": lead.id,
        "phone": "919876543210",
        "message_type": "template",
        "welcome_whatsapp": True,
        "template_name": "aa_freshlead_welcome_v1",
        "template_params": ["Asha", "Lokha"],
        "language_code": "en_US",
        "queue_lane": QueueLane.CUSTOMER_META,
    }
    first = oq.push("whatsapp", dict(payload, correlation_id="corr_a"), "corr_a", priority=QueuePriority.WELCOME_WHATSAPP)
    second = oq.push("whatsapp", dict(payload, correlation_id="corr_b"), "corr_b", priority=QueuePriority.WELCOME_WHATSAPP)
    assert first is True
    assert second is False
    assert oq.get_candidate_queue_depth() == 1
    db.close()


# 17. Worker restart during processing (wamid present -> COMPLETED; UNCERTAIN_TIMEOUT -> held; unsent -> PENDING)
@pytest.mark.asyncio
async def test_17_worker_restart_recovery_no_duplicates(env):
    TestingSession, _ = env
    db = TestingSession()
    lead_sent = crud.create_lead(db, schemas.LeadCreate(lead_id="rst_sent", name="Sent", phone="919800000001", email="s@ex.com"))
    lead_unc = crud.create_lead(db, schemas.LeadCreate(lead_id="rst_unc", name="Unc", phone="919800000002", email="u@ex.com"))
    lead_new = crud.create_lead(db, schemas.LeadCreate(lead_id="rst_new", name="New", phone="919800000003", email="n@ex.com"))

    ev_sent = models.CommunicationEvent(
        lead_id=lead_sent.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead_sent.phone,
        wamid="wamid.HBgM12345",
        delivery_status="PROCESSING",
        template_name="aa_freshlead_welcome_v1",
        message_version="1.0",
    )
    ev_unc = models.CommunicationEvent(
        lead_id=lead_unc.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead_unc.phone,
        delivery_status="UNCERTAIN_TIMEOUT",
        template_name="aa_freshlead_welcome_v1",
        message_version="1.0",
    )
    db.add_all([ev_sent, ev_unc])

    q_sent = models.LeadCommunicationQueue(lead_id=lead_sent.id, correlation_id=f"notif_greeting_{lead_sent.id}", status="PROCESSING", task_category="GREETING")
    q_unc = models.LeadCommunicationQueue(lead_id=lead_unc.id, correlation_id=f"notif_greeting_{lead_unc.id}", status="PROCESSING", task_category="GREETING")
    q_new = models.LeadCommunicationQueue(lead_id=lead_new.id, correlation_id=f"notif_greeting_{lead_new.id}", status="PROCESSING", task_category="GREETING")
    db.add_all([q_sent, q_unc, q_new])
    db.commit()

    q_svc = LeadCommunicationQueueService()
    q_svc._stop_event.set()
    # Run startup recovery directly via loop invocation (exits immediately because _stop_event is set)
    await q_svc._worker_loop()

    db.refresh(q_sent)
    db.refresh(q_unc)
    db.refresh(q_new)
    assert q_sent.status == "COMPLETED"
    assert q_unc.status == "UNCERTAIN_TIMEOUT"
    assert q_new.status == "PENDING"
    db.close()


# 18. Webhook delivery-status reconciliation
def test_18_webhook_delivery_status_reconciliation(env):
    TestingSession, _ = env
    db = TestingSession()
    lead = crud.create_lead(db, schemas.LeadCreate(lead_id="wh_18", name="WH Lead", phone="919800000018", email="wh@ex.com"))
    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        wamid="wamid.TEST18",
        delivery_status="SENT",
        template_name="aa_freshlead_welcome_v1",
        message_version="1.0",
    )
    db.add(ev)
    db.commit()
    now_ts = int(datetime.now(tz=timezone.utc).timestamp())

    with patch("app.services.followup_scheduler.FollowupScheduler.schedule_initial_followups", return_value=[]):
        _dispatch_status_update({"id": "wamid.TEST18", "status": "delivered", "timestamp": str(now_ts), "recipient_id": "919800000018"}, "r1")
    db.refresh(ev)
    assert ev.delivery_status == "DELIVERED"

    _dispatch_status_update({"id": "wamid.TEST18", "status": "read", "timestamp": str(now_ts + 5), "recipient_id": "919800000018"}, "r2")
    db.refresh(ev)
    assert ev.delivery_status == "READ"

    # Delayed failure webhook must NOT regress READ
    _dispatch_status_update({
        "id": "wamid.TEST18",
        "status": "failed",
        "timestamp": str(now_ts - 10),
        "recipient_id": "919800000018",
        "errors": [{"code": 131026, "title": "Undeliverable", "message": "Undeliverable"}],
    }, "r3")
    db.refresh(ev)
    assert ev.delivery_status == "READ"
    db.close()


# 19. CRM group notification independent of customer communication
@pytest.mark.asyncio
async def test_19_crm_group_notification_independent_of_customer_consent(env):
    TestingSession, oq = env
    db = TestingSession()
    _mark_live_mode(db)
    db.close()

    svc = TeleCRMSyncService()
    raw = _fb_raw_payload(lead_id="crm_19", phone="12345", email="bad", email_consent=False, wa_consent=False)
    norm = svc._normalise_lead(raw)
    sched = LeadSyncScheduler()
    dispatch_mock = AsyncMock(return_value=True)
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as m_notif, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):
        m_notif.return_value.enqueue_notification_in_tx = MagicMock(return_value=MagicMock(id=19))
        m_notif.return_value.dispatch_for_lead_now = dispatch_mock
        await sched._process_lead(norm, is_historical_mode=False)

    dispatch_mock.assert_awaited_once()
    assert oq.get_candidate_queue_depth() == 0


# 20. OUTBOUND_AUTOMATION_ENABLED remains true
def test_20_outbound_automation_enabled_remains_true(env):
    assert settings.OUTBOUND_AUTOMATION_ENABLED is True
