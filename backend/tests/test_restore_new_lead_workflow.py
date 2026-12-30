"""
Comprehensive tests for restoring the automatic new-lead communication workflow
while preserving channel-specific permission, opt-out, and messaging safeguards.

Covers all 10 required scenarios:
1. New manual lead with valid documented channel permissions.
2. New TeleCRM lead with valid documented channel permissions (including nested
   fields.custom_fields, form_data, meta, and facebook containers).
3. Missing permission evidence (fail-closed suppression, no follow-ups).
4. Email permission present but WhatsApp permission absent.
5. WhatsApp permission present but email permission absent.
6. Duplicate TeleCRM polling & partial update preserving nested consent provenance.
7. Opt-out suppression (including blocking manual grant over active opt-out).
8. Meta template delivery and webhook status updates (aa_freshlead_welcome_v1 / en_US).
9. Follow-ups (INITIAL_5M, INITIAL_30M, INITIAL_1H, INITIAL_6H) scheduled ONLY after DELIVERED.
10. Internal CRM group notification independent of customer-channel eligibility.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.api import consent as consent_api
from app.api import leads as leads_api
from app.api import whatsapp_cloud
from app.config import settings
from app.database import Base, get_db
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.historical_telecrm_campaign_service import HistoricalTeleCRMCampaignService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.telecrm_service import NormalisedLead


def _iso(offset_minutes: int = -10) -> str:
    return (datetime.now(tz=timezone.utc) + timedelta(minutes=offset_minutes)).isoformat()


def _valid_perm(channel: str, *, ts: str | None = None, evidence_ref: str = "form-ref-101", notes: str | None = None):
    payload = {
        "selection": "Yes, I agree",
        "permission_text": f"I explicitly agree to receive Analytics Avenue {channel} updates.",
        "source": f"verified_{channel}_form",
        "timestamp": ts or _iso(-15),
        "scope": f"marketing_{channel}",
        "evidence_ref": evidence_ref,
        "recorded_by": "qa_operator",
    }
    if notes is not None:
        payload["evidence_notes"] = notes
    return payload


@pytest.fixture
def env(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True)
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(settings, "INITIAL_SYNC_SKIP_COMMUNICATION", False)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "crm@example.com")

    app = FastAPI()
    app.include_router(leads_api.router, prefix="/api")
    app.include_router(consent_api.router, prefix="/api")

    def _override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_db

    fake_queue = MagicMock()
    fake_queue.pushed = []
    fake_queue._customer_queue = []
    fake_queue._crm_queue = []
    fake_queue._priority_queue = []
    fake_queue._active_customer_event_ids = set()

    def _push(task_type, payload, request_id, priority=None):
        fake_queue.pushed.append((task_type, payload, request_id, priority))
        return True

    fake_queue.push.side_effect = _push
    fake_queue.get_live_customer_event_ids.return_value = set()
    fake_queue.get_candidate_queue_depth.return_value = 0
    fake_queue.get_crm_queue_depth.return_value = 0
    fake_queue.get_queue_depth.return_value = 0

    fake_notif = MagicMock()
    fake_notif.enqueue_notification_in_tx.return_value = MagicMock(id=1)
    fake_notif.dispatch_for_lead_now = AsyncMock(return_value=True)

    fake_email_sched = MagicMock()
    fake_email_sched.enqueued = []

    def _enqueue_email(lead_id, req_id, anchor_time=None):
        db = TestingSession()
        try:
            ep = crud.enqueue_email_pacing_task(db, lead_id, req_id, anchor_time=anchor_time)
            fake_email_sched.enqueued.append((lead_id, req_id))
            return ep
        finally:
            db.close()

    fake_email_sched.enqueue_lead.side_effect = _enqueue_email

    fake_comm_q = MagicMock()
    fake_comm_q.enqueued = []

    def _enqueue_wa(lead_id, corr_id, **kwargs):
        db = TestingSession()
        try:
            q = crud.enqueue_lead_communication(
                db, lead_id, corr_id,
                next_eligible_send_at=kwargs.get("next_eligible_send_at"),
                priority=kwargs.get("priority", 1),
            )
            fake_comm_q.enqueued.append((lead_id, corr_id))
            return q
        finally:
            db.close()

    fake_comm_q.enqueue_lead.side_effect = _enqueue_wa

    try:
        with (
            patch("app.database.SessionLocal", TestingSession),
            patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession),
            patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession),
            patch("app.services.lead_communication_queue.SessionLocal", TestingSession),
            patch("app.api.whatsapp_cloud.SessionLocal", TestingSession),
            patch("app.services.outbound_queue.get_outbound_queue", return_value=fake_queue),
            patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler", return_value=fake_notif),
            patch("app.services.email_pacing_scheduler.get_email_pacing_scheduler", return_value=fake_email_sched),
            patch("app.services.lead_communication_queue.get_lead_comm_queue_service", return_value=fake_comm_q),
            patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", new=AsyncMock()),
            patch("app.services.lead_sync_scheduler.manager.send_lead_update", new=AsyncMock()),
            patch("app.websocket_manager.manager.send_new_lead_event", new=AsyncMock()),
            patch("app.websocket_manager.manager.send_lead_update", new=AsyncMock()),
            patch("app.websocket_manager.manager.broadcast", new=AsyncMock()),
        ):
            yield app, TestingSession, fake_queue, fake_notif, fake_email_sched, fake_comm_q
    finally:
        engine.dispose()


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_1_manual_lead_with_valid_permissions_auto_schedules_both(env):
    app, TestingSession, _, fake_notif, fake_email_sched, fake_comm_q = env
    ts = _iso(-20)
    async with _client(app) as client:
        resp = await client.post("/api/leads/", json={
            "lead_id": "man_both_001",
            "name": "Priya Nair",
            "phone": "+919876543210",
            "email": "priya@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
            "email_permission": _valid_perm("email", ts=ts, evidence_ref="em-form-001", notes="Signed email box"),
            "whatsapp_permission": _valid_perm("whatsapp", ts=ts, evidence_ref="wa-form-001", notes="Signed WA box"),
        })
        assert resp.status_code == 200
        lead_id = resp.json()["id"]

        consent_resp = await client.get(f"/api/consent/leads/{lead_id}/status")
        assert consent_resp.status_code == 200
        cs = consent_resp.json()
        assert cs["email"]["granted"] is True
        assert cs["email"]["evidence_ref"] == "em-form-001"
        assert cs["email"]["evidence_notes"] == "Signed email box"
        assert cs["whatsapp"]["granted"] is True
        assert cs["whatsapp"]["evidence_ref"] == "wa-form-001"
        assert cs["whatsapp"]["evidence_notes"] == "Signed WA box"

    assert fake_notif.dispatch_for_lead_now.await_count == 1
    assert len(fake_email_sched.enqueued) == 1
    assert len(fake_comm_q.enqueued) == 1

    db = TestingSession()
    try:
        wa_ev = db.query(models.CommunicationEvent).filter_by(
            lead_id=lead_id, channel="whatsapp", message_type="WELCOME_WHATSAPP"
        ).first()
        assert wa_ev is not None
        assert wa_ev.template_name == "aa_freshlead_welcome_v1"
        assert wa_ev.delivery_status == "QUEUED"
        em_q = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).first()
        assert em_q is not None and em_q.status == "SCHEDULED"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_2_telecrm_lead_with_nested_custom_fields_and_form_data_provenance(env):
    """Regression test: valid permission provenance nested in fields.custom_fields or form_data must map."""
    _, TestingSession, fake_queue, fake_notif, fake_email_sched, _ = env
    ts = _iso(-15)
    raw_nested = {
        "id": "tc_nested_001",
        "status": "Fresh Lead",
        "fields": {
            "name": "Karthik Raj",
            "phone": "+919876543211",
            "email": "karthik@example.com",
            "source": "Facebook Ads",
            "created_on": ts,
            "custom_fields": {
                "email_opt_in": True,
                "email_consent_source": "web_landing_form_v3",
                "email_consent_timestamp": ts,
                "email_evidence_ref": "cf-em-901",
                "whatsapp_opt_in": "Yes, I agree",
                "whatsapp_consent_source": "facebook_lead_form:778899",
                "whatsapp_consent_timestamp": ts,
                "whatsapp_evidence_ref": "cf-wa-902",
            },
        },
    }
    nlead = NormalisedLead(
        lead_id="tc_nested_001",
        name="Karthik Raj",
        phone="+919876543211",
        email="karthik@example.com",
        status="Fresh Lead",
        source="Facebook Ads",
        created_at=datetime.fromisoformat(ts),
        raw_payload=raw_nested,
    )
    sched = LeadSyncScheduler()
    is_new = await sched._process_lead(nlead)
    assert is_new is True
    assert fake_notif.dispatch_for_lead_now.await_count == 1
    assert len(fake_email_sched.enqueued) == 1
    wa_pushes = [p for p in fake_queue.pushed if p[0] == "whatsapp" and p[1].get("welcome_whatsapp")]
    assert len(wa_pushes) == 1
    assert wa_pushes[0][1]["template_name"] == "aa_freshlead_welcome_v1"
    assert wa_pushes[0][1]["language_code"] == "en_US"

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_nested_001")
        recs = db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id).all()
        by_ch = {r.channel: r for r in recs}
        assert set(by_ch.keys()) == {"email", "whatsapp"}
        assert by_ch["email"].consent_granted is True
        assert by_ch["email"].consent_source == "web_landing_form_v3"
        assert by_ch["email"].evidence_reference == "cf-em-901"
        assert by_ch["whatsapp"].consent_granted is True
        assert by_ch["whatsapp"].consent_source == "facebook_lead_form:778899"
        assert by_ch["whatsapp"].evidence_reference == "cf-wa-902"

        # Verify evaluate_channel_consent directly against raw_data without DB record also works
        ev_em = HistoricalTeleCRMCampaignService.evaluate_channel_consent(None, lead, "email", require_provenance=True)
        ev_wa = HistoricalTeleCRMCampaignService.evaluate_channel_consent(None, lead, "whatsapp", require_provenance=True)
        assert ev_em.granted is True and ev_em.evidence_ref == "cf-em-901"
        assert ev_wa.granted is True and ev_wa.evidence_ref == "cf-wa-902"
    finally:
        db.close()

    # Also test form_data / meta / facebook nesting
    ts2 = _iso(-12)
    raw_meta = {
        "id": "tc_meta_002",
        "status": "Fresh Lead",
        "fields": {"name": "Meera S", "phone": "+919876543212", "email": "meera@example.com", "source": "Facebook"},
        "form_data": {"email_consent": True, "whatsapp_consent": True, "form_submitted_at": ts2},
        "meta": {"consent_source": "meta_instant_form:555", "evidence_ref": "meta-ev-555"},
    }
    nlead2 = NormalisedLead(
        lead_id="tc_meta_002",
        name="Meera S",
        phone="+919876543212",
        email="meera@example.com",
        status="Fresh Lead",
        source="Facebook",
        created_at=datetime.fromisoformat(ts2),
        raw_payload=raw_meta,
    )
    assert await sched._process_lead(nlead2) is True
    db = TestingSession()
    try:
        lead2 = crud.get_lead_by_external_id(db, "tc_meta_002")
        assert evaluate_lead_consent(db, lead2, "email").allowed is True
        assert evaluate_lead_consent(db, lead2, "whatsapp").allowed is True
        assert evaluate_lead_consent(db, lead2, "email").consent_source == "meta_instant_form:555"
        assert evaluate_lead_consent(db, lead2, "whatsapp").evidence_ref == "meta-ev-555"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_3_missing_permission_evidence_suppresses_customers_and_sends_internal_notif(env):
    """Matches production lead #151 behavior: fail-closed with clear suppression reason."""
    app, TestingSession, fake_queue, fake_notif, fake_email_sched, _ = env
    ts = _iso(-10)
    nlead = NormalisedLead(
        lead_id="tc_missing_151",
        name="No Consent Lead",
        phone="+919876543213",
        email="noconsent@example.com",
        status="Fresh Lead",
        source="TeleCRM",
        created_at=datetime.fromisoformat(ts),
        raw_payload={"id": "tc_missing_151", "fields": {"name": "No Consent Lead", "phone": "+919876543213", "email": "noconsent@example.com"}},
    )
    sched = LeadSyncScheduler()
    assert await sched._process_lead(nlead) is True

    # Scenario 10: internal CRM notification still sent independently
    assert fake_notif.dispatch_for_lead_now.await_count == 1
    assert len(fake_email_sched.enqueued) == 0
    assert [p for p in fake_queue.pushed if p[0] == "whatsapp" and p[1].get("welcome_whatsapp")] == []

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_missing_151")
        assert lead.email_status == "SUPPRESSED"
        assert lead.whatsapp_status == "SUPPRESSED"
        assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead.id).count() == 0
        lead_id = lead.id
    finally:
        db.close()

    async with _client(app) as client:
        cs = (await client.get(f"/api/consent/leads/{lead_id}/status")).json()
        assert cs["email"]["status"] == "UNAVAILABLE_PENDING_REVIEW"
        assert cs["email"]["reason"] == "consent_evidence_unavailable_pending_review"
        assert cs["email"]["classification"] == "MISSING"
        assert cs["whatsapp"]["status"] == "UNAVAILABLE_PENDING_REVIEW"
        assert cs["whatsapp"]["reason"] == "consent_evidence_unavailable_pending_review"
        assert cs["whatsapp"]["classification"] == "MISSING"


@pytest.mark.asyncio
async def test_4_email_permission_only_suppresses_whatsapp(env):
    app, _, _, fake_notif, fake_email_sched, fake_comm_q = env
    async with _client(app) as client:
        resp = await client.post("/api/leads/", json={
            "lead_id": "man_em_only",
            "name": "Email Only",
            "phone": "+919876543214",
            "email": "emailonly@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
            "email_permission": _valid_perm("email"),
        })
        assert resp.status_code == 200
        body = resp.json()
        assert body["email_status"] == "SCHEDULED"
        assert body["whatsapp_status"] == "SUPPRESSED"

    assert fake_notif.dispatch_for_lead_now.await_count == 1
    assert len(fake_email_sched.enqueued) == 1
    assert len(fake_comm_q.enqueued) == 0


@pytest.mark.asyncio
async def test_5_whatsapp_permission_only_suppresses_email(env):
    app, _, _, fake_notif, fake_email_sched, fake_comm_q = env
    async with _client(app) as client:
        resp = await client.post("/api/leads/", json={
            "lead_id": "man_wa_only",
            "name": "WA Only",
            "phone": "+919876543215",
            "email": "waonly@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
            "whatsapp_permission": _valid_perm("whatsapp"),
        })
        assert resp.status_code == 200
        body = resp.json()
        assert body["email_status"] == "SUPPRESSED"
        assert body["whatsapp_status"] == "QUEUED"

    assert fake_notif.dispatch_for_lead_now.await_count == 1
    assert len(fake_email_sched.enqueued) == 0
    assert len(fake_comm_q.enqueued) == 1


@pytest.mark.asyncio
async def test_6_duplicate_telecrm_polling_and_partial_update_preserves_nested_consent(env):
    _, TestingSession, fake_queue, _, fake_email_sched, _ = env
    ts = _iso(-15)
    raw_initial = {
        "id": "tc_dup_001",
        "status": "Fresh Lead",
        "fields": {
            "name": "Arun Kumar",
            "phone": "+919876543216",
            "email": "arun@example.com",
            "source": "Website",
            "custom_fields": {
                "email_consent": True,
                "whatsapp_consent": True,
                "consent_source": "website_form_v2",
                "consent_timestamp": ts,
            },
        },
    }
    nlead1 = NormalisedLead(
        lead_id="tc_dup_001", name="Arun Kumar", phone="+919876543216", email="arun@example.com",
        status="Fresh Lead", source="Website", created_at=datetime.fromisoformat(ts), raw_payload=raw_initial,
    )
    sched = LeadSyncScheduler()
    assert await sched._process_lead(nlead1) is True
    # Duplicate identical poll
    assert await sched._process_lead(nlead1) is False
    # Partial update omitting fields.custom_fields
    nlead_partial = NormalisedLead(
        lead_id="tc_dup_001", name="Arun Kumar Updated", phone="+919876543216", email="arun@example.com",
        status="Fresh Lead", source="Website", created_at=datetime.fromisoformat(ts),
        raw_payload={"id": "tc_dup_001", "status": "Fresh Lead", "fields": {"name": "Arun Kumar Updated", "phone": "+919876543216", "email": "arun@example.com"}},
    )
    assert await sched._process_lead(nlead_partial) is False

    wa_pushes = [p for p in fake_queue.pushed if p[0] == "whatsapp" and p[1].get("welcome_whatsapp")]
    assert len(wa_pushes) == 1
    assert len(fake_email_sched.enqueued) == 1

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_dup_001")
        assert lead.data["fields"]["custom_fields"]["consent_source"] == "website_form_v2"
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
        assert evaluate_lead_consent(db, lead, "email").allowed is True
    finally:
        db.close()


@pytest.mark.asyncio
async def test_7_and_10_opt_out_blocks_manual_grant_but_internal_notif_remains_independent(env):
    app, TestingSession, _, fake_notif, fake_email_sched, fake_comm_q = env
    async with _client(app) as client:
        r = await client.post("/api/leads/", json={
            "lead_id": "man_optout_001",
            "name": "Opted Out Lead",
            "phone": "+919876543217",
            "email": "optout@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
        })
        assert r.status_code == 200
        lead_id = r.json()["id"]
        # Internal notification sent even when customer channels are suppressed
        assert fake_notif.dispatch_for_lead_now.await_count == 1

        db = TestingSession()
        try:
            ConsentService.record_opt_out(db, lead_id, opt_out_type="global", reason="candidate_replied_stop")
        finally:
            db.close()

        # Attempt to record affirmative grants over an active global opt-out
        perm_resp = await client.post(f"/api/leads/{lead_id}/permissions", json={
            "email_permission": _valid_perm("email", evidence_ref="late-em-1"),
            "whatsapp_permission": _valid_perm("whatsapp", evidence_ref="late-wa-1"),
        })
        assert perm_resp.status_code == 200
        body = perm_resp.json()
        assert set(body["blocked_by_opt_out"]) == {"email", "whatsapp"}
        assert body["queued"]["email_scheduled"] is False
        assert body["queued"]["whatsapp_scheduled"] is False
        assert body["consent_summary"]["email"]["granted"] is False
        assert body["consent_summary"]["whatsapp"]["granted"] is False
        assert len(fake_email_sched.enqueued) == 0
        assert len(fake_comm_q.enqueued) == 0


@pytest.mark.asyncio
async def test_8_and_9_meta_webhook_delivery_and_followups_strictly_after_delivered(env):
    app, TestingSession, _, _, _, _ = env
    async with _client(app) as client:
        r = await client.post("/api/leads/", json={
            "lead_id": "man_meta_fu_001",
            "name": "Webhook Lead",
            "phone": "+919876543218",
            "email": "webhook@example.com",
            "status": "Fresh Lead",
            "source": "MANUAL",
            "whatsapp_permission": _valid_perm("whatsapp", evidence_ref="wa-meta-001"),
        })
        assert r.status_code == 200
        lead_id = r.json()["id"]

    wamid = "wamid.TEST.RESTORE.001"
    db = TestingSession()
    try:
        ev = db.query(models.CommunicationEvent).filter_by(
            lead_id=lead_id, channel="whatsapp", message_type="WELCOME_WHATSAPP"
        ).first()
        assert ev is not None
        assert ev.template_name == "aa_freshlead_welcome_v1"
        ev.wamid = wamid
        ev.delivery_status = "SENT"
        ev.provider_status = "accepted"
        lead = crud.get_lead(db, lead_id)
        lead.whatsapp_status = "SENT"
        lead.welcome_whatsapp_sent = True
        db.commit()
    finally:
        db.close()

    # Meta "sent" webhook must NOT schedule follow-ups
    whatsapp_cloud._dispatch_status_update(
        {"id": wamid, "status": "sent", "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())), "recipient_id": "919876543218"},
        "req_sent",
    )
    db = TestingSession()
    try:
        assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_id).count() == 0
    finally:
        db.close()

    # Meta "delivered" webhook MUST confirm DELIVERED and schedule all 4 initial follow-ups
    deliv_ts = int(datetime.now(tz=timezone.utc).timestamp())
    whatsapp_cloud._dispatch_status_update(
        {"id": wamid, "status": "delivered", "timestamp": str(deliv_ts), "recipient_id": "919876543218"},
        "req_delivered",
    )
    # Duplicate "delivered" webhook must NOT duplicate follow-ups
    whatsapp_cloud._dispatch_status_update(
        {"id": wamid, "status": "delivered", "timestamp": str(deliv_ts), "recipient_id": "919876543218"},
        "req_delivered_dup",
    )
    # Meta "read" webhook advances status to READ without duplicating follow-ups
    whatsapp_cloud._dispatch_status_update(
        {"id": wamid, "status": "read", "timestamp": str(deliv_ts + 5), "recipient_id": "919876543218"},
        "req_read",
    )

    db = TestingSession()
    try:
        ev = db.query(models.CommunicationEvent).filter_by(wamid=wamid).first()
        assert ev.delivery_status == "READ"
        assert ev.delivered_at is not None
        assert ev.read_at is not None
        lead = crud.get_lead(db, lead_id)
        assert lead.whatsapp_status == "READ"
        assert lead.workflow_stage == "FOLLOWUP_ACTIVE"
        fus = db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_id).all()
        assert {f.followup_type for f in fus} == {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}
        assert len(fus) == 4
    finally:
        db.close()
