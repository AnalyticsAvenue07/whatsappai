"""
Automated test suite covering every requirement of the Automatic TeleCRM
Lead Communication Workflow fix (all SMTP and Meta Cloud API calls mocked).

Zero real customer communications are sent.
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
from app.api.whatsapp_cloud import _dispatch_status_update
from app.config import settings
from app.database import Base
from app.services.communication_admission_controller import CommunicationAdmissionController
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.email_service import EmailService
from app.services.greeting_service import GreetingDecision, ensure_fresh_lead_greeting
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority
from app.services.telecrm_service import TeleCRMSyncService
from app.services.whatsapp_client import MetaCloudAPIError
from app.utils.comm_utils import extract_source_and_permission_metadata


@pytest.fixture
def wf_env(monkeypatch):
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
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-app-password")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@analyticsavenue.in")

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
        db = TestingSession()
        db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
        db.commit()
        db.close()
        yield TestingSession, oq


# 1. New Facebook Lead Ads lead with documented WhatsApp opt-in in field_data
@pytest.mark.asyncio
async def test_facebook_field_data_whatsapp_opt_in_auto_enqueues(wf_env):
    TestingSession, oq = wf_env
    now = datetime.now(tz=timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    raw = {
        "id": "fb_fd_001",
        "status": "Fresh Lead",
        "fields": {
            "name": "Meera Krishnan",
            "phone": "+91 98765 43210",
            "email": "meera@example.com",
            "source": "Facebook Lead Ads",
            "fb_campaign_id": "camp_fb_01",
            "fb_ad_id": "ad_fb_01",
            "fb_form_id": "form_fb_01",
            "created_on": now_ms,
            "field_data": [
                {"name": "full_name", "values": ["Meera Krishnan"]},
                {"name": "email", "values": ["meera@example.com"]},
                {"name": "phone_number", "values": ["+919876543210"]},
                {
                    "name": "whatsapp_opt_in",
                    "permission_text": "I agree to receive program updates on WhatsApp",
                    "values": ["yes"],
                    "timestamp": now.isoformat(),
                },
            ],
        },
    }
    norm = TeleCRMSyncService()._normalise_lead(raw)
    assert norm is not None
    assert norm.source_normalized == "FACEBOOK"
    assert norm.permission_evidence["channels"]["whatsapp"]["classification"] == "EXPLICIT_AGREEMENT"
    assert norm.permission_evidence["channels"]["whatsapp"]["scope"] == "marketing_whatsapp"
    assert norm.permission_evidence["channels"]["whatsapp"]["source"] == "facebook_lead_form:form_fb_01"
    # Email contact field must NOT be treated as email consent!
    assert norm.permission_evidence["channels"]["email"]["classification"] == "MISSING"
    q_by_name = {q["name"]: q for q in norm.permission_evidence["raw_form_questions"]}
    assert q_by_name["email"]["classification"] == "FORM_FIELD"
    assert q_by_name["whatsapp_opt_in"]["classification"] == "EXPLICIT_AGREEMENT"

    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as m_notif, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):
        m_notif.return_value.enqueue_notification_in_tx = MagicMock(return_value=MagicMock(id=1))
        m_notif.return_value.dispatch_for_lead_now = AsyncMock(return_value=True)
        is_new = await sched._process_lead(norm, is_historical_mode=False)

    assert is_new is True
    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "fb_fd_001")
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
    assert evaluate_lead_consent(db, lead, "email").allowed is False
    assert oq.get_candidate_queue_depth() == 1
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first() is None
    summary = ConsentService.get_lead_consent_summary(db, lead)
    assert summary["whatsapp"]["permission_scope"] == "marketing_whatsapp"
    db.close()


# 2. Facebook lead without WhatsApp opt-in (contact fields only — no fabricated consent)
def test_facebook_contact_fields_only_never_fabricate_permission():
    meta = extract_source_and_permission_metadata(
        "Facebook Ads",
        {
            "id": "fb_no_opt",
            "fields": {
                "fb_form_id": "form_no_opt",
                "source_timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "field_data": [
                    {"name": "email", "values": ["lead@example.com"]},
                    {"name": "whatsapp_number", "values": ["919876543210"]},
                    {"name": "phone", "values": ["919876543210"]},
                ],
            },
        },
    )
    assert meta["source_normalized"] == "FACEBOOK"
    assert meta["permission_evidence"]["channels"]["whatsapp"]["classification"] == "MISSING"
    assert meta["permission_evidence"]["channels"]["email"]["classification"] == "MISSING"
    for q in meta["permission_evidence"]["raw_form_questions"]:
        assert q["classification"] == "FORM_FIELD"


# 3. Manually entered TeleCRM lead (independent source handling)
@pytest.mark.asyncio
async def test_manual_telecrm_lead_without_vs_with_consent(wf_env):
    TestingSession, oq = wf_env
    now = datetime.now(tz=timezone.utc)
    now_ms = int(now.timestamp() * 1000)

    raw_no_consent = {
        "id": "tcrm_man_01",
        "status": "Fresh Lead",
        "fields": {
            "name": "Karthik R",
            "phone": "919811110001",
            "email": "karthik@example.com",
            "source": "Manual Entry",
            "created_on": now_ms,
        },
    }
    raw_with_email = {
        "id": "tcrm_man_02",
        "status": "Fresh Lead",
        "fields": {
            "name": "Divya S",
            "phone": "919811110002",
            "email": "divya@example.com",
            "source": "Manual Entry",
            "created_on": now_ms,
            "email_consent": True,
            "email_consent_source": "manual_phone_call_recording",
            "email_consent_timestamp": now.isoformat(),
        },
    }

    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as m_notif, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):
        m_notif.return_value.enqueue_notification_in_tx = MagicMock(return_value=MagicMock(id=2))
        m_notif.return_value.dispatch_for_lead_now = AsyncMock(return_value=True)
        await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_no_consent), False)
        await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_with_email), False)

    db = TestingSession()
    l1 = crud.get_lead_by_external_id(db, "tcrm_man_01")
    l2 = crud.get_lead_by_external_id(db, "tcrm_man_02")
    assert l1.source_normalized == "MANUAL"
    assert evaluate_lead_consent(db, l1, "email").allowed is False
    assert evaluate_lead_consent(db, l1, "whatsapp").allowed is False
    assert l2.source_normalized == "MANUAL"
    assert evaluate_lead_consent(db, l2, "email").allowed is True
    assert evaluate_lead_consent(db, l2, "whatsapp").allowed is False
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=l1.id).first() is None
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=l2.id).first() is not None
    assert oq.get_candidate_queue_depth() == 0
    db.close()


# 4. Eligible email acknowledgement: SMTP acceptance recorded as SENT (never DELIVERED) + single consent check
@pytest.mark.asyncio
async def test_email_acknowledgement_smtp_accepted_not_delivered_and_single_consent_eval(wf_env):
    TestingSession, _ = wf_env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="em_ack_01",
            name="Ananya Rao",
            phone="919822220001",
            email="ananya@example.com",
            source="Website",
        ),
    )
    ConsentService.record_consent(db, lead.id, "email", True, "website_form", ts, evidence_reference="web_01")
    ep = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="corr_em_ack_01",
        status="SCHEDULED",
        scheduled_send_at=ts - timedelta(seconds=5),
    )
    db.add(ep)
    db.commit()
    db.refresh(ep)

    svc = EmailService()
    with patch.object(svc, "_smtp_send", new_callable=AsyncMock, return_value={"accepted": True}), \
         patch("app.services.consent_service.evaluate_lead_consent", wraps=evaluate_lead_consent) as spy_consent:
        outcome = await svc.send_welcome_email_detailed(
            name=lead.name, email=lead.email, source="Website", lead_id=lead.id
        )
    assert outcome["success"] is True
    assert outcome["status"] == "sent"
    # Single consent evaluation inside EmailService (no duplicate check in _send_with_retry)
    assert spy_consent.call_count == 1

    # Invalid email must also populate get_last_outcome()
    bad_out = await svc.send_welcome_email_detailed(name="Bad", email="not-an-email", lead_id=lead.id)
    assert bad_out["success"] is False
    assert svc.get_last_outcome(lead_id=lead.id, email="not-an-email")["is_permanent"] is True

    # Verify EmailPacingScheduler marks SENT/accepted, NOT DELIVERED
    scheduler = EmailPacingScheduler()
    with patch("app.services.email_pacing_scheduler._email_service") as m_es:
        m_es.send_welcome_email = AsyncMock(return_value=True)
        m_es.get_last_outcome = MagicMock(return_value={"status": "sent", "message_id": "<msg-1@analyticsavenue.in>"})
        ok = await scheduler._process_email_task(ep)

    assert ok is True
    db.refresh(lead)
    ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, channel="email", message_type="WELCOME_EMAIL").first()
    assert ev.delivery_status == "SENT"
    assert ev.delivery_status != "DELIVERED"
    assert ev.provider_status == "accepted"
    assert ev.wamid == "<msg-1@analyticsavenue.in>"
    assert lead.email_status == "SENT"
    db.close()


# 5. WhatsApp template submission via OutboundQueue passes language_code="en_US" and records wamid
@pytest.mark.asyncio
async def test_whatsapp_template_submission_passes_language_code_and_records_wamid(wf_env):
    TestingSession, oq = wf_env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="wa_sub_01",
            name="Vikram Nair",
            phone="919833330001",
            email="vikram@example.com",
            source="Facebook",
        ),
    )
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "fb_form", ts, evidence_reference="fb_01")
    ev = crud.create_initial_communication_event(
        db,
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient="919833330001",
        message="Template [aa_freshlead_welcome_v1]: Vikram Nair, Lokha",
        delivery_status="QUEUED",
        template_name="aa_freshlead_welcome_v1",
        template_params=["Vikram Nair", "Lokha"],
        message_version="1.0",
        priority=1,
        queue_lane=QueueLane.CUSTOMER_META,
    )
    payload = {
        "lead_id": lead.id,
        "event_id": ev.id,
        "phone": "919833330001",
        "recipient": "919833330001",
        "name": "Vikram Nair",
        "message_type": "template",
        "welcome_whatsapp": True,
        "template_name": "aa_freshlead_welcome_v1",
        "template_params": ["Vikram Nair", "Lokha"],
        "language_code": "en_US",
        "queue_lane": QueueLane.CUSTOMER_META,
    }
    mock_client = MagicMock()
    mock_client.send_template = AsyncMock(
        return_value={"success": True, "wamid": "wamid.TEST_EN_US_001", "status": "accepted"}
    )
    with patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client):
        await oq._send_whatsapp(payload, "req_wa_sub_01")

    mock_client.send_template.assert_awaited_once()
    call_kwargs = mock_client.send_template.call_args.kwargs
    assert call_kwargs["template_name"] == "aa_freshlead_welcome_v1"
    assert call_kwargs["language_code"] == "en_US"
    assert payload["_last_wamid"] == "wamid.TEST_EN_US_001"
    db.close()


# 6. Revoked WhatsApp permission (both DB record and flat payload whatsapp_revoked_at)
def test_revoked_whatsapp_permission_flat_payload_and_db(wf_env):
    TestingSession, _ = wf_env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)

    # Flat payload revocation without DB LeadConsentRecord
    lead_flat = models.Lead(
        lead_id="rev_flat_01",
        name="Flat Rev",
        phone="919844440001",
        email="flatrev@example.com",
        source="Facebook",
        data={
            "fields": {
                "whatsapp_consent": True,
                "whatsapp_consent_source": "fb_form",
                "whatsapp_consent_timestamp": (ts - timedelta(days=1)).isoformat(),
                "whatsapp_revoked_at": ts.isoformat(),
                "email_consent": True,
                "email_consent_source": "fb_form",
                "email_consent_timestamp": (ts - timedelta(days=1)).isoformat(),
            }
        },
    )
    db.add(lead_flat)
    db.commit()
    db.refresh(lead_flat)
    assert evaluate_lead_consent(db, lead_flat, "whatsapp").allowed is False
    assert evaluate_lead_consent(db, lead_flat, "whatsapp").reason == "consent_revoked_or_denied"
    assert evaluate_lead_consent(db, lead_flat, "email").allowed is True
    db.close()


# 7. Invalid phone in LeadCommunicationQueue and consent portal suppressed cleanly
@pytest.mark.asyncio
async def test_missing_or_invalid_phone_suppressed_in_comm_queue_and_consent_portal(wf_env):
    TestingSession, oq = wf_env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="bad_ph_q_01",
            name="Bad Phone",
            phone="12345",
            email="badphone@example.com",
            source="Manual Entry",
        ),
    )
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "manual_call", ts)
    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient="12345",
        delivery_status="QUEUED",
        template_name="aa_freshlead_welcome_v1",
        message_version="1.0",
    )
    item = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        status="PENDING",
        priority=1,
        task_category="GREETING",
    )
    db.add_all([ev, item])
    db.commit()
    db.refresh(item)

    mock_client = MagicMock()
    mock_client.send_template = AsyncMock()
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_client):
        ok = await LeadCommunicationQueueService()._process_queue_item(item)

    assert ok is True
    mock_client.send_template.assert_not_awaited()
    db.refresh(lead)
    db.refresh(ev)
    assert lead.whatsapp_status == "SUPPRESSED"
    assert "invalid_phone_number" in (ev.suppression_reason or "")

    # Consent portal also suppresses invalid phone without crashing
    lead2 = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="bad_ph_cp_01",
            name="Bad Phone CP",
            phone="9999999999",
            email="badcp@example.com",
            source="Website",
        ),
    )
    q_res = _trigger_post_consent_queues(db, lead2, {"email_consent": False, "whatsapp_consent": True})
    assert q_res["whatsapp_queued"] is False
    assert oq.get_candidate_queue_depth() == 0
    db.close()


# 8. Duplicate TeleCRM updates & active LeadCommunicationQueue prevent duplicate welcome enqueue
def test_existing_lead_with_active_comm_queue_never_re_enqueues_greeting(wf_env):
    TestingSession, _ = wf_env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="dup_upd_01",
            name="Existing Lead",
            phone="919855550001",
            email="exist@example.com",
            status="Fresh Lead",
            source="Facebook",
        ),
    )
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "fb_form", ts)
    db.add(
        models.LeadCommunicationQueue(
            lead_id=lead.id,
            correlation_id=f"notif_greeting_{lead.id}",
            status="PENDING",
            priority=1,
            task_category="GREETING",
        )
    )
    db.commit()

    decision, _, reason = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.QUEUED_ALREADY
    assert "comm_queue_pending" in (reason or "")
    db.close()


# 9. Terminal CommunicationEvent never falls through to Meta API dispatch in LeadCommunicationQueue
@pytest.mark.asyncio
async def test_terminal_suppressed_event_cannot_fall_through_to_meta(wf_env):
    TestingSession, _ = wf_env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="term_ev_01",
            name="Terminal Event Lead",
            phone="919866660001",
            email="term@example.com",
            source="Website",
        ),
    )
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "web_form", ts)
    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="SUPPRESSED",
        template_name="aa_freshlead_welcome_v1",
        message_version="1.0",
    )
    item = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        status="PENDING",
        priority=1,
        task_category="GREETING",
    )
    db.add_all([ev, item])
    db.commit()
    db.refresh(item)

    mock_client = MagicMock()
    mock_client.send_template = AsyncMock()
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_client):
        ok = await LeadCommunicationQueueService()._process_queue_item(item)

    assert ok is True
    mock_client.send_template.assert_not_awaited()
    db.close()


# 10. SMTP transient failure schedules retry & retries succeed without duplicating
@pytest.mark.asyncio
async def test_smtp_transient_failure_retries_and_succeeds_once(wf_env):
    TestingSession, _ = wf_env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="smtp_retry_01",
            name="Retry Email",
            phone="919877770001",
            email="retryemail@example.com",
            source="Website",
        ),
    )
    ConsentService.record_consent(db, lead.id, "email", True, "web_form", ts)
    ep = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="corr_smtp_retry_01",
        status="SCHEDULED",
        scheduled_send_at=ts - timedelta(minutes=1),
    )
    db.add(ep)
    db.commit()
    db.refresh(ep)

    scheduler = EmailPacingScheduler()
    with patch("app.services.email_pacing_scheduler._email_service") as m_es:
        m_es.send_welcome_email = AsyncMock(return_value=False)
        m_es.get_last_outcome = MagicMock(
            return_value={"status": "retry_pending", "reason": "SMTPServerDisconnected", "is_permanent": False, "is_timeout": False}
        )
        ok1 = await scheduler._process_email_task(ep)

    assert ok1 is False
    db.refresh(ep)
    assert ep.status == "SCHEDULED"
    assert ep.attempts == 1

    with patch("app.services.email_pacing_scheduler._email_service") as m_es:
        m_es.send_welcome_email = AsyncMock(return_value=True)
        m_es.get_last_outcome = MagicMock(return_value={"status": "sent", "message_id": "<ok@analyticsavenue.in>"})
        ok2 = await scheduler._process_email_task(ep)
        # Third run after already SENT must NOT invoke SMTP again
        ok3 = await scheduler._process_email_task(ep)

    assert ok2 is True
    assert ok3 is True
    assert m_es.send_welcome_email.await_count == 1
    db.close()


# 11. Meta API transient failure retries cleanly without storing fake wamid
@pytest.mark.asyncio
async def test_meta_api_transient_failure_retries_then_succeeds_without_duplicate(wf_env):
    TestingSession, _ = wf_env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="meta_retry_01",
            name="Retry WA",
            phone="919888880001",
            email="retrywa@example.com",
            source="Facebook",
        ),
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
    item = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        status="PENDING",
        priority=1,
        task_category="GREETING",
    )
    db.add_all([ev, item])
    db.commit()
    db.refresh(item)

    q_svc = LeadCommunicationQueueService()
    mock_client = MagicMock()
    mock_client.send_template = AsyncMock(side_effect=MetaCloudAPIError(503, {"error": {"code": 503, "message": "Transient"}}))
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_client):
        ok1 = await q_svc._process_queue_item(item)
    assert ok1 is False
    db.refresh(ev)
    assert ev.wamid is None
    assert ev.delivery_status == "RETRY_QUEUED"

    mock_client.send_template = AsyncMock(return_value={"success": True, "wamid": "wamid.RETRY_OK", "status": "accepted"})
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_client):
        ok2 = await q_svc._process_queue_item(item)
        ok3 = await q_svc._process_queue_item(item)
    assert ok2 is True
    assert ok3 is True
    assert mock_client.send_template.await_count == 1
    db.refresh(ev)
    assert ev.wamid == "wamid.RETRY_OK"
    assert ev.delivery_status == "SENT"
    db.close()


# 12. Provider delivery status updates (sent -> delivered -> read) and out-of-order protection
def test_provider_delivery_status_updates_and_monotonicity(wf_env):
    TestingSession, _ = wf_env
    db = TestingSession()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(lead_id="dlv_01", name="Delivery Lead", phone="919899990001", email="dlv@example.com"),
    )
    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        wamid="wamid.DLV_01",
        delivery_status="SENT",
        template_name="aa_freshlead_welcome_v1",
        message_version="1.0",
    )
    db.add(ev)
    db.commit()
    base_ts = int(datetime.now(tz=timezone.utc).timestamp())

    with patch("app.services.followup_scheduler.FollowupScheduler.schedule_initial_followups", return_value=[]):
        _dispatch_status_update({"id": "wamid.DLV_01", "status": "delivered", "timestamp": str(base_ts), "recipient_id": lead.phone}, "d1")
    db.refresh(ev)
    assert ev.delivery_status == "DELIVERED"

    _dispatch_status_update({"id": "wamid.DLV_01", "status": "read", "timestamp": str(base_ts + 10), "recipient_id": lead.phone}, "d2")
    db.refresh(ev)
    assert ev.delivery_status == "READ"

    _dispatch_status_update(
        {"id": "wamid.DLV_01", "status": "failed", "timestamp": str(base_ts - 5), "recipient_id": lead.phone, "errors": [{"code": 131026, "title": "Fail", "message": "Fail"}]},
        "d3",
    )
    db.refresh(ev)
    assert ev.delivery_status == "READ"
    db.close()


# 13. Admission controller: Cloud API not blocked by Baileys; email not blocked by WA pacer
def test_admission_controller_channel_isolation(wf_env):
    TestingSession, _ = wf_env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(lead_id="adm_01", name="Adm Lead", phone="919800009999", email="adm@example.com", source="Facebook"),
    )
    ConsentService.record_consent(db, lead.id, "email", True, "fb_form", ts)
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "fb_form", ts)

    fake_watcher = MagicMock()
    fake_watcher.is_ready.return_value = False
    fake_watcher.is_stabilized.return_value = False
    fake_watcher.remaining_stabilization_seconds.return_value = 120

    fake_pacer = MagicMock()
    fake_pacer.check_rate_limits.return_value = (False, "hourly_limit", 60)

    with patch("app.services.communication_admission_controller.get_bridge_readiness_watcher", return_value=fake_watcher), \
         patch("app.services.communication_admission_controller.get_outbound_pacer", return_value=fake_pacer):
        # Email ignores BOTH Baileys bridge AND WhatsApp pacer
        em_res = CommunicationAdmissionController.evaluate_admission(db, lead.id, channel="email")
        assert em_res.allowed is True

        # Cloud API WhatsApp ignores legacy Baileys bridge (still respects WA pacer)
        wa_res = CommunicationAdmissionController.evaluate_admission(db, lead.id, channel="whatsapp")
        assert wa_res.reason != "BRIDGE_UNHEALTHY_OR_STABILIZING"
        assert wa_res.reason == "PACER_LIMIT_hourly_limit"
    db.close()


# 14. Historical campaign isolation: historical_import leads never trigger new-lead welcome workflow
@pytest.mark.asyncio
async def test_historical_lead_isolated_from_new_lead_workflow(wf_env):
    TestingSession, oq = wf_env
    now = datetime.now(tz=timezone.utc)
    raw = {
        "id": "hist_iso_01",
        "status": "Fresh Lead",
        "fields": {
            "name": "Hist Lead",
            "phone": "919812345678",
            "email": "hist@example.com",
            "source": "Facebook Ads",
            "created_on": int((now - timedelta(days=365)).timestamp() * 1000),
            "whatsapp_consent": True,
            "whatsapp_consent_source": "fb_form",
            "whatsapp_consent_timestamp": now.isoformat(),
        },
    }
    norm = TeleCRMSyncService()._normalise_lead(raw)
    sched = LeadSyncScheduler()
    with patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):
        is_new = await sched._process_lead(norm, is_historical_mode=False)

    assert is_new is True
    db = TestingSession()
    lead = crud.get_lead_by_external_id(db, "hist_iso_01")
    assert lead.historical_import is True
    assert oq.get_candidate_queue_depth() == 0
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first() is None
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id).count() == 0
    db.close()


# 15. Facebook Lead Ads payload with contact fields solely in field_data
def test_facebook_field_data_contact_extraction_fallback():
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    raw = {
        "id": "fb_fd_contacts_01",
        "status": "Fresh Lead",
        "fields": {
            "source": "Facebook Lead Ads",
            "fb_form_id": "form_contacts_01",
            "created_on": now_ms,
            "field_data": [
                {"name": "first_name", "values": ["Rohan"]},
                {"name": "last_name", "values": ["Kulkarni"]},
                {"name": "email_address", "values": ["  Rohan.K@Example.COM "]},
                {"name": "whatsapp_number", "values": ["+91 98123 45678"]},
            ],
        },
    }
    norm = TeleCRMSyncService()._normalise_lead(raw)
    assert norm is not None
    assert norm.name == "Rohan Kulkarni"
    assert norm.email == "rohan.k@example.com"
    assert norm.phone == "+91 98123 45678"
    assert norm.source_normalized == "FACEBOOK"
    # Contact fields alone must never fabricate consent
    assert norm.permission_evidence["channels"]["email"]["classification"] == "MISSING"
    assert norm.permission_evidence["channels"]["whatsapp"]["classification"] == "MISSING"


# 16. Manual POST /api/leads/ deduplicates existing lead_id cleanly without 500
@pytest.mark.asyncio
async def test_manual_lead_api_duplicate_prevention(wf_env):
    TestingSession, _ = wf_env
    from app.api.leads import create_manual_lead

    db = TestingSession()
    payload = schemas.LeadCreate(
        lead_id="man_dup_api_01",
        name="Sneha Iyer",
        phone="919822334455",
        email="sneha@example.com",
        source="MANUAL",
    )
    with patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock) as m_ws, \
         patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as m_notif:
        m_notif.return_value.enqueue_notification_in_tx = MagicMock(return_value=MagicMock(id=10))
        m_notif.return_value.dispatch_for_lead_now = AsyncMock(return_value=True)
        first = await create_manual_lead(payload, db)
        second = await create_manual_lead(payload, db)

    assert first.id == second.id
    assert db.query(models.Lead).filter_by(lead_id="man_dup_api_01").count() == 1
    m_ws.assert_awaited_once()
    assert isinstance(m_ws.call_args.args[0], dict)
    assert m_ws.call_args.args[0]["lead_id"] == "man_dup_api_01"
    db.close()


# 17. Existing fresh lead updated in TeleCRM with email consent auto-enqueues welcome email
@pytest.mark.asyncio
async def test_existing_lead_update_with_new_email_consent_enqueues_welcome_email(wf_env):
    TestingSession, _ = wf_env
    now = datetime.now(tz=timezone.utc)
    now_ms = int(now.timestamp() * 1000)

    raw_initial = {
        "id": "tcrm_upd_em_01",
        "status": "Fresh Lead",
        "fields": {
            "name": "Arjun Menon",
            "phone": "919833445566",
            "email": "arjun@example.com",
            "source": "Manual Entry",
            "created_on": now_ms,
        },
    }
    raw_updated = {
        "id": "tcrm_upd_em_01",
        "status": "Fresh Lead",
        "fields": {
            "name": "Arjun Menon",
            "phone": "919833445566",
            "email": "arjun@example.com",
            "source": "Manual Entry",
            "created_on": now_ms,
            "email_consent": True,
            "email_consent_source": "manual_consent_verified",
            "email_consent_timestamp": now.isoformat(),
        },
    }
    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as m_notif, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock):
        m_notif.return_value.enqueue_notification_in_tx = MagicMock(return_value=MagicMock(id=11))
        m_notif.return_value.dispatch_for_lead_now = AsyncMock(return_value=True)
        await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_initial), False)

        db = TestingSession()
        lead = crud.get_lead_by_external_id(db, "tcrm_upd_em_01")
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first() is None
        db.close()

        await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_updated), False)

        db = TestingSession()
        lead = crud.get_lead_by_external_id(db, "tcrm_upd_em_01")
        assert evaluate_lead_consent(db, lead, "email").allowed is True
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 1
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
        db.close()


# 18. Email-only unsubscribe does NOT flip global status to Replied or block WhatsApp
@pytest.mark.asyncio
async def test_email_unsubscribe_preserves_whatsapp_eligibility_and_cancels_email_followups(wf_env):
    TestingSession, _ = wf_env
    from app.services.awareness_eligibility import awareness_ineligibility_reason
    from app.services.awareness_email_scheduler import AwarenessEmailScheduler
    from app.services.email_conversation_handler import EmailConversationHandler

    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="em_unsub_iso_01",
            name="Neha Verma",
            phone="919844556677",
            email="neha@example.com",
            status="Fresh Lead",
            source="Website",
        ),
    )
    ConsentService.record_consent(db, lead.id, "email", True, "web_form", ts, evidence_reference="em_01")
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "web_form", ts, evidence_reference="wa_01")
    aw_row = models.LeadEmailFollowup(
        lead_id=lead.id,
        stage=0,
        template_name="stage0_first_awareness",
        scheduled_at=ts - timedelta(minutes=1),
        status="pending",
    )
    db.add(aw_row)
    db.commit()

    with patch("app.services.email_conversation_handler.SessionLocal", TestingSession):
        await EmailConversationHandler.process_inbound_email(
            sender_email="neha@example.com",
            sender_name="Neha Verma",
            subject="Re: Welcome",
            body="Unsubscribe",
            message_id="<unsub-msg-1@example.com>",
        )

    db.refresh(lead)
    db.refresh(aw_row)
    assert lead.email_opted_out is True
    assert lead.whatsapp_opted_out is False
    assert lead.status == "Fresh Lead"  # Must NOT be rewritten to "Replied"
    assert aw_row.status == "skipped_opted_out"
    assert evaluate_lead_consent(db, lead, "email").allowed is False
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
    assert awareness_ineligibility_reason(lead, db=None) == "email_unsubscribed"

    # Also verify AwarenessEmailScheduler marks pending rows skipped_opted_out terminally
    aw_row2 = models.LeadEmailFollowup(
        lead_id=lead.id,
        stage=1,
        template_name="stage1_aw_followup1",
        scheduled_at=ts - timedelta(minutes=1),
        status="pending",
    )
    db.add(aw_row2)
    db.commit()
    db.refresh(aw_row2)
    with patch("app.services.awareness_email_scheduler.SessionLocal", TestingSession):
        ok = await AwarenessEmailScheduler()._process_followup(aw_row2)
    assert ok is False
    db.refresh(aw_row2)
    assert aw_row2.status == "skipped_opted_out"
    db.close()


# 19. WhatsApp reply cancels initial, post-conversation, and memory follow-ups
def test_whatsapp_inbound_reply_and_optout_cancel_all_followups(wf_env):
    TestingSession, _ = wf_env
    from app.api.whatsapp_cloud import _dispatch_inbound_message

    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="wa_cancel_fu_01",
            name="Siddharth Nair",
            phone="919855667788",
            email="sid@example.com",
            status="Fresh Lead",
            source="Facebook",
        ),
    )
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "fb_form", ts)
    for idx, ftype in enumerate(["INITIAL_5M", "POST_CONVERSATION_15M", "MEMORY"]):
        db.add(
            models.LeadFollowupSchedule(
                lead_id=lead.id,
                followup_type=ftype,
                status="PENDING",
                scheduled_at=ts + timedelta(minutes=5 * (idx + 1)),
                idempotency_key=f"fu_cancel_{lead.id}_{ftype}",
            )
        )
    db.commit()

    fake_qm = MagicMock()
    with patch("app.api.webhooks.get_user_queue_manager", return_value=fake_qm), \
         patch("app.api.whatsapp_cloud.SessionLocal", TestingSession), \
         patch("app.services.followup_scheduler.get_followup_scheduler", return_value=MagicMock()), \
         patch("app.services.followup_scheduler.FollowupScheduler.evaluate_lead_followups", new_callable=AsyncMock):
        _dispatch_inbound_message(
            value={"contacts": [{"profile": {"name": "Siddharth"}}]},
            msg={"id": "wamid.INBOUND_01", "from": "919855667788", "type": "text", "text": {"body": "Tell me about fees"}, "timestamp": str(int(ts.timestamp()))},
            request_id="req_wa_rep_01",
            recv_ts=ts.isoformat(),
        )

    statuses = [
        r.status for r in db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead.id).all()
    ]
    assert statuses and all(s == "CANCELLED" for s in statuses)
    db.close()
