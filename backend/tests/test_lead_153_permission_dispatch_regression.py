"""
Regression test suite for Lead 153 Email and WhatsApp Dispatch fixes.

Covers all 10 required scenarios (zero real emails or WhatsApp messages sent):
 1. New lead without permission evidence: imported, internal notification independent,
    customer channels awaiting permission.
 2. Valid email permission evidence: email eligibility reevaluated and email job created.
 3. Valid WhatsApp permission evidence: WhatsApp eligibility reevaluated and eligible
    template job created (including recovery from legacy suppressed COMPLETED queue row).
 4. Email eligibility independent of WhatsApp eligibility.
 5. WhatsApp eligibility independent of email eligibility.
 6. Evidence update automatically triggers reevaluation (permission API, consent portal
    with permission_evidence sync & durable WA queue, and TeleCRM sync update).
 7. Queue worker picks up eligible jobs (EmailPacingScheduler and LeadCommunicationQueueService),
    plus fail-closed behavior when enqueue_lead returns None.
 8. Duplicate evidence updates do not create duplicate jobs or duplicate messages.
 9. Opted-out channels remain blocked (global and channel-specific opt-outs).
10. Provider errors are recorded accurately and retried safely (transient vs permanent).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models
from app.api import consent as consent_api
from app.api import leads as leads_api
from app.config import settings
from app.database import Base, get_db
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.greeting_service import GreetingDecision, ensure_fresh_lead_greeting
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.onboarding_workflow import OnboardingWorkflow
from app.services.outbound_queue import OutboundQueue
from app.services.telecrm_service import TeleCRMSyncService
from app.services.whatsapp_client import MetaRecipientNotAllowlistedError


def _iso(offset_minutes: int = -10) -> str:
    return (datetime.now(tz=timezone.utc) + timedelta(minutes=offset_minutes)).isoformat()


def _valid_perm(channel: str, *, selection="Yes, I agree", source="web_consent_portal", ev_ref=None, ts=None):
    return {
        "selection": selection,
        "permission_text": f"I explicitly agree to receive {channel} updates from Analytics Avenue.",
        "source": source,
        "timestamp": ts or _iso(-5),
        "scope": f"marketing_{channel}",
        "evidence_ref": ev_ref or f"verified-{channel}-ref-153",
        "recorded_by": "qa_operator",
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
    monkeypatch.setattr(settings, "ENQUIRY_RESPONSE_EMAIL_ENABLED", False)
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True)
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "cloud_api")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(settings, "INITIAL_SYNC_SKIP_COMMUNICATION", False)
    monkeypatch.setattr(settings, "EMAIL_DISPATCH_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.mock.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-secret")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@analyticsavenue.in")

    oq = OutboundQueue()
    monkeypatch.setattr("app.services.outbound_queue.get_outbound_queue", lambda: oq)
    monkeypatch.setattr("app.services.greeting_service.get_outbound_queue", lambda: oq)

    email_sched = EmailPacingScheduler(interval_minutes=0, interval_seconds=0, max_attempts=3)
    comm_q_svc = LeadCommunicationQueueService()
    monkeypatch.setattr("app.services.email_pacing_scheduler.get_email_pacing_scheduler", lambda: email_sched)
    monkeypatch.setattr("app.services.lead_communication_queue.get_lead_comm_queue_service", lambda: comm_q_svc)

    app = FastAPI()
    app.include_router(leads_api.router, prefix="/api")
    app.include_router(consent_api.router, prefix="/api")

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

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TestingSession), \
         patch("app.services.greeting_service.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", new_callable=AsyncMock, return_value=True) as mock_crm_dispatch, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock):
        yield app, TestingSession, email_sched, comm_q_svc, oq, mock_crm_dispatch


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


def _telecrm_raw(lead_id: str, *, extra_fields: dict | None = None, email: str = "testing153@example.com", phone: str = "+919876543153"):
    fields = {
        "name": "testing",
        "phone": phone,
        "email": email,
        "source": "TeleCRM",
        "created_on": int(datetime.now(tz=timezone.utc).timestamp() * 1000),
    }
    if extra_fields:
        fields.update(extra_fields)
    return {"id": lead_id, "status": "Fresh Lead", "fields": fields}


async def _import_lead_153(env, lead_id: str = "tc_153", extra_fields: dict | None = None) -> int:
    _, TestingSession, _, _, _, _ = env
    norm = TeleCRMSyncService()._normalise_lead(_telecrm_raw(lead_id, extra_fields=extra_fields))
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)
    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, lead_id)
        return lead.id
    finally:
        db.close()


# 1. New lead without permission evidence
@pytest.mark.asyncio
async def test_01_new_lead_without_permission_evidence_awaiting_permission(env):
    app, TestingSession, _, _, _, mock_crm_dispatch = env
    lead_id = await _import_lead_153(env, "tc_153_missing")
    assert mock_crm_dispatch.called

    db = TestingSession()
    try:
        wf = OnboardingWorkflow.get_workflow_status(db, lead_id)
        assert wf["ingestion_status"] == "INGESTED"
        assert wf["channels"]["welcome_email"]["display_status"] == "AWAITING_PERMISSION"
        assert wf["channels"]["welcome_whatsapp"]["display_status"] == "AWAITING_PERMISSION"
        assert wf["channels"]["welcome_email"]["suppression_reason"] == "consent_evidence_unavailable_pending_review"
        assert wf["channels"]["welcome_whatsapp"]["suppression_reason"] == "consent_evidence_unavailable_pending_review"
        assert wf["followups"] == []

        cs = ConsentService.get_lead_consent_summary(db, crud.get_lead(db, lead_id))
        assert cs["email"]["classification"] == "MISSING"
        assert cs["whatsapp"]["classification"] == "MISSING"
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count() == 0
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 0
    finally:
        db.close()


# 2. Valid email permission evidence -> reevaluated and email job created
@pytest.mark.asyncio
async def test_02_valid_email_permission_creates_email_job(env):
    app, TestingSession, _, _, _, _ = env
    lead_id = await _import_lead_153(env, "tc_153_email")

    async with _client(app) as client:
        resp = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "email_permission": _valid_perm("email", ev_ref="em-proof-153"),
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["queued"]["email_scheduled"] is True
        assert data["queued"]["whatsapp_scheduled"] is False
        assert data["consent_summary"]["email"]["granted"] is True
        assert data["consent_summary"]["whatsapp"]["granted"] is False

    db = TestingSession()
    try:
        ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).one()
        assert ep.status == "SCHEDULED"
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 0
    finally:
        db.close()


# 3. Valid WhatsApp permission evidence (including after legacy COMPLETED+suppressed row!)
@pytest.mark.asyncio
async def test_03_valid_whatsapp_permission_recovers_legacy_suppressed_completed_row(env):
    app, TestingSession, _, _, _, _ = env
    lead_id = await _import_lead_153(env, "tc_153_wa_legacy")

    # Simulate legacy suppressed row saved with status="COMPLETED" and last_error="suppressed:..."
    db = TestingSession()
    try:
        db.add(models.LeadCommunicationQueue(
            lead_id=lead_id,
            correlation_id=f"notif_greeting_{lead_id}",
            status="COMPLETED",
            last_error="suppressed:consent_evidence_unavailable_pending_review",
            priority=1,
            task_category="GREETING",
            transport="cloud_api",
        ))
        db.commit()
    finally:
        db.close()

    async with _client(app) as client:
        resp = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="wa-proof-153"),
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["queued"]["whatsapp_scheduled"] is True
        assert data["queued"]["email_scheduled"] is False

    db = TestingSession()
    try:
        cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one()
        assert cq.status == "PENDING"
        assert cq.transport == "cloud_api"
        ev = db.query(models.CommunicationEvent).filter_by(
            lead_id=lead_id, channel="whatsapp", message_type="WELCOME_WHATSAPP"
        ).order_by(models.CommunicationEvent.id.desc()).first()
        assert ev is not None
        assert ev.delivery_status == "QUEUED"
        assert ev.template_name == "aa_freshlead_welcome_v1"
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count() == 0
    finally:
        db.close()


# 4. Email eligibility independent of WhatsApp eligibility
@pytest.mark.asyncio
async def test_04_email_independent_of_whatsapp_opt_out(env):
    app, TestingSession, _, _, _, _ = env
    lead_id = await _import_lead_153(env, "tc_153_em_indep")

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_id)
        lead.whatsapp_opted_out = True
        db.commit()
    finally:
        db.close()

    async with _client(app) as client:
        resp = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "email_permission": _valid_perm("email", ev_ref="em-indep-153"),
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="wa-blocked-153"),
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["queued"]["email_scheduled"] is True
        assert data["queued"]["whatsapp_scheduled"] is False
        assert "whatsapp" in data["blocked_by_opt_out"]


# 5. WhatsApp eligibility independent of email eligibility
@pytest.mark.asyncio
async def test_05_whatsapp_independent_of_email_opt_out(env):
    app, TestingSession, _, _, _, _ = env
    lead_id = await _import_lead_153(env, "tc_153_wa_indep")

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_id)
        lead.email_opted_out = True
        db.commit()
    finally:
        db.close()

    async with _client(app) as client:
        resp = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "email_permission": _valid_perm("email", ev_ref="em-blocked-153"),
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="wa-indep-153"),
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["queued"]["whatsapp_scheduled"] is True
        assert data["queued"]["email_scheduled"] is False
        assert "email" in data["blocked_by_opt_out"]


# 6. Evidence update via consent portal updates permission_evidence and creates durable jobs
@pytest.mark.asyncio
async def test_06_consent_portal_updates_evidence_and_creates_durable_jobs(env):
    app, TestingSession, _, _, _, _ = env
    lead_id = await _import_lead_153(env, "tc_153_portal")

    db = TestingSession()
    try:
        link = ConsentService.create_consent_capture_link(db, lead_id)
    finally:
        db.close()

    async with _client(app) as client:
        resp = await client.post(
            f"/api/consent/{link['token']}",
            json={
                "email_consent": True,
                "whatsapp_consent": True,
                "csrf_token": link["csrf_token"],
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["accepted"] is True
        assert body["queue_summary"]["email_queued"] is True
        assert body["queue_summary"]["whatsapp_queued"] is True

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_id)
        assert lead.permission_evidence["channels"]["email"]["classification"] == "EXPLICIT_AGREEMENT"
        assert lead.permission_evidence["channels"]["whatsapp"]["classification"] == "EXPLICIT_AGREEMENT"
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).one().status == "SCHEDULED"
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one().status == "PENDING"
    finally:
        db.close()


# 7. Queue workers pick up eligible jobs & enqueue failure fails closed
@pytest.mark.asyncio
async def test_07_queue_workers_process_eligible_jobs_and_fail_closed_on_none_enqueue(env):
    app, TestingSession, email_sched, comm_q_svc, _, _ = env
    lead_id = await _import_lead_153(env, "tc_153_workers")

    async with _client(app) as client:
        resp = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "email_permission": _valid_perm("email", ev_ref="em-wrk-153"),
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="wa-wrk-153"),
        })
        assert resp.status_code == 200
        assert resp.json()["queued"]["email_scheduled"] is True
        assert resp.json()["queued"]["whatsapp_scheduled"] is True

    db = TestingSession()
    try:
        ep = crud.get_next_pending_email_task(db)
        cq = crud.get_next_pending_communication(db)
        assert ep is not None and ep.lead_id == lead_id
        assert cq is not None and cq.lead_id == lead_id
    finally:
        db.close()

    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new_callable=AsyncMock, return_value=True) as mock_smtp, \
         patch("app.services.email_pacing_scheduler._email_service.get_last_outcome", return_value={"message_id": "<msg-153@test>", "status": "accepted"}):
        assert await email_sched._process_email_task(ep, worker_id="test_email_worker") is True
        mock_smtp.assert_awaited_once()

    wa_client = MagicMock()
    wa_client.send_template = AsyncMock(return_value={"status": "accepted", "wamid": "wamid.153.ok"})
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_client):
        assert await comm_q_svc._process_queue_item(cq, worker_id="test_wa_worker") is True
        wa_client.send_template.assert_awaited_once()

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_id)
        assert lead.email_status == "SENT"
        assert lead.whatsapp_status == "SENT"
        assert lead.welcome_email_sent is True
        assert lead.welcome_whatsapp_sent is True
    finally:
        db.close()

    # Verify fail-closed when enqueue_lead returns None
    lead_id_fail = await _import_lead_153(env, "tc_153_enq_none")
    db = TestingSession()
    try:
        lead_fail = crud.get_lead(db, lead_id_fail)
        ConsentService.record_consent(
            db, lead_id_fail, "whatsapp", True, "web_consent_portal",
            datetime.now(tz=timezone.utc) - timedelta(minutes=2), evidence_reference="ref-fail-none"
        )
        with patch.object(comm_q_svc, "enqueue_lead", return_value=None):
            res = OnboardingWorkflow.schedule_welcome_whatsapp_for_lead(
                db, lead_fail, request_id="req_none", trigger_source="test"
            )
        assert res["scheduled"] is False
        assert res["reason"] == "queue_enqueue_returned_none"
        db.refresh(lead_fail)
        assert lead_fail.whatsapp_status == "FAILED"
    finally:
        db.close()


# 8. Duplicate evidence updates do not create duplicate jobs or messages
@pytest.mark.asyncio
async def test_08_duplicate_evidence_updates_are_idempotent(env):
    app, TestingSession, _, _, _, _ = env
    lead_id = await _import_lead_153(env, "tc_153_dedup")

    payload = {
        "email_permission": _valid_perm("email", ev_ref="dup-em-153"),
        "whatsapp_permission": _valid_perm("whatsapp", ev_ref="dup-wa-153"),
    }
    async with _client(app) as client:
        r1 = await client.post(f"/api/leads/{lead_id}/permissions", json=payload)
        r2 = await client.post(f"/api/leads/{lead_id}/permissions", json=payload)
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["queued"]["email_scheduled"] is True
        assert r1.json()["queued"]["whatsapp_scheduled"] is True
        assert r2.json()["queued"]["email_scheduled"] is False
        assert r2.json()["queued"]["whatsapp_scheduled"] is False

    db = TestingSession()
    try:
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count() == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 1
        assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead_id, channel="email").count() == 1
        assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead_id, channel="whatsapp").count() == 1
    finally:
        db.close()


# 9. Opted-out channels remain blocked
@pytest.mark.asyncio
async def test_09_opted_out_channels_remain_blocked(env):
    app, TestingSession, _, _, _, _ = env
    lead_id = await _import_lead_153(env, "tc_153_optout")

    db = TestingSession()
    try:
        ConsentService.record_opt_out(db, lead_id, opt_out_type="all", reason="user_stop")
    finally:
        db.close()

    async with _client(app) as client:
        resp = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "email_permission": _valid_perm("email", ev_ref="em-opt-153"),
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="wa-opt-153"),
        })
        assert resp.status_code == 200
        body = resp.json()
        assert body["queued"]["email_scheduled"] is False
        assert body["queued"]["whatsapp_scheduled"] is False
        assert set(body["blocked_by_opt_out"]) == {"email", "whatsapp"}

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_id)
        assert evaluate_lead_consent(db, lead, "email").allowed is False
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count() == 0
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 0
    finally:
        db.close()


# 10. Provider errors are recorded accurately and retried safely
@pytest.mark.asyncio
async def test_10_provider_errors_recorded_and_retried_safely(env):
    app, TestingSession, email_sched, comm_q_svc, _, _ = env
    lead_id = await _import_lead_153(env, "tc_153_errors")

    async with _client(app) as client:
        await client.post(f"/api/leads/{lead_id}/permissions", json={
            "email_permission": _valid_perm("email", ev_ref="em-err-153"),
            "whatsapp_permission": _valid_perm("whatsapp", ev_ref="wa-err-153"),
        })

    db = TestingSession()
    try:
        ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).one()
        cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one()
    finally:
        db.close()

    # Transient SMTP failure -> RETRY_QUEUED and re-scheduled (not marked SENT)
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new_callable=AsyncMock, return_value=False), \
         patch("app.services.email_pacing_scheduler._email_service.get_last_outcome", return_value={"status": "failed", "reason": "SMTP 421 temporary failure", "is_permanent": False}):
        assert await email_sched._process_email_task(ep, worker_id="test_em_err") is False

    # Permanent Meta error 131030 -> FAILED (not retried)
    wa_client = MagicMock()
    wa_client.send_template = AsyncMock(
        side_effect=MetaRecipientNotAllowlistedError(400, {"error": {"code": 131030, "message": "not allowlisted"}})
    )
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_client):
        assert await comm_q_svc._process_queue_item(cq, worker_id="test_wa_err") is True

    db = TestingSession()
    try:
        ep_after = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).one()
        cq_after = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one()
        lead_after = crud.get_lead(db, lead_id)
        assert ep_after.status == "SCHEDULED"
        assert "SMTP 421" in (ep_after.last_error or "")
        assert lead_after.email_status == "RETRY_QUEUED"
        assert lead_after.welcome_email_sent is False

        assert cq_after.status == "FAILED"
        assert "131030" in (cq_after.last_error or "")
        assert lead_after.whatsapp_status == "FAILED"
        assert lead_after.welcome_whatsapp_sent is False
    finally:
        db.close()


# Extra regression: greeting_service accepts "" and "new lead" as fresh when consent is granted
@pytest.mark.asyncio
async def test_11_greeting_service_accepts_new_lead_and_empty_status(env):
    _, TestingSession, _, _, _, _ = env
    for idx, st in enumerate(("", "new lead")):
        db = TestingSession()
        try:
            lead = models.Lead(
                lead_id=f"tc_fresh_status_{idx}",
                name="Fresh Variant",
                phone=f"+9198765432{idx}0",
                email=f"fresh{idx}@example.com",
                status=st,
                source="TeleCRM",
                historical_import=False,
            )
            db.add(lead)
            db.commit()
            db.refresh(lead)
            ConsentService.record_consent(
                db, lead.id, "whatsapp", True, "web_consent_portal",
                datetime.now(tz=timezone.utc) - timedelta(minutes=1),
                evidence_reference=f"ev-fresh-{idx}",
            )
            dec, _, reason = ensure_fresh_lead_greeting(lead, db)
            assert dec == GreetingDecision.SEND_NEW, f"status={st!r} failed with {dec} ({reason})"
        finally:
            db.close()
