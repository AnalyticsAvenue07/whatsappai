"""
Regression tests verifying fully automated, permission-verified lead onboarding
without manual admin approval and without premature COMPLETED workflow states.

Covers:
  1. Manual TeleCRM lead with missing permission evidence -> SUPPRESSED, NOT COMPLETED.
  2. Manual TeleCRM lead with valid email + WhatsApp permission -> auto-queued, NOT COMPLETED.
  3. Facebook Lead Ads lead (via field_data + fb_form_id) with WhatsApp-only permission
     -> advances to WELCOME_WHATSAPP_SCHEDULED (never locked at COMPLETED by notification send).
  4. Facebook Lead Ads webhook carrying top-level Email Opt-In / WhatsApp Opt-In / meta fields.
  5. Duplicate leads (manual phone/email dedup & repeated TeleCRM sync) -> no duplicates queued.
  6. Channel-only opt-out & missing-consent queue-time suppression -> never marks whole lead COMPLETED.
  7. Global opt-out -> marks COMPLETED and blocks both channels.
  8. Separate email & WhatsApp statuses, provider message IDs, timestamps, delivery/read confirmation,
     and GET /api/leads/{id}/workflow-status reporting.
  9. Permission added later via POST /api/leads/{id}/permissions advances workflow_stage properly.
 10. Historical lead isolation -> never modified or queued.

Zero real emails or WhatsApp messages are sent; SMTP, Meta Cloud API, and Baileys are mocked.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.api import leads as leads_api
from app.api import webhooks as webhooks_api
from app.api.whatsapp_cloud import _dispatch_status_update
from app.config import settings
from app.database import Base, get_db
from app.services.baileys_client import BaileysResult
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_notification_scheduler import LeadNotificationScheduler
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage
from app.services.outbound_queue import OutboundQueue
from app.services.telecrm_service import TeleCRMSyncService


def _now_iso(offset_minutes: int = 0) -> str:
    return (datetime.now(tz=timezone.utc) + timedelta(minutes=offset_minutes)).isoformat()


def _valid_perm(channel: str, *, source: str = "telecrm_lead_form", ev_ref: str = "ev-001", ts: str | None = None):
    return {
        "selection": "Yes, I agree",
        "permission_text": f"I agree to receive {channel} updates from Analytics Avenue.",
        "source": source,
        "timestamp": ts or _now_iso(-2),
        "scope": f"marketing_{channel}",
        "evidence_ref": ev_ref,
        "recorded_by": "telecrm_intake",
    }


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
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True)
    monkeypatch.setattr(settings, "TELECRM_POLLING_ENABLED", True)
    monkeypatch.setattr(settings, "TELECRM_ENABLED", True)
    monkeypatch.setattr(settings, "TELECRM_WEBHOOK_SECRET", "regression-secret")
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "cloud_api")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.mock.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-password")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "CRM_TESTING_GROUP_NAME", "Crm Testing")
    monkeypatch.setattr(settings, "CRM_NEW_LEAD_GROUP", "Crm Testing")

    oq = OutboundQueue()
    monkeypatch.setattr("app.services.outbound_queue.get_outbound_queue", lambda: oq)
    monkeypatch.setattr("app.services.greeting_service.get_outbound_queue", lambda: oq)

    app = FastAPI()
    app.include_router(leads_api.router, prefix="/api")
    app.include_router(webhooks_api.router, prefix="/api")

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    db = TestingSession()
    db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
    db.commit()
    db.close()

    baileys_mock = MagicMock()
    baileys_mock.send_group_notification = AsyncMock(
        return_value=BaileysResult(success=True, message_id="baileys.reg.001")
    )

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.api.webhooks.SessionLocal", TestingSession), \
         patch("app.api.whatsapp_cloud.SessionLocal", TestingSession), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.services.greeting_service.SessionLocal", TestingSession), \
         patch("app.services.baileys_client.get_baileys_client", return_value=baileys_mock), \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock):
        yield app, TestingSession, oq, baileys_mock


@pytest.mark.asyncio
async def test_manual_lead_missing_permission_not_marked_completed_after_crm_notif(env):
    """Real bug fix check: internal CRM notif succeeding must NOT mark lead COMPLETED when welcome messages are suppressed."""
    app, TestingSession, oq, baileys_mock = env
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.post("/api/leads/", json={
            "lead_id": "reg_manual_missing_01",
            "name": "Missing Consent Manual",
            "phone": "+919876541001",
            "email": "missingconsent@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
        })
        assert resp.status_code == 200
        lead_id = resp.json()["id"]

        wf = (await client.get(f"/api/leads/{lead_id}/workflow-status")).json()

    assert baileys_mock.send_group_notification.await_count == 1
    assert oq.get_candidate_queue_depth() == 0

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_id)
        assert lead.notification_sent is True
        assert lead.email_status == "SUPPRESSED"
        assert lead.whatsapp_status == "SUPPRESSED"
        assert lead.workflow_stage == WorkflowStage.INTERNAL_NOTIFICATION_SENT.value
        assert lead.workflow_stage != WorkflowStage.COMPLETED.value
        assert wf["workflow_stage"] == WorkflowStage.INTERNAL_NOTIFICATION_SENT.value
        assert wf["email_status"] == "SUPPRESSED"
        assert wf["whatsapp_status"] == "SUPPRESSED"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_facebook_wa_only_lead_advances_to_wa_scheduled_not_locked_at_completed(env):
    """Real bug fix check: TeleCRM polling with WA-only consent must advance to WELCOME_WHATSAPP_SCHEDULED."""
    _, TestingSession, oq, baileys_mock = env
    ts = _now_iso(-1)
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    raw = {
        "id": "reg_fb_wa_only_01",
        "status": "Fresh Lead",
        "fields": {
            "name": "Facebook WA Lead",
            "phone": "919876541002",
            "email": "fbwa@example.com",
            "source": "Facebook Lead Ads",
            "fb_form_id": "fb_form_501",
            "fb_campaign_id": "camp_501",
            "fb_ad_id": "ad_501",
            "created_on": now_ms,
            "modified_on": now_ms,
            "leadgen_created_time": str(now_ms),
            "field_data": [
                {
                    "name": "whatsapp_opt_in",
                    "permission_text": "Yes, send me updates on WhatsApp",
                    "values": ["Yes, I agree"],
                }
            ],
            "consent_timestamp": ts,
        },
    }

    norm = TeleCRMSyncService()._normalise_lead(raw)
    assert norm is not None
    assert norm.source_normalized == "FACEBOOK"
    assert norm.fb_form_id == "fb_form_501"
    is_new = await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)
    assert is_new is True
    assert baileys_mock.send_group_notification.await_count == 1
    assert oq.get_candidate_queue_depth() == 1

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "reg_fb_wa_only_01")
        assert lead.notification_sent is True
        assert lead.email_status == "SUPPRESSED"
        assert lead.whatsapp_status == "QUEUED"
        assert lead.workflow_stage == WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value
        assert lead.workflow_stage != WorkflowStage.COMPLETED.value
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 0
    finally:
        db.close()


@pytest.mark.asyncio
async def test_facebook_webhook_preserves_top_level_titlecase_and_meta_keys(env):
    """Unified CONSENT_METADATA_KEYS ensures webhooks extract Email Opt-In / WhatsApp Opt-In / meta block."""
    app, TestingSession, _, _ = env
    ts = _now_iso(-1)
    payload = {
        "eventName": "lead_created",
        "Email Opt-In": "Yes, I agree",
        "WhatsApp Opt-In": "Yes, I agree",
        "meta": {"fb_form_id": "form_wh_777"},
        "consent_timestamp": ts,
        "data": {
            "id": "reg_fb_wh_01",
            "status": "Fresh Lead",
            "fields": {
                "name": "Webhook Meta Lead",
                "phone": "919876541003",
                "email": "whmeta@example.com",
                "source": "Facebook Ads",
            },
        },
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig = hmac.new(b"regression-secret", raw_body, hashlib.sha256).hexdigest()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.post(
            "/api/webhooks/telecrm",
            content=raw_body,
            headers={"content-type": "application/json", "x-telecrm-signature": sig},
        )
        assert resp.status_code == 200
        assert resp.json()["action"] == "created"

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "reg_fb_wh_01")
        assert lead is not None
        assert evaluate_lead_consent(db, lead, "email").allowed is True
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
        assert lead.email_status == "SCHEDULED"
        assert lead.whatsapp_status == "QUEUED"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_manual_email_only_lead_never_marked_completed_when_wa_suppressed(env):
    """Email-only lead accepted by SMTP must stay at WELCOME_EMAIL_SENT (not COMPLETED) when WA lacks permission."""
    app, TestingSession, _, _ = env
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r = await client.post("/api/leads/", json={
            "lead_id": "reg_em_only_01",
            "name": "Email Only Lead",
            "phone": "+919876541004",
            "email": "emonly@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
            "email_permission": _valid_perm("email", ev_ref="em-only-ref"),
        })
        assert r.status_code == 200
        lead_id = r.json()["id"]

    db = TestingSession()
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).one()
    ep.scheduled_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=5)
    db.commit()
    db.close()

    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new_callable=AsyncMock, return_value=True), \
         patch("app.services.email_pacing_scheduler._email_service.get_last_outcome", return_value={"message_id": "<reg-em-01@analyticsavenue.in>", "status": "accepted"}):
        assert await EmailPacingScheduler()._process_email_task(ep, worker_id="w_reg_em") is True

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_id)
        assert lead.email_status == "SENT"
        assert lead.whatsapp_status == "SUPPRESSED"
        # Awareness email follow-ups are seeded after SMTP acceptance -> FOLLOWUP_ACTIVE (never COMPLETED)
        assert lead.workflow_stage == WorkflowStage.FOLLOWUP_ACTIVE.value
        assert lead.workflow_stage != WorkflowStage.COMPLETED.value
        assert db.query(models.LeadEmailFollowup).filter_by(lead_id=lead_id, status="pending").count() >= 1
    finally:
        db.close()


@pytest.mark.asyncio
async def test_permission_added_later_advances_workflow_stage(env):
    """Adding missing permission via POST /api/leads/{id}/permissions advances stage from INTERNAL_NOTIFICATION_SENT."""
    app, TestingSession, _, _ = env
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r1 = await client.post("/api/leads/", json={
            "lead_id": "reg_later_perm_01",
            "name": "Later Perm Lead",
            "phone": "+919876541005",
            "email": "later@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
        })
        lead_id = r1.json()["id"]

        r2 = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "email_permission": _valid_perm("email", ev_ref="later-em-01"),
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="later-wa-01"),
        })
        assert r2.status_code == 200
        assert r2.json()["queued"]["email_scheduled"] is True
        assert r2.json()["queued"]["whatsapp_scheduled"] is True

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_id)
        assert lead.email_status == "SCHEDULED"
        assert lead.whatsapp_status == "QUEUED"
        assert lead.workflow_stage == WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value
    finally:
        db.close()


@pytest.mark.asyncio
async def test_queue_suppression_for_missing_or_channel_optout_not_completed_but_global_is(env):
    """Channel-only opt-out or missing consent at queue time must NOT mark lead COMPLETED; global opt-out MUST."""
    _, TestingSession, _, _ = env
    db = TestingSession()
    now = datetime.now(tz=timezone.utc)

    # Case A: Missing WhatsApp consent at queue time
    lead_miss = crud.create_lead(db, schemas.LeadCreate(
        lead_id="reg_q_miss_01",
        name="Queue Missing WA",
        phone="919876541006",
        email="qmiss@example.com",
        status="Fresh Lead",
        source="MANUAL",
    ))
    lead_miss.workflow_stage = WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value
    cq_miss = models.LeadCommunicationQueue(
        lead_id=lead_miss.id,
        correlation_id="notif_greeting_reg_q_miss",
        status="PENDING",
        priority=1,
        task_category="GREETING",
    )
    db.add(cq_miss)

    # Case B: Channel-only WhatsApp opt-out (email still eligible/pending)
    lead_ch_opt = crud.create_lead(db, schemas.LeadCreate(
        lead_id="reg_q_wa_opt_01",
        name="Queue WA OptOut",
        phone="919876541007",
        email="qwaopt@example.com",
        status="Fresh Lead",
        source="MANUAL",
    ))
    ConsentService.record_consent(db, lead_ch_opt.id, "email", True, "manual_form", now, evidence_reference="em_keep")
    ConsentService.record_consent(db, lead_ch_opt.id, "whatsapp", True, "manual_form", now, evidence_reference="wa_orig")
    ConsentService.record_channel_unsubscribe(db, lead_ch_opt.id, "whatsapp", reason="wa_only_stop", suppress_pending_queues=False)
    lead_ch_opt.workflow_stage = WorkflowStage.WELCOME_EMAIL_SCHEDULED.value
    cq_ch_opt = models.LeadCommunicationQueue(
        lead_id=lead_ch_opt.id,
        correlation_id="notif_greeting_reg_q_wa_opt",
        status="PENDING",
        priority=1,
        task_category="GREETING",
    )
    db.add(cq_ch_opt)

    # Case C: Global opt-out
    lead_glob = crud.create_lead(db, schemas.LeadCreate(
        lead_id="reg_q_glob_opt_01",
        name="Queue Global OptOut",
        phone="919876541008",
        email="qglob@example.com",
        status="Fresh Lead",
        source="MANUAL",
    ))
    ConsentService.record_opt_out(db, lead_glob.id, opt_out_type="all", reason="stop_all")
    lead_glob.workflow_stage = WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value
    cq_glob = models.LeadCommunicationQueue(
        lead_id=lead_glob.id,
        correlation_id="notif_greeting_reg_q_glob",
        status="PENDING",
        priority=1,
        task_category="GREETING",
    )
    db.add(cq_glob)
    db.commit()
    db.close()

    wa_mock = MagicMock()
    wa_mock.send_template = AsyncMock()
    svc = LeadCommunicationQueueService()
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_mock):
        await svc._process_queue_item(cq_miss, worker_id="w_q")
        await svc._process_queue_item(cq_ch_opt, worker_id="w_q")
        await svc._process_queue_item(cq_glob, worker_id="w_q")

    wa_mock.send_template.assert_not_awaited()

    db = TestingSession()
    try:
        m = crud.get_lead(db, lead_miss.id)
        assert m.whatsapp_status == "SUPPRESSED"
        assert m.workflow_stage != WorkflowStage.COMPLETED.value

        c = crud.get_lead(db, lead_ch_opt.id)
        assert c.whatsapp_status == "OPTED_OUT"
        assert evaluate_lead_consent(db, c, "email").allowed is True
        assert c.workflow_stage != WorkflowStage.COMPLETED.value

        g = crud.get_lead(db, lead_glob.id)
        assert g.whatsapp_status == "OPTED_OUT"
        assert g.workflow_stage == WorkflowStage.COMPLETED.value
    finally:
        db.close()


@pytest.mark.asyncio
async def test_separate_provider_ids_timestamps_and_delivery_confirmation(env):
    """Verify SMTP acceptance + Meta acceptance + Meta delivered/read webhooks record distinct IDs & timestamps."""
    app, TestingSession, _, _ = env
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r = await client.post("/api/leads/", json={
            "lead_id": "reg_full_accept_01",
            "name": "Full Accept Lead",
            "phone": "+919876541009",
            "email": "fullaccept@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
            "email_permission": _valid_perm("email", ev_ref="full-em"),
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="full-wa"),
        })
        assert r.status_code == 200
        lead_id = r.json()["id"]

    db = TestingSession()
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).one()
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one()
    ep.scheduled_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=5)
    db.commit()
    db.close()

    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new_callable=AsyncMock, return_value=True), \
         patch("app.services.email_pacing_scheduler._email_service.get_last_outcome", return_value={"message_id": "<full-em-id@analyticsavenue.in>", "status": "accepted"}):
        assert await EmailPacingScheduler()._process_email_task(ep, worker_id="w_em") is True

    wa_mock = MagicMock()
    wa_mock.send_template = AsyncMock(return_value={"status": "accepted", "wamid": "wamid.full.accept.001"})
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_mock):
        assert await LeadCommunicationQueueService()._process_queue_item(cq, worker_id="w_wa") is True

    now_ts = int(datetime.now(tz=timezone.utc).timestamp())
    _dispatch_status_update(
        {"id": "wamid.full.accept.001", "status": "delivered", "timestamp": str(now_ts), "recipient_id": "919876541009"},
        request_id="dlv_01",
    )
    _dispatch_status_update(
        {"id": "wamid.full.accept.001", "status": "read", "timestamp": str(now_ts + 5), "recipient_id": "919876541009"},
        request_id="read_01",
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        wf = (await client.get(f"/api/leads/{lead_id}/workflow-status")).json()

    assert wf["email_status"] == "SENT"
    assert wf["whatsapp_status"] == "READ"
    assert wf["channels"]["welcome_email"]["provider_message_id"] == "<full-em-id@analyticsavenue.in>"
    assert wf["channels"]["welcome_email"]["sent_at"] is not None
    assert wf["channels"]["welcome_email"]["delivered_at"] is None
    assert wf["channels"]["welcome_whatsapp"]["provider_message_id"] == "wamid.full.accept.001"
    assert wf["channels"]["welcome_whatsapp"]["sent_at"] is not None
    assert wf["channels"]["welcome_whatsapp"]["delivered_at"] is not None
    assert wf["channels"]["welcome_whatsapp"]["read_at"] is not None


@pytest.mark.asyncio
async def test_duplicate_manual_and_historical_leads_protected(env):
    """Duplicate manual leads never enqueue twice, and historical imports are untouched."""
    app, TestingSession, oq, _ = env
    payload = {
        "lead_id": "reg_dup_01",
        "name": "Dup Manual Lead",
        "phone": "+919876541010",
        "email": "dupmanual@example.com",
        "source": "MANUAL",
        "email_permission": _valid_perm("email", ev_ref="dup-em"),
        "whatsapp_permission": _valid_perm("whatsapp", ev_ref="dup-wa"),
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r1 = await client.post("/api/leads/", json=payload)
        r2 = await client.post("/api/leads/", json={**payload, "lead_id": "reg_dup_02"})
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["id"] == r2.json()["id"]

    db = TestingSession()
    try:
        lead_id = r1.json()["id"]
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count() == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 1
        assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead_id).count() == 1

        # Historical lead remains untouched even if polled
        hist = crud.create_historical_lead(db, schemas.LeadCreate(
            lead_id="reg_hist_01",
            name="Old Lead",
            phone="919876541011",
            email="old@example.com",
            status="Fresh Lead",
            source="TeleCRM",
        ))
        assert hist.historical_import is True
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=hist.id).count() == 0
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=hist.id).count() == 0
        assert oq.get_candidate_queue_depth() == 0
    finally:
        db.close()
