"""
Comprehensive mocked tests for explicit manual lead permission capture,
Facebook/TeleCRM normalization, partial update preservation, rejection of
fabricated/incomplete evidence, independent channel eligibility, follow-up
gating, queue retry, and duplicate prevention.

NO real emails or WhatsApp messages are sent. SMTP and Meta Cloud API are mocked.
"""

from __future__ import annotations

import hmac
import hashlib
import json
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
from app.api import webhooks as webhooks_api
from app.config import settings
from app.database import Base, get_db
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.followup_scheduler import FollowupScheduler
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.outbound_queue import OutboundQueue
from app.services.telecrm_service import TeleCRMSyncService


def _now_iso(offset_minutes: int = 0) -> str:
    return (datetime.now(tz=timezone.utc) + timedelta(minutes=offset_minutes)).isoformat()


def _valid_perm(
    channel: str,
    *,
    selection="Yes, I agree",
    source="manual_signed_form",
    ts=None,
    scope=None,
    evidence_ref=None,
    text=None,
    recorded_by="admin_tester",
    revoked_at=None,
):
    return {
        "selection": selection,
        "permission_text": text or f"I explicitly agree to receive {channel} updates from Analytics Avenue.",
        "source": source,
        "timestamp": ts or _now_iso(-2),
        "scope": scope or f"marketing_{channel}",
        "evidence_ref": evidence_ref or f"form-signed-{channel}-001",
        "recorded_by": recorded_by,
        **({"revoked_at": revoked_at} if revoked_at else {}),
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
    monkeypatch.setattr(settings, "TELECRM_WEBHOOK_SECRET", "test-secret")
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "cloud_api")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.mock.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-password")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@analyticsavenue.in")

    oq = OutboundQueue()
    monkeypatch.setattr("app.services.outbound_queue.get_outbound_queue", lambda: oq)
    monkeypatch.setattr("app.services.greeting_service.get_outbound_queue", lambda: oq)

    # Fresh FastAPI app with only the routers under test (no real background loops started)
    app = FastAPI()
    app.include_router(leads_api.router, prefix="/api")
    app.include_router(consent_api.router, prefix="/api")
    app.include_router(webhooks_api.router, prefix="/api")

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    # Seed LIVE_MODE sync state
    db = TestingSession()
    db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
    db.commit()
    db.close()

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.api.webhooks.SessionLocal", TestingSession), \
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
        yield app, TestingSession, oq, mock_crm_dispatch


def _make_client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    )


@pytest.mark.asyncio
async def test_manual_lead_missing_permission_stays_suppressed(env):
    app, TestingSession, _, mock_crm_dispatch = env
    async with _make_client(app) as client:
        resp = await client.post("/api/leads/", json={
            "lead_id": "manual_missing_01",
            "name": "No Consent Lead",
            "phone": "+919876543210",
            "email": "noconsent@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
        })
        assert resp.status_code == 200
        body = resp.json()
        assert body["source_normalized"] == "MANUAL"
        assert body["email_status"] == "SUPPRESSED"
        assert body["whatsapp_status"] == "SUPPRESSED"
        assert body["opted_out"] is False
        assert body["email_opted_out"] is False
        assert body["whatsapp_opted_out"] is False
        assert body["permission_evidence"]["channels"]["email"]["classification"] == "MISSING"
        assert body["permission_evidence"]["channels"]["whatsapp"]["classification"] == "MISSING"
        assert mock_crm_dispatch.called

        db = TestingSession()
        try:
            assert db.query(models.LeadConsentRecord).filter_by(lead_id=body["id"]).count() == 0
            assert db.query(models.EmailPacingQueue).filter_by(lead_id=body["id"]).count() == 0
            assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=body["id"]).count() == 0
        finally:
            db.close()

        st = (await client.get(f"/api/consent/leads/{body['id']}/status")).json()
        assert st["email"]["granted"] is False
        assert st["whatsapp"]["granted"] is False
        assert st["email"]["classification"] == "MISSING"
        assert st["whatsapp"]["classification"] == "MISSING"


@pytest.mark.asyncio
async def test_manual_lead_email_only_permission_does_not_grant_whatsapp(env):
    app, TestingSession, _, _ = env
    em_perm = _valid_perm("email", evidence_ref="signed-em-101")
    async with _make_client(app) as client:
        resp = await client.post("/api/leads/", json={
            "lead_id": "manual_email_only_01",
            "name": "Email Only Manual",
            "phone": "+919876543211",
            "email": "emailonly@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
            "email_permission": em_perm,
        })
        assert resp.status_code == 200
        body = resp.json()
        lead_id = body["id"]
        assert body["whatsapp_status"] == "SUPPRESSED"
        assert body["permission_evidence"]["channels"]["email"]["classification"] == "EXPLICIT_AGREEMENT"
        assert body["permission_evidence"]["channels"]["whatsapp"]["classification"] == "MISSING"

        db = TestingSession()
        try:
            em_rec = db.query(models.LeadConsentRecord).filter_by(lead_id=lead_id, channel="email").one()
            assert em_rec.consent_granted is True
            assert em_rec.selection == em_perm["selection"]
            assert em_rec.permission_text == em_perm["permission_text"]
            assert em_rec.permission_scope == "marketing_email"
            assert em_rec.consent_source == "manual_signed_form"
            assert em_rec.evidence_reference == "signed-em-101"

            assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead_id, channel="whatsapp").count() == 0
            ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).one()
            assert ep.status == "SCHEDULED"
            assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 0
        finally:
            db.close()

        st = (await client.get(f"/api/consent/leads/{lead_id}/status")).json()
        assert st["email"]["granted"] is True
        assert st["email"]["selection"] == em_perm["selection"]
        assert st["email"]["permission_text"] == em_perm["permission_text"]
        assert st["email"]["permission_scope"] == "marketing_email"
        assert st["email"]["evidence_ref"] == "signed-em-101"
        assert st["whatsapp"]["granted"] is False


@pytest.mark.asyncio
async def test_manual_lead_whatsapp_only_permission_does_not_grant_email(env):
    app, TestingSession, _, _ = env
    wa_perm = _valid_perm("whatsapp", evidence_ref="signed-wa-202")
    async with _make_client(app) as client:
        resp = await client.post("/api/leads/", json={
            "lead_id": "manual_wa_only_01",
            "name": "WA Only Manual",
            "phone": "+919876543212",
            "email": "waonly@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
            "whatsapp_permission": wa_perm,
        })
        assert resp.status_code == 200
        body = resp.json()
        lead_id = body["id"]
        assert body["email_status"] == "SUPPRESSED"
        assert body["whatsapp_status"] == "QUEUED"

        db = TestingSession()
        try:
            wa_rec = db.query(models.LeadConsentRecord).filter_by(lead_id=lead_id, channel="whatsapp").one()
            assert wa_rec.consent_granted is True
            assert wa_rec.permission_scope == "marketing_whatsapp"
            assert wa_rec.evidence_reference == "signed-wa-202"
            assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead_id, channel="email").count() == 0
            assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count() == 0
            cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one()
            assert cq.status == "PENDING"
            assert cq.transport == "cloud_api"
        finally:
            db.close()


@pytest.mark.asyncio
async def test_manual_lead_both_permissions_auto_processed_with_mocks(env):
    app, TestingSession, _, _ = env
    async with _make_client(app) as client:
        resp = await client.post("/api/leads/", json={
            "lead_id": "manual_both_01",
            "name": "Both Channels Lead",
            "phone": "+919876543213",
            "email": "both@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
            "email_permission": _valid_perm("email", evidence_ref="ev-em-both"),
            "whatsapp_permission": _valid_perm("whatsapp", evidence_ref="ev-wa-both"),
        })
        assert resp.status_code == 200
        lead_id = resp.json()["id"]

    db = TestingSession()
    try:
        ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).one()
        cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one()
        assert ep.status == "SCHEDULED"
        assert cq.status == "PENDING"
        ep.scheduled_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=10)
        db.commit()
    finally:
        db.close()

    email_sched = EmailPacingScheduler()
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new_callable=AsyncMock, return_value=True) as mock_smtp, \
         patch("app.services.email_pacing_scheduler._email_service.get_last_outcome", return_value={"message_id": "<mock-smtp-1>", "status": "accepted"}):
        ok_em = await email_sched._process_email_task(ep, worker_id="test_em")
        assert ok_em is True
        mock_smtp.assert_awaited_once()

    wa_client_mock = MagicMock()
    wa_client_mock.send_template = AsyncMock(return_value={"status": "accepted", "wamid": "wamid.mock.both.001"})
    comm_q_svc = LeadCommunicationQueueService()
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_client_mock):
        ok_wa = await comm_q_svc._process_queue_item(cq, worker_id="test_wa")
        assert ok_wa is True
        wa_client_mock.send_template.assert_awaited_once()
        call_kw = wa_client_mock.send_template.call_args.kwargs
        assert call_kw["template_name"] == "aa_freshlead_welcome_v1"
        assert call_kw["language_code"] == "en_US"

    db = TestingSession()
    try:
        lead = db.query(models.Lead).filter_by(id=lead_id).one()
        assert lead.email_status == "SENT"
        assert lead.whatsapp_status == "SENT"
        assert db.query(models.LeadEmailFollowup).filter_by(lead_id=lead_id).count() >= 1
        assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_id).count() == 0
        cnt = FollowupScheduler.schedule_initial_followups(db, lead_id, datetime.now(tz=timezone.utc), "req_deliv_01")
        assert cnt > 0
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_payload,desc", [
    ({"email_permission": {"selection": True}}, "incomplete email grant"),
    ({"whatsapp_permission": _valid_perm("whatsapp", source="inferred")}, "fabricated source"),
    ({"email_permission": _valid_perm("email", scope="marketing_whatsapp")}, "cross-channel scope"),
    ({"whatsapp_permission": _valid_perm("whatsapp", evidence_ref="n/a")}, "placeholder evidence_ref"),
    ({"email_permission": _valid_perm("email", ts=_now_iso(120))}, "future timestamp"),
    ({"whatsapp_permission": _valid_perm("whatsapp", selection="maybe later")}, "ambiguous selection"),
    ({
        "permission_evidence": {
            "lead_source": "MANUAL",
            "channels": {
                "email": {"classification": "EXPLICIT_AGREEMENT", "source": "manual_form", "timestamp": _now_iso(-1)}
            }
        }
    }, "raw unverified permission_evidence"),
])
async def test_manual_lead_rejects_fabricated_or_incomplete_permission(env, bad_payload, desc):
    app, _, _, _ = env
    req = {
        "lead_id": f"manual_bad_{abs(hash(desc)) % 100000}",
        "name": "Bad Perm Lead",
        "phone": "+919876543214",
        "email": "bad@example.com",
        "source": "MANUAL",
        **bad_payload,
    }
    async with _make_client(app) as client:
        resp = await client.post("/api/leads/", json=req)
        assert resp.status_code == 422, f"Expected 422 for {desc}, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_revoked_permission_and_stale_grant_protection(env):
    app, TestingSession, _, _ = env
    t0 = _now_iso(-30)
    t_stale = _now_iso(-20)

    async with _make_client(app) as client:
        r1 = await client.post("/api/leads/", json={
            "lead_id": "manual_rev_01",
            "name": "Revoke Test Lead",
            "phone": "+919876543215",
            "email": "rev@example.com",
            "source": "MANUAL",
            "email_permission": _valid_perm("email", ts=t0, evidence_ref="ev-orig-em"),
            "whatsapp_permission": _valid_perm("whatsapp", ts=t0, evidence_ref="ev-orig-wa"),
        })
        assert r1.status_code == 200
        lead_id = r1.json()["id"]

        db = TestingSession()
        try:
            ConsentService.revoke_consent(db, lead_id, channel="whatsapp", reason="user_requested_stop", suppress_pending_queues=True)
            assert evaluate_lead_consent(db, db.query(models.Lead).get(lead_id), "whatsapp").allowed is False
            assert evaluate_lead_consent(db, db.query(models.Lead).get(lead_id), "email").allowed is True
        finally:
            db.close()

        r2 = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "whatsapp_permission": _valid_perm("whatsapp", ts=t_stale, evidence_ref="ev-stale-wa"),
        })
        assert r2.status_code == 200
        assert "whatsapp" in r2.json()["preserved_revocations"]

        db = TestingSession()
        try:
            lead = db.query(models.Lead).get(lead_id)
            assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
            assert evaluate_lead_consent(db, lead, "email").allowed is True
            assert FollowupScheduler.schedule_initial_followups(db, lead_id, datetime.now(tz=timezone.utc), "req_rev_fu") == 0
        finally:
            db.close()


@pytest.mark.asyncio
async def test_duplicate_manual_and_facebook_telecrm_ingestion(env):
    app, TestingSession, _, _ = env
    ts = _now_iso(-5)

    async with _make_client(app) as client:
        payload = {
            "lead_id": "manual_dup_01",
            "name": "Dup Lead",
            "phone": "+919876543216",
            "email": "dup@example.com",
            "source": "MANUAL",
            "email_permission": _valid_perm("email", ts=ts),
        }
        r1 = await client.post("/api/leads/", json=payload)
        r2 = await client.post("/api/leads/", json=payload)
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["id"] == r2.json()["id"]

        fb_raw = {
            "id": "fb_tc_norm_01",
            "status": "Fresh Lead",
            "fields": {
                "name": "FB Lead",
                "phone": "919876543217",
                "email": "fblead@example.com",
                "source": "Facebook Lead Ads",
                "fb_form_id": "form_fb_77",
                "leadgen_created_time": str(int(datetime.now(tz=timezone.utc).timestamp() * 1000)),
                "custom_fields": [
                    {
                        "name": "whatsapp_opt_in",
                        "permission_text": "Yes, send me updates on WhatsApp",
                        "values": ["Yes, I agree"],
                    }
                ],
                "consent_timestamp": ts,
            },
        }
        norm = TeleCRMSyncService()._normalise_lead(fb_raw)
        assert norm.source_normalized == "FACEBOOK"
        assert len(norm.permission_evidence["raw_form_questions"]) == 1
        assert norm.permission_evidence["channels"]["whatsapp"]["classification"] == "EXPLICIT_AGREEMENT"
        assert norm.permission_evidence["channels"]["whatsapp"]["source"] == "facebook_lead_form:form_fb_77"
        assert norm.permission_evidence["channels"]["email"]["classification"] == "MISSING"

        wh_body = json.dumps({"eventName": "lead_created", "data": fb_raw}).encode("utf-8")
        sig = hmac.new(b"test-secret", wh_body, hashlib.sha256).hexdigest()
        w1 = await client.post(
            "/api/webhooks/telecrm",
            content=wh_body,
            headers={"content-type": "application/json", "x-telecrm-signature": sig},
        )
        assert w1.status_code == 200
        assert w1.json()["action"] == "created"

        upd_raw = {
            "id": "fb_tc_norm_01",
            "status": "Fresh Lead",
            "fields": {"name": "FB Lead Renamed", "phone": "919876543217", "email": "fblead@example.com", "source": "Facebook Lead Ads"},
        }
        upd_body = json.dumps({"eventName": "lead_updated", "data": upd_raw}).encode("utf-8")
        upd_sig = hmac.new(b"test-secret", upd_body, hashlib.sha256).hexdigest()
        w2 = await client.post(
            "/api/webhooks/telecrm",
            content=upd_body,
            headers={"content-type": "application/json", "x-telecrm-signature": upd_sig},
        )
        assert w2.status_code == 200
        assert w2.json()["action"] == "updated"

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "fb_tc_norm_01")
        assert lead is not None
        assert lead.name == "FB Lead Renamed"
        assert lead.fb_form_id == "form_fb_77"
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
        assert evaluate_lead_consent(db, lead, "email").allowed is False
        assert lead.permission_evidence["channels"]["whatsapp"]["classification"] == "EXPLICIT_AGREEMENT"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_existing_lead_update_and_queue_retry_and_dedup(env):
    app, TestingSession, _, _ = env
    async with _make_client(app) as client:
        r = await client.post("/api/leads/", json={
            "lead_id": "manual_retry_01",
            "name": "Retry Lead",
            "phone": "+919876543218",
            "email": "retry@example.com",
            "source": "MANUAL",
        })
        assert r.status_code == 200
        lead_id = r.json()["id"]

        rp = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "whatsapp_permission": _valid_perm("whatsapp", evidence_ref="ev-wa-added-later"),
        })
        assert rp.status_code == 200
        assert rp.json()["queued"]["whatsapp_scheduled"] is True
        assert rp.json()["queued"]["email_scheduled"] is False

    db = TestingSession()
    try:
        cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one()
        assert cq.status == "PENDING"
    finally:
        db.close()

    wa_mock = MagicMock()
    wa_mock.send_template = AsyncMock(side_effect=[
        RuntimeError("transient network reset"),
        {"status": "accepted", "wamid": "wamid.retry.success.001"},
    ])
    svc = LeadCommunicationQueueService()
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_mock):
        res1 = await svc._process_queue_item(cq, worker_id="w_retry")
        assert res1 is False

        db = TestingSession()
        try:
            cq_after_fail = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one()
            assert cq_after_fail.status == "PENDING"
            assert cq_after_fail.attempts == 1
            ev_after_fail = (
                db.query(models.CommunicationEvent)
                .filter_by(lead_id=lead_id, channel="whatsapp", message_type="WELCOME_WHATSAPP")
                .order_by(models.CommunicationEvent.id.desc())
                .first()
            )
            assert ev_after_fail.delivery_status == "RETRY_QUEUED"
            cq_after_fail.next_eligible_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=1)
            db.commit()
        finally:
            db.close()

        res2 = await svc._process_queue_item(cq_after_fail, worker_id="w_retry")
        assert res2 is True

        res3 = await svc._process_queue_item(cq_after_fail, worker_id="w_retry")
        assert res3 is True
        assert wa_mock.send_template.await_count == 2

    db = TestingSession()
    try:
        lead = db.query(models.Lead).filter_by(id=lead_id).one()
        assert lead.whatsapp_status == "SENT"
        assert lead.email_status == "SUPPRESSED"
        ev_sent = (
            db.query(models.CommunicationEvent)
            .filter_by(lead_id=lead_id, channel="whatsapp", message_type="WELCOME_WHATSAPP")
            .order_by(models.CommunicationEvent.id.desc())
            .first()
        )
        assert ev_sent.wamid == "wamid.retry.success.001"
        assert ev_sent.template_name == "aa_freshlead_welcome_v1"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_manual_consent_no_auto_schedule_and_explicit_reevaluate(env):
    app, TestingSession, _, _ = env
    ts = _now_iso(-15)

    # Create a lead without consent (mirrors lead 143: UNAVAILABLE_PENDING_REVIEW)
    async with _make_client(app) as client:
        r = await client.post("/api/leads/", json={
            "lead_id": "6b329756851f7dc6526a5bfa_test",
            "name": "Pending Review Lead",
            "phone": "+919876543220",
            "email": "pendingreview@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
        })
        assert r.status_code == 200
        lead_id = r.json()["id"]

        # Seed previously suppressed CommunicationEvent rows (must remain preserved!)
        db = TestingSession()
        try:
            em_supp = crud.create_initial_communication_event(
                db,
                lead_id=lead_id,
                channel="email",
                message_type="WELCOME_EMAIL",
                recipient="pendingreview@example.com",
                message="Suppressed welcome email",
                delivery_status="SUPPRESSED",
            )
            em_supp.failure_reason = "consent_evidence_unavailable_pending_review"
            em_supp.suppression_reason = "consent_evidence_unavailable_pending_review"
            wa_supp = crud.create_initial_communication_event(
                db,
                lead_id=lead_id,
                channel="whatsapp",
                message_type="WELCOME_WHATSAPP",
                recipient="+919876543220",
                message="Suppressed welcome whatsapp",
                delivery_status="SUPPRESSED",
            )
            wa_supp.failure_reason = "consent_evidence_unavailable_pending_review"
            wa_supp.suppression_reason = "consent_evidence_unavailable_pending_review"
            db.commit()
            em_supp_id, wa_supp_id = em_supp.id, wa_supp.id
            em_supp_count_before = db.query(models.CommunicationEvent).filter_by(
                lead_id=lead_id, channel="email", delivery_status="SUPPRESSED"
            ).count()
            wa_supp_count_before = db.query(models.CommunicationEvent).filter_by(
                lead_id=lead_id, channel="whatsapp", delivery_status="SUPPRESSED"
            ).count()
        finally:
            db.close()

        # Record Email-only Granted consent with auto_schedule=False and evidence_notes
        em_perm = _valid_perm("email", ts=ts, evidence_ref="ticket-143-em", source="verified_email_reply")
        em_perm["evidence_notes"] = "Lead replied confirming email updates on 2026-12-28."
        rp_em = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "auto_schedule": False,
            "email_permission": em_perm,
        })
        assert rp_em.status_code == 200
        body_em = rp_em.json()
        assert body_em["auto_schedule"] is False
        assert body_em["queued"]["email_scheduled"] is False
        assert body_em["queued"]["whatsapp_scheduled"] is False
        assert body_em["consent_summary"]["email"]["granted"] is True
        assert body_em["consent_summary"]["email"]["evidence_notes"] == "Lead replied confirming email updates on 2026-12-28."
        assert body_em["consent_summary"]["whatsapp"]["granted"] is False

        # Record WhatsApp Denied consent independently with auto_schedule=False
        wa_perm = _valid_perm(
            "whatsapp",
            selection="denied",
            ts=ts,
            evidence_ref="ticket-143-wa",
            source="recorded_phone_call",
            text="Lead explicitly declined WhatsApp marketing messages on call.",
        )
        rp_wa = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "auto_schedule": False,
            "whatsapp_permission": wa_perm,
        })
        assert rp_wa.status_code == 200
        assert rp_wa.json()["consent_summary"]["whatsapp"]["granted"] is False
        assert rp_wa.json()["consent_summary"]["whatsapp"]["status"] == "DENIED"
        assert rp_wa.json()["consent_summary"]["email"]["granted"] is True

        # Ensure NOTHING was queued in pacing or WhatsApp comm queues
        db = TestingSession()
        try:
            assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count() == 0
            assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 0
        finally:
            db.close()

        # Run explicit, auditable eligibility reevaluation
        re_resp = await client.post(f"/api/leads/{lead_id}/eligibility/reevaluate", json={
            "requested_by": "ops_reviewer@analyticsavenue.in",
            "reason": "Post manual consent capture audit",
        })
        assert re_resp.status_code == 200
        re_body = re_resp.json()
        assert re_body["auto_resent"] is False
        assert re_body["messages_queued"] is False
        assert re_body["audit_log_id"] is not None
        assert re_body["email"]["eligibility_status"] == "ELIGIBLE"
        assert re_body["email"]["eligible"] is True
        assert re_body["email"]["previously_suppressed_events"] == em_supp_count_before
        assert re_body["whatsapp"]["eligibility_status"] == "DENIED"
        assert re_body["whatsapp"]["eligible"] is False
        assert re_body["whatsapp"]["previously_suppressed_events"] == wa_supp_count_before

        # Verify suppressed events remain intact and AuditLog row was persisted
        db = TestingSession()
        try:
            assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count() == 0
            assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 0
            assert db.query(models.CommunicationEvent).filter_by(id=em_supp_id).one().delivery_status == "SUPPRESSED"
            assert db.query(models.CommunicationEvent).filter_by(id=wa_supp_id).one().delivery_status == "SUPPRESSED"
            audit = db.query(models.AuditLog).filter_by(id=re_body["audit_log_id"]).one()
            assert audit.event_type == "ELIGIBILITY_REEVALUATED"
            assert audit.lead_id == lead_id
            assert audit.details["requested_by"] == "ops_reviewer@analyticsavenue.in"
            assert audit.details["auto_resent"] is False
            assert audit.details["messages_queued"] is False
        finally:
            db.close()

        # 404 check for non-existent lead
        r_404 = await client.post("/api/leads/999999/eligibility/reevaluate")
        assert r_404.status_code == 404


@pytest.mark.asyncio
async def test_manual_consent_respects_opt_out_and_already_sent_in_reevaluate(env):
    app, TestingSession, _, _ = env
    ts = _now_iso(-10)

    async with _make_client(app) as client:
        r = await client.post("/api/leads/", json={
            "lead_id": "manual_optout_reeval_01",
            "name": "Opted Out Lead",
            "phone": "+919876543221",
            "email": "optoutreeval@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
        })
        assert r.status_code == 200
        lead_id = r.json()["id"]

        db = TestingSession()
        try:
            ConsentService.record_channel_unsubscribe(db, lead_id, "email", reason="user_unsubscribed")
            crud.create_initial_communication_event(
                db,
                lead_id=lead_id,
                channel="whatsapp",
                message_type="WELCOME_WHATSAPP",
                recipient="+919876543221",
                message="Already sent welcome",
                delivery_status="SENT",
            )
        finally:
            db.close()

        # Attempting to grant opted-out email must be blocked and preserved
        rp = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "auto_schedule": False,
            "email_permission": _valid_perm("email", ts=ts, evidence_ref="ev-attempt-optout"),
            "whatsapp_permission": _valid_perm("whatsapp", ts=ts, evidence_ref="ev-wa-sent"),
        })
        assert rp.status_code == 200
        body = rp.json()
        assert "email" in body["blocked_by_opt_out"]
        assert body["consent_summary"]["email"]["granted"] is False
        assert body["queued"]["email_scheduled"] is False
        assert body["queued"]["whatsapp_scheduled"] is False

        re_resp = await client.post(f"/api/leads/{lead_id}/eligibility/reevaluate")
        assert re_resp.status_code == 200
        re_body = re_resp.json()
        assert re_body["email"]["eligibility_status"] == "OPTED_OUT"
        assert re_body["email"]["eligible"] is False
        assert re_body["whatsapp"]["eligibility_status"] == "ALREADY_SENT"
        assert re_body["whatsapp"]["eligible"] is False
        assert re_body["auto_resent"] is False
        assert re_body["messages_queued"] is False
