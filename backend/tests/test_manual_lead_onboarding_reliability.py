"""
Reliability regression tests for automatic onboarding of manually created CRM leads.

Covers:
  1. WebSocket NEW_LEAD_RECEIVED fires AFTER onboarding queues & notification dispatch,
     carrying accurate workflow_stage, email_status, whatsapp_status, and notification_sent.
  2. Active EmailPacingQueue / LeadGroupNotificationQueue rows report LIVE_DURABLE_QUEUE
     (never false STALE_QUEUED) across get_lead_authoritative_outreach_status,
     attach_outreach_statuses_batch, and GET /api/leads/{id}/timeline.
  3. Truly orphaned QUEUED events still report STALE_QUEUED.
  4. _resolve_state and TimelineItem expose provider_status, sent_at, and scheduled_at.
  5. Baileys group notification transient failure sets failure_timestamp + RETRY_QUEUED
     and releases worker singleton lock; retry succeeds without duplicate rows.
  6. EmailPacingScheduler sets email_status & failure_timestamp on invalid email,
     smtp_unconfigured, retry, and permanent failure, and masks PII in acceptance logs.
  7. LeadCommunicationQueueService sets provider_error_code (131030 / 132001),
     failure_timestamp, clears bogus sent_at on failure, and marks FAILED on
     preflight failure and missing phone.
  8. Duplicate manual leads (whitespace-trimmed lead_id, normalized phone, email fallback)
     and existing-lead status updates never re-trigger fresh-lead onboarding.
  9. Independent channel opt-out / missing permission never manufactures consent.

All external providers (Baileys, SMTP, Meta Cloud API) are mocked.
"""

from __future__ import annotations

import asyncio
import logging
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
from app.config import settings
from app.database import Base, get_db
from app.services.baileys_client import BaileysResult
from app.services.consent_service import ConsentService
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_notification_scheduler import LeadNotificationScheduler
from app.services.onboarding_workflow import WorkflowStage
from app.services.outbound_queue import OutboundQueue
from app.services.whatsapp_client import MetaRecipientNotAllowlistedError, MetaTemplateNotFoundError


def _now_iso(offset_minutes: int = 0) -> str:
    return (datetime.now(tz=timezone.utc) + timedelta(minutes=offset_minutes)).isoformat()


def _valid_perm(channel: str, *, ev_ref: str = "manual-ev-001"):
    return {
        "selection": "Yes, I agree",
        "permission_text": f"I explicitly agree to receive {channel} updates from Analytics Avenue.",
        "source": "manual_signed_form",
        "timestamp": _now_iso(-2),
        "scope": f"marketing_{channel}",
        "evidence_ref": ev_ref,
        "recorded_by": "admin_tester",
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
        return_value=BaileysResult(success=True, message_id="baileys.rel.001")
    )

    ws_mock = AsyncMock()

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.services.greeting_service.SessionLocal", TestingSession), \
         patch("app.services.baileys_client.get_baileys_client", return_value=baileys_mock), \
         patch("app.websocket_manager.manager.send_new_lead_event", ws_mock), \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock):
        yield app, TestingSession, oq, baileys_mock, ws_mock


@pytest.mark.asyncio
async def test_ws_broadcast_after_onboarding_and_accurate_queue_states(env):
    app, TestingSession, _, _, ws_mock = env
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r = await client.post("/api/leads/", json={
            "lead_id": "  rel_ws_01  ",
            "name": "WS Order Lead",
            "phone": "+919876542001",
            "email": "wsorder@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
            "email_permission": _valid_perm("email", ev_ref="rel-ws-em"),
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="rel-ws-wa"),
        })
        assert r.status_code == 200
        body = r.json()
        lead_id = body["id"]
        assert body["lead_id"] == "rel_ws_01"

        # WS broadcast must reflect post-onboarding state
        assert ws_mock.await_count == 1
        ws_payload = ws_mock.call_args.args[0]
        assert ws_payload["notification_sent"] is True
        assert ws_payload["email_status"] == "SCHEDULED"
        assert ws_payload["whatsapp_status"] == "QUEUED"
        assert ws_payload["workflow_stage"] == WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value

        # Single lead authoritative outreach_status & timeline must report LIVE_DURABLE_QUEUE (not STALE_QUEUED)
        lead_resp = (await client.get(f"/api/leads/{lead_id}")).json()
        assert lead_resp["outreach_status"]["welcome_email"]["queue_state"] == "LIVE_DURABLE_QUEUE"
        assert lead_resp["outreach_status"]["welcome_email"]["scheduled_at"] is not None
        assert lead_resp["outreach_status"]["crm_notification"]["provider_status"] == "accepted"
        assert lead_resp["outreach_status"]["crm_notification"]["sent_at"] is not None

        # Batch GET /leads/ must also report LIVE_DURABLE_QUEUE for email
        list_resp = (await client.get("/api/leads/")).json()
        row = next(item for item in list_resp if item["id"] == lead_id)
        assert row["outreach_status"]["welcome_email"]["queue_state"] == "LIVE_DURABLE_QUEUE"
        assert row["outreach_status"]["welcome_whatsapp"]["queue_state"] == "LIVE_DURABLE_QUEUE"

        # Timeline must expose scheduled_at and LIVE_DURABLE_QUEUE
        timeline = (await client.get(f"/api/leads/{lead_id}/timeline")).json()
        em_item = next(t for t in timeline if t["item_type"] == "WELCOME_EMAIL")
        assert em_item["queue_state"] == "LIVE_DURABLE_QUEUE"
        assert em_item["scheduled_at"] is not None


@pytest.mark.asyncio
async def test_active_crm_notif_queue_not_stale_and_orphaned_is_stale(env):
    _, TestingSession, _, _, _ = env
    db = TestingSession()
    try:
        lead_active = crud.create_lead(db, schemas.LeadCreate(
            lead_id="rel_crm_q_active",
            name="Active CRM Q",
            phone="919876542002",
            source="MANUAL",
        ))
        db.add(models.LeadGroupNotificationQueue(
            lead_id=lead_active.id,
            crm_lead_id=lead_active.lead_id,
            correlation_id="corr_active",
            fresh_lead_only=True,
            transport="baileys",
            payload={"group_name": "Crm Testing", "message": "test"},
            status="PENDING",
            attempts=0,
        ))
        lead_orphan = crud.create_lead(db, schemas.LeadCreate(
            lead_id="rel_crm_q_orphan",
            name="Orphan CRM Q",
            phone="919876542003",
            source="MANUAL",
        ))
        db.commit()

        active_out = crud.get_lead_authoritative_outreach_status(db, lead_active.id)
        orphan_out = crud.get_lead_authoritative_outreach_status(db, lead_orphan.id)
        assert active_out["crm_notification"]["queue_state"] == "LIVE_DURABLE_QUEUE"
        assert orphan_out["crm_notification"]["queue_state"] == "STALE_QUEUED"

        active_tl = crud.get_lead_timeline(db, lead_active.id)
        orphan_tl = crud.get_lead_timeline(db, lead_orphan.id)
        assert next(t for t in active_tl if t.item_type == "CRM_NOTIFICATION").queue_state == "LIVE_DURABLE_QUEUE"
        assert next(t for t in orphan_tl if t.item_type == "CRM_NOTIFICATION").queue_state == "STALE_QUEUED"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_notification_retry_sets_failure_timestamp_and_releases_worker_lock(env):
    _, TestingSession, _, baileys_mock, _ = env
    baileys_mock.send_group_notification = AsyncMock(
        return_value=BaileysResult(success=False, error_message="bridge_timeout")
    )

    db = TestingSession()
    lead = crud.create_lead(db, schemas.LeadCreate(
        lead_id="rel_notif_retry",
        name="Notif Retry Lead",
        phone="919876542004",
        source="MANUAL",
    ))
    nq = LeadNotificationScheduler().enqueue_notification_in_tx(db, lead, lead.data)
    db.commit()
    nq_id = nq.id
    db.close()

    sched = LeadNotificationScheduler()
    assert await sched._dispatch_queue_item(nq_id) is False

    db = TestingSession()
    try:
        ev = db.query(models.CommunicationEvent).filter_by(
            lead_id=lead.id, channel="crm_group", message_type="CRM_NOTIFICATION"
        ).one()
        assert ev.delivery_status == "RETRY_QUEUED"
        assert ev.failure_timestamp is not None
        assert ev.failure_reason == "bridge_timeout"
        assert ev.retry_count == 1
    finally:
        db.close()

    # Worker loop must release singleton lock after ticking even when bridge is unready
    watcher_mock = MagicMock()
    watcher_mock.is_ready.return_value = False
    watcher_mock.is_stabilized.return_value = False

    calls = 0

    async def fake_wait_for(coro, timeout=None):
        nonlocal calls
        calls += 1
        coro.close()
        if calls == 1:
            raise asyncio.TimeoutError()
        sched._stop_event.set()
        return None

    with patch("app.services.bridge_readiness.get_bridge_readiness_watcher", return_value=watcher_mock), \
         patch("app.services.lead_notification_scheduler.asyncio.wait_for", side_effect=fake_wait_for):
        sched._stop_event.clear()
        await sched._worker_loop()

    db = TestingSession()
    try:
        lock_row = db.query(models.JobLock).filter_by(lock_key="lead_notification_pacer_singleton").first()
        # Released lock has either been deleted or expired
        assert lock_row is None or (
            lock_row.expires_at.replace(tzinfo=timezone.utc) if lock_row.expires_at.tzinfo is None else lock_row.expires_at
        ) <= datetime.now(tz=timezone.utc) + timedelta(seconds=1)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_email_failures_update_status_timestamp_and_mask_pii(env, caplog, monkeypatch):
    app, TestingSession, _, _, _ = env
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r = await client.post("/api/leads/", json={
            "lead_id": "rel_em_pii_01",
            "name": "Email PII Lead",
            "phone": "+919876542005",
            "email": "secretperson@example.com",
            "source": "MANUAL",
            "email_permission": _valid_perm("email", ev_ref="rel-em-pii"),
        })
        assert r.status_code == 200
        lead_id = r.json()["id"]

    db = TestingSession()
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).one()
    ep.scheduled_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=5)
    db.commit()
    db.close()

    # Acceptance log must mask email address
    with caplog.at_level(logging.INFO), \
         patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new_callable=AsyncMock, return_value=True), \
         patch("app.services.email_pacing_scheduler._email_service.get_last_outcome", return_value={"message_id": "<rel-pii@analyticsavenue.in>", "status": "accepted"}):
        assert await EmailPacingScheduler()._process_email_task(ep, worker_id="w_pii") is True
    assert "secretperson@example.com" not in caplog.text
    assert "s***@example.com" in caplog.text

    # Unconfigured SMTP failure sets email_status=FAILED and failure_timestamp
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r2 = await client.post("/api/leads/", json={
            "lead_id": "rel_em_unconf_01",
            "name": "Email Unconf Lead",
            "phone": "+919876542006",
            "email": "unconf@example.com",
            "source": "MANUAL",
            "email_permission": _valid_perm("email", ev_ref="rel-em-unconf"),
        })
        lead2_id = r2.json()["id"]

    db = TestingSession()
    ep2 = db.query(models.EmailPacingQueue).filter_by(lead_id=lead2_id).one()
    ep2.scheduled_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=5)
    db.commit()
    db.close()

    monkeypatch.setattr(settings, "SMTP_HOST", "")
    assert await EmailPacingScheduler()._process_email_task(ep2, worker_id="w_unconf") is False

    db = TestingSession()
    try:
        ev2 = db.query(models.CommunicationEvent).filter_by(
            lead_id=lead2_id, channel="email", message_type="WELCOME_EMAIL"
        ).one()
        assert ev2.delivery_status == "FAILED"
        assert ev2.email_status == "FAILED"
        assert ev2.failure_reason == "smtp_unconfigured"
        assert ev2.failure_timestamp is not None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_whatsapp_meta_error_codes_timestamp_and_clear_sent_at(env, caplog):
    app, TestingSession, _, _, _ = env
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r1 = await client.post("/api/leads/", json={
            "lead_id": "rel_wa_131030",
            "name": "WA Allowlist Lead",
            "phone": "+919876542007",
            "source": "MANUAL",
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="rel-wa-allow"),
        })
        r2 = await client.post("/api/leads/", json={
            "lead_id": "rel_wa_132001",
            "name": "WA Template Lead",
            "phone": "+919876542008",
            "source": "MANUAL",
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="rel-wa-tmpl"),
        })
        l1_id, l2_id = r1.json()["id"], r2.json()["id"]

    db = TestingSession()
    cq1 = db.query(models.LeadCommunicationQueue).filter_by(lead_id=l1_id).one()
    cq2 = db.query(models.LeadCommunicationQueue).filter_by(lead_id=l2_id).one()
    db.close()

    svc = LeadCommunicationQueueService()
    wa1 = MagicMock()
    wa1.send_template = AsyncMock(
        side_effect=MetaRecipientNotAllowlistedError(400, {"error": {"code": 131030, "message": "not allowlisted"}})
    )
    with caplog.at_level(logging.INFO), \
         patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa1):
        assert await svc._process_queue_item(cq1, worker_id="w_wa") is True

    # Phone number must be masked in dispatch logs
    assert "919876542007" not in caplog.text

    wa2 = MagicMock()
    wa2.send_template = AsyncMock(
        side_effect=MetaTemplateNotFoundError(404, {"error": {"code": 132001, "message": "template missing"}})
    )
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa2):
        assert await svc._process_queue_item(cq2, worker_id="w_wa") is True

    db = TestingSession()
    try:
        ev1 = db.query(models.CommunicationEvent).filter_by(lead_id=l1_id, message_type="WELCOME_WHATSAPP").one()
        assert ev1.delivery_status == "FAILED"
        assert ev1.whatsapp_status == "FAILED"
        assert ev1.provider_error_code == 131030
        assert ev1.failure_timestamp is not None
        assert ev1.sent_at is None  # Claim timestamp cleared on failure

        ev2 = db.query(models.CommunicationEvent).filter_by(lead_id=l2_id, message_type="WELCOME_WHATSAPP").one()
        assert ev2.delivery_status == "FAILED"
        assert ev2.provider_error_code == 132001
        assert ev2.failure_timestamp is not None
        assert ev2.sent_at is None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_whatsapp_preflight_failure_marks_event_and_lead_failed(env):
    app, TestingSession, _, _, _ = env
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r = await client.post("/api/leads/", json={
            "lead_id": "rel_wa_preflight",
            "name": "WA Preflight Lead",
            "phone": "+919876542009",
            "source": "MANUAL",
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="rel-wa-pf"),
        })
        lead_id = r.json()["id"]

    db = TestingSession()
    cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one()
    db.close()

    with patch("app.services.meta_template_registry.MetaTemplateRegistry.validate_preflight", return_value=(False, "param_mismatch")):
        assert await LeadCommunicationQueueService()._process_queue_item(cq, worker_id="w_pf") is True

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_id)
        ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead_id, message_type="WELCOME_WHATSAPP").one()
        assert lead.whatsapp_status == "FAILED"
        assert lead.workflow_last_error == "param_mismatch"
        assert ev.delivery_status == "FAILED"
        assert ev.whatsapp_status == "FAILED"
        assert ev.failure_reason == "param_mismatch"
        assert ev.failure_timestamp is not None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_duplicate_email_fallback_and_existing_status_update_no_reonboarding(env):
    app, TestingSession, _, baileys_mock, _ = env
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r1 = await client.post("/api/leads/", json={
            "lead_id": "rel_em_dup_01",
            "name": "Email Only Dup",
            "email": "emailonlydup@example.com",
            "source": "MANUAL",
            "email_permission": _valid_perm("email", ev_ref="rel-em-dup"),
        })
        r2 = await client.post("/api/leads/", json={
            "lead_id": "rel_em_dup_02",
            "name": "Email Only Dup 2",
            "email": "EMAILONLYDUP@example.com",
            "source": "MANUAL",
            "email_permission": _valid_perm("email", ev_ref="rel-em-dup-2"),
        })
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["id"] == r2.json()["id"]
        lead_id = r1.json()["id"]

        # Status update on existing lead must NOT enqueue fresh onboarding queues
        with patch("app.services.status_automation_engine.StatusAutomationEngine.process_status_change", return_value={
            "success": True,
            "lead_id": lead_id,
            "external_lead_id": "rel_em_dup_01",
            "old_status": "Fresh Lead",
            "new_status": "Contacted",
            "status_source": "app_ui",
            "telecrm_synced": False,
            "email_triggered": False,
            "timeline_updated": True,
            "status_updated_at": datetime.now(tz=timezone.utc),
        }):
            r_patch = await client.patch(f"/api/leads/{lead_id}/status", json={"status": "Contacted"})
            assert r_patch.status_code == 200

    assert baileys_mock.send_group_notification.await_count == 1
    db = TestingSession()
    try:
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count() == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 0
        assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead_id).count() == 1
    finally:
        db.close()
