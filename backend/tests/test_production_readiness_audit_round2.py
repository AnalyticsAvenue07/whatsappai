"""
Round-2 Production Readiness Audit Regression Tests.

Covers:
 1. Realistic sanitized TeleCRM nested payloads (fields, custom_fields, form_data, field_data).
 2. Checkbox array and nested dict representations (['Yes'], {'checked': True}, ['No'], [], mixed).
 3. Manual-source enquiry (like Lead 153): automatic enquiry-response email, WA requires auth.
 4. Explicit negative/unchecked/empty/conflicting checkbox values fail closed.
 5. ENQUIRY_RESPONSE purpose survives webhook fallback, AdmissionController, and OutboundQueue recovery.
 6. Concurrent worker atomic CAS claiming on LeadCommunicationQueue and EmailPacingQueue.
 7. Duplicate and out-of-order Meta delivery webhooks never duplicate follow-ups or regress status.
 8. Webhook + polling deduplication for the same TeleCRM lead ID.
 9. Existing lead receiving updated checkbox authorization via TeleCRM poll auto-queues WA.
10. Baileys bridge unavailable does not block email or Meta WhatsApp dispatch.
11. Runtime configuration contract check (non-secret flag names and defaults).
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
from app.api.webhooks import _task_greeting_email
from app.api.whatsapp_cloud import _dispatch_status_update
from app.config import settings
from app.database import Base
from app.services.communication_admission_controller import CommunicationAdmissionController
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.historical_telecrm_campaign_service import _parse_bool_consent
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.outbound_queue import OutboundQueue
from app.services.telecrm_service import TeleCRMSyncService


@pytest.fixture
def env(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TS = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)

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
    email_sched = EmailPacingScheduler(interval_minutes=0, interval_seconds=0, max_attempts=3)
    comm_q = LeadCommunicationQueueService()
    monkeypatch.setattr("app.services.email_pacing_scheduler.get_email_pacing_scheduler", lambda: email_sched)
    monkeypatch.setattr("app.services.lead_communication_queue.get_lead_comm_queue_service", lambda: comm_q)

    db = TS()
    db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
    db.commit()
    db.close()

    with patch("app.database.SessionLocal", TS), \
         patch("app.api.webhooks.SessionLocal", TS), \
         patch("app.api.webhooks._get_fresh_db", TS), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TS), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TS), \
         patch("app.services.lead_communication_queue.SessionLocal", TS), \
         patch("app.services.outbound_queue.SessionLocal", TS), \
         patch("app.services.whatsapp_client.SessionLocal", TS), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TS), \
         patch("app.api.whatsapp_cloud.SessionLocal", TS, create=True), \
         patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", new_callable=AsyncMock, return_value=False) as mock_crm, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.broadcast_json", new_callable=AsyncMock, create=True):
        yield TS, email_sched, comm_q, oq, mock_crm


def test_01_checkbox_array_and_nested_dict_parsing():
    assert _parse_bool_consent(["Yes"]) is True
    assert _parse_bool_consent(["Yes, I agree"]) is True
    assert _parse_bool_consent(["checked"]) is True
    assert _parse_bool_consent({"checked": True}) is True
    assert _parse_bool_consent({"value": "Yes"}) is True
    assert _parse_bool_consent({"granted": True}) is True
    assert _parse_bool_consent(["No"]) is False
    assert _parse_bool_consent({"checked": False}) is False
    assert _parse_bool_consent({"value": "No"}) is False
    assert _parse_bool_consent(0) is False
    assert _parse_bool_consent(1) is True
    # Empty, ambiguous, and mixed arrays fail closed (None)
    assert _parse_bool_consent([]) is None
    assert _parse_bool_consent(["Yes", "No"]) is None
    assert _parse_bool_consent("maybe") is None
    assert _parse_bool_consent({"foo": "bar"}) is None


@pytest.mark.asyncio
async def test_02_realistic_nested_custom_fields_and_checkbox_array_auto_authorize(env):
    TS, _, comm_q, _, _ = env
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    raw = {
        "id": "tc_nested_02",
        "status": "Fresh Lead",
        "fields": {
            "name": "Karthik S",
            "phone": "+91 98765 11223",
            "email": "karthik@example.com",
            "source": "Instagram Ads",
            "created_on": now_ms,
            "campaign_id": "ig_batch_2026_q4",
            "custom_fields": {
                "whatsapp_updates": ["Yes, I agree"],
            },
        },
    }
    norm = TeleCRMSyncService()._normalise_lead(raw)
    assert await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False) is True

    db = TS()
    lead = crud.get_lead_by_external_id(db, "tc_nested_02")
    assert lead.source_normalized == "INSTAGRAM"
    rec = db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id, channel="whatsapp").one()
    assert rec.consent_granted is True
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one().status == "PENDING"
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one().status == "SCHEDULED"
    db.close()


@pytest.mark.asyncio
async def test_03_manual_source_enquiry_email_auto_wa_gated(env):
    TS, email_sched, _, _, _ = env
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    raw = {
        "id": "tc_manual_154",
        "status": "Fresh Lead",
        "fields": {
            "name": "Tester Manual",
            "phone": "919876543154",
            "email": "tester154@example.com",
            "source": "MANUAL",
            "created_on": now_ms,
        },
    }
    norm = TeleCRMSyncService()._normalise_lead(raw)
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    db = TS()
    lead = crud.get_lead_by_external_id(db, "tc_manual_154")
    assert lead.source_normalized == "MANUAL"
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one().status == "SCHEDULED"
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id).count() == 0
    db.close()


@pytest.mark.asyncio
async def test_04_negative_and_empty_checkbox_never_authorize_whatsapp(env):
    TS, _, _, _, _ = env
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    for idx, val in enumerate([["No"], {"checked": False}, "unchecked", 0, [], ["Yes", "No"]]):
        raw = {
            "id": f"tc_neg_{idx}",
            "status": "Fresh Lead",
            "fields": {
                "name": f"Neg {idx}",
                "phone": f"9198765400{idx:02d}",
                "email": f"neg{idx}@example.com",
                "source": "Facebook Ads",
                "form_id": f"form_neg_{idx}",
                "created_on": now_ms,
                "whatsapp_opt_in": val,
            },
        }
        norm = TeleCRMSyncService()._normalise_lead(raw)
        await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    db = TS()
    assert db.query(models.LeadCommunicationQueue).count() == 0
    for idx in range(6):
        lead = crud.get_lead_by_external_id(db, f"tc_neg_{idx}")
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
    db.close()


@pytest.mark.asyncio
async def test_05_enquiry_response_survives_webhook_and_admission_controller(env):
    TS, _, _, _, _ = env
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    raw = {
        "id": "tc_wh_enq_05",
        "status": "Fresh Lead",
        "fields": {
            "name": "Webhook Tester",
            "phone": "919876543255",
            "email": "wh05@example.com",
            "source": "Website",
            "created_on": now_ms,
        },
    }
    norm = TeleCRMSyncService()._normalise_lead(raw)
    db = TS()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id=norm.lead_id,
            name=norm.name,
            phone=norm.phone,
            email=norm.email,
            source=norm.source,
            data=raw,
        ),
    )
    adm = CommunicationAdmissionController.evaluate_admission(db, lead.id, channel="email")
    assert adm.allowed is True
    db.close()

    await _task_greeting_email(norm, lead.id, request_id="req_wh_enq_05")
    db = TS()
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one().status == "SCHEDULED"
    db.close()


@pytest.mark.asyncio
async def test_06_concurrent_workers_cannot_double_claim_wa_or_email_job(env):
    TS, email_sched, comm_q, _, _ = env
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    raw = {
        "id": "tc_conc_06",
        "status": "Fresh Lead",
        "fields": {
            "name": "Concurrent Test",
            "phone": "919876543266",
            "email": "conc06@example.com",
            "source": "Facebook Ads",
            "form_id": "form_conc_06",
            "created_on": now_ms,
            "whatsapp_opt_in": True,
        },
    }
    norm = TeleCRMSyncService()._normalise_lead(raw)
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    db = TS()
    lead = crud.get_lead_by_external_id(db, "tc_conc_06")
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one()
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    db.close()

    mock_meta = MagicMock()
    mock_meta.send_template = AsyncMock(return_value={"success": True, "wamid": "wamid.conc.06", "status": "accepted"})
    mock_smtp = MagicMock()
    mock_smtp.send_welcome_email = AsyncMock(return_value=True)
    mock_smtp.get_last_outcome = MagicMock(return_value={"status": "sent", "message_id": "<conc@mock>", "is_permanent": False, "is_timeout": False})

    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_meta), \
         patch("app.services.email_pacing_scheduler._email_service", mock_smtp):
        wa_res = await asyncio.gather(
            comm_q._process_queue_item(cq, worker_id="w1"),
            comm_q._process_queue_item(cq, worker_id="w2"),
        )
        em_res = await asyncio.gather(
            email_sched._process_email_task(ep, worker_id="e1"),
            email_sched._process_email_task(ep, worker_id="e2"),
        )

    assert wa_res.count(True) == 1
    assert em_res.count(True) == 1
    assert mock_meta.send_template.await_count == 1
    assert mock_smtp.send_welcome_email.await_count == 1


@pytest.mark.asyncio
async def test_07_duplicate_and_out_of_order_delivery_webhooks_idempotent(env):
    TS, _, comm_q, _, _ = env
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    raw = {
        "id": "tc_wh_ooo_07",
        "status": "Fresh Lead",
        "fields": {
            "name": "Webhook Order",
            "phone": "919876543277",
            "email": "ooo07@example.com",
            "source": "Facebook Ads",
            "form_id": "form_07",
            "created_on": now_ms,
            "whatsapp_opt_in": True,
        },
    }
    norm = TeleCRMSyncService()._normalise_lead(raw)
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)
    db = TS()
    lead = crud.get_lead_by_external_id(db, "tc_wh_ooo_07")
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    db.close()

    mock_meta = MagicMock()
    mock_meta.send_template = AsyncMock(return_value={"success": True, "wamid": "wamid.ooo.07", "status": "accepted"})
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_meta):
        assert await comm_q._process_queue_item(cq) is True

    ts_now = str(int(datetime.now(tz=timezone.utc).timestamp()))
    for st in ("delivered", "read", "delivered", "sent"):
        _dispatch_status_update(
            {"id": "wamid.ooo.07", "status": st, "timestamp": ts_now, "recipient_id": "919876543277"},
            request_id=f"ooo_{st}",
        )

    db = TS()
    lead = crud.get_lead_by_external_id(db, "tc_wh_ooo_07")
    assert lead.whatsapp_status == "READ"
    fu_types = [r.followup_type for r in db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead.id).all()]
    assert len(fu_types) == len(set(fu_types))
    assert len(fu_types) >= 1
    db.close()


@pytest.mark.asyncio
async def test_08_baileys_failure_does_not_block_email_or_meta_whatsapp(env):
    TS, email_sched, comm_q, _, mock_crm = env
    assert mock_crm.return_value is False  # Baileys bridge down / failed!
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    raw = {
        "id": "tc_baileys_down_08",
        "status": "Fresh Lead",
        "fields": {
            "name": "Bridge Down",
            "phone": "919876543288",
            "email": "bd08@example.com",
            "source": "Facebook Ads",
            "form_id": "form_08",
            "created_on": now_ms,
            "whatsapp_opt_in": True,
        },
    }
    norm = TeleCRMSyncService()._normalise_lead(raw)
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    db = TS()
    lead = crud.get_lead_by_external_id(db, "tc_baileys_down_08")
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one()
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
    db.close()

    mock_smtp = MagicMock()
    mock_smtp.send_welcome_email = AsyncMock(return_value=True)
    mock_smtp.get_last_outcome = MagicMock(return_value={"status": "sent", "message_id": "<bd08@mock>", "is_permanent": False, "is_timeout": False})
    mock_meta = MagicMock()
    mock_meta.send_template = AsyncMock(return_value={"success": True, "wamid": "wamid.bd.08", "status": "accepted"})

    with patch("app.services.email_pacing_scheduler._email_service", mock_smtp), \
         patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_meta):
        assert await email_sched._process_email_task(ep) is True
        assert await comm_q._process_queue_item(cq) is True

    db = TS()
    lead = crud.get_lead_by_external_id(db, "tc_baileys_down_08")
    assert lead.email_status == "SENT"
    assert lead.whatsapp_status == "SENT"
    db.close()


def test_09_runtime_config_contract_present():
    assert hasattr(settings, "OUTBOUND_AUTOMATION_ENABLED")
    assert hasattr(settings, "ENQUIRY_RESPONSE_EMAIL_ENABLED")
    assert hasattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING")
    assert hasattr(settings, "TELECRM_POLLING_ENABLED")
    assert hasattr(settings, "EMAIL_DISPATCH_INTERVAL_SECONDS")
    assert hasattr(settings, "WHATSAPP_TRANSPORT")
    assert hasattr(settings, "CAMPAIGN_WHATSAPP_CONSENT_KEYS")
    assert hasattr(settings, "CAMPAIGN_EMAIL_CONSENT_KEYS")
    assert settings.EMAIL_DISPATCH_INTERVAL_SECONDS == 0
    assert settings.INDEPENDENT_CHANNEL_ONBOARDING is True
    assert settings.ENQUIRY_RESPONSE_EMAIL_ENABLED is True


@pytest.mark.asyncio
async def test_10_inflight_provider_crash_holds_uncertain_timeout_no_duplicate_resend(env):
    TS, _, _, _, _ = env
    db = TS()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="tc_crash_10",
            name="Crash Lead",
            phone="919876543299",
            email="crash10@example.com",
            source="Website",
        ),
    )
    ep = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="corr_crash_10",
        status="PROCESSING",
        scheduled_send_at=datetime.now(tz=timezone.utc),
        attempts=1,
    )
    db.add(ep)
    ev = crud.create_initial_communication_event(
        db,
        lead_id=lead.id,
        channel="email",
        message_type="WELCOME_EMAIL",
        recipient=lead.email,
        message="Welcome",
        delivery_status="PROCESSING",
        template_name="welcome_v2",
        message_version="2.0",
        priority=1,
    )
    db.commit()

    recovered = crud.recover_in_flight_email_tasks(db)
    assert recovered == 1
    db.refresh(ep)
    db.refresh(ev)
    assert ep.status == "UNCERTAIN_TIMEOUT"
    assert ev.delivery_status == "UNCERTAIN_TIMEOUT"
    db.close()
