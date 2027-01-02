"""
Focused verification tests for:
  - TASK 1: Scoped dry-run & safe cleanup of test lead 172 (6b39034325f24c709cf8c42e, "new lead test")
            with audit preservation, opt-out preservation, and TeleCRM reimport prevention.
  - TASK 2: Unified automatic onboarding pipeline for both MANUAL and FACEBOOK incoming leads:
            automatic CRM group notification, welcome email, automatic authorization resolution,
            immediate aa_freshlead_welcome_v1 dispatch to the lead's own phone, zero redundant
            manual/email confirmation for already-authorized leads, duplicate prevention, and
            opt-out preservation.
  - TASK 3: Mocked Meta API acceptance, delivery webhook reconciliation, and timeline accuracy.
"""

from __future__ import annotations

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
from app.api import leads as leads_api
from app.api import webhooks as webhooks_api
from app.api.whatsapp_cloud import _dispatch_status_update
from app.config import settings
from app.database import Base, get_db
from app.scripts.cleanup_test_lead_172 import (
    DEFAULT_EXTERNAL_ID,
    DEFAULT_LEAD_DB_ID,
    DEFAULT_LEAD_NAME,
    inspect_and_cleanup_test_lead,
)
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.telecrm_service import TeleCRMSyncService


def _iso(offset_minutes: int = -10) -> str:
    return (datetime.now(tz=timezone.utc) + timedelta(minutes=offset_minutes)).replace(microsecond=0).isoformat()


@pytest.fixture
def test_env(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)

    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "ENQUIRY_RESPONSE_EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "ENQUIRY_RESPONSE_WHATSAPP_ENABLED", True)
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True)
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_DISPATCH_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(settings, "TELECRM_ENABLED", True)
    monkeypatch.setattr(settings, "TELECRM_ACCESS_TOKEN", "test-telecrm-token")
    monkeypatch.setattr(settings, "TELECRM_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "TELECRM_ENTERPRISE_ID", "ent_test")
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "cloud_api")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "123456789012345")
    monkeypatch.setattr(settings, "WHATSAPP_CLOUD_ACCESS_TOKEN", "mock-meta-token")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.mock.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-secret")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS", "[]")
    monkeypatch.setattr(settings, "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS", "[]")

    app = FastAPI()
    app.include_router(leads_api.router, prefix="/api")
    app.include_router(webhooks_api.router)

    def _override_db():
        s = TestingSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_db
    crm_notif_dispatch = AsyncMock(return_value=True)

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.api.webhooks.SessionLocal", TestingSession), \
         patch("app.api.whatsapp_cloud.SessionLocal", TestingSession), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TestingSession), \
         patch("app.services.greeting_service.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", crm_notif_dispatch), \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock):
        db = TestingSession()
        db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
        db.commit()
        db.close()
        yield app, TestingSession, crm_notif_dispatch


def _seed_test_lead_172(db, *, opted_out: bool = False, revoked_consent: bool = False):
    now_utc = datetime.now(tz=timezone.utc)
    target = models.Lead(
        id=DEFAULT_LEAD_DB_ID,
        lead_id=DEFAULT_EXTERNAL_ID,
        name=DEFAULT_LEAD_NAME,
        phone="919840000172",
        email="test172@example.com",
        status="Fresh Lead",
        source="TeleCRM",
        source_normalized="UNKNOWN",
        historical_import=False,
        communication_pending=True,
        opted_out=opted_out,
        whatsapp_opted_out=opted_out,
        workflow_stage="CRM_RECEIVED",
        email_status="SCHEDULED",
        whatsapp_status="QUEUED",
    )
    other = models.Lead(
        id=173,
        lead_id="unrelated_lead_173",
        name="Real Candidate",
        phone="919840000173",
        email="real173@example.com",
        status="Fresh Lead",
        source="Facebook",
        source_normalized="FACEBOOK",
        historical_import=False,
    )
    db.add_all([target, other])
    db.flush()

    db.add_all([
        models.LeadCommunicationQueue(
            lead_id=172, correlation_id="notif_greeting_172", status="PENDING", scheduled_at=now_utc
        ),
        models.LeadCommunicationQueue(
            lead_id=173, correlation_id="notif_greeting_173", status="PENDING", scheduled_at=now_utc
        ),
        models.EmailPacingQueue(
            lead_id=172, correlation_id="email_172", status="SCHEDULED", scheduled_send_at=now_utc
        ),
        models.LeadGroupNotificationQueue(
            lead_id=172, crm_lead_id=DEFAULT_EXTERNAL_ID, status="PENDING"
        ),
        models.LeadFollowupSchedule(
            lead_id=172,
            followup_type="INITIAL_5M",
            scheduled_at=now_utc + timedelta(minutes=5),
            status="PENDING",
            idempotency_key="fu_172_5m",
        ),
        models.LeadEmailFollowup(
            lead_id=172,
            stage=0,
            template_name="First Awareness",
            scheduled_at=now_utc + timedelta(minutes=10),
            status="pending",
        ),
        models.JobLock(lock_key="lead_comm_lock_172"),
        models.JobLock(lock_key=f"telecrm_ingest_{DEFAULT_EXTERNAL_ID}"),
        models.JobLock(lock_key="lead_comm_lock_173"),
        models.AuditLog(event_type="PRIOR_AUDIT_172", lead_id=172, phone="919840000172", details={"keep": True}),
        models.CommunicationEvent(
            lead_id=172,
            channel="crm_group",
            message_type="CRM_NOTIFICATION",
            delivery_status="SENT",
            message="Initial CRM notif",
        ),
    ])
    if revoked_consent:
        db.add(models.LeadConsentRecord(
            lead_id=172,
            channel="whatsapp",
            consent_granted=False,
            consent_source="inbound_stop",
            consent_timestamp=now_utc - timedelta(minutes=30),
            revoked_at=now_utc - timedelta(minutes=30),
            evidence_reference="stop_msg_172",
        ))
    db.commit()


def test_cleanup_lead_172_dry_run_is_readonly_and_scoped(test_env):
    _, TestingSession, _ = test_env
    db = TestingSession()
    try:
        _seed_test_lead_172(db)
        res = inspect_and_cleanup_test_lead(db, apply=False)
        assert res["status"] == "dry_run"
        assert res["target_lead"]["id"] == 172
        assert res["target_lead"]["lead_id"] == DEFAULT_EXTERNAL_ID
        assert len(res["pending_jobs_scoped_to_lead"]["lead_communication_queue"]) == 1
        assert len(res["pending_jobs_scoped_to_lead"]["email_pacing_queue"]) == 1
        assert len(res["pending_jobs_scoped_to_lead"]["lead_group_notification_queue"]) == 1
        assert len(res["pending_jobs_scoped_to_lead"]["lead_followup_schedule"]) == 1
        assert len(res["pending_jobs_scoped_to_lead"]["lead_email_followups"]) == 1
        assert sorted(res["pending_jobs_scoped_to_lead"]["job_locks"]) == [
            "lead_comm_lock_172",
            f"telecrm_ingest_{DEFAULT_EXTERNAL_ID}",
        ]
        assert res["telecrm_reimport_analysis"]["archive_mode_prevents_reimport"] is True
        # Zero DB mutations during dry-run
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=172).one().status == "PENDING"
        assert db.query(models.JobLock).filter_by(lock_key="lead_comm_lock_172").count() == 1
    finally:
        db.close()


def test_cleanup_lead_172_identity_mismatch_fails_closed(test_env):
    _, TestingSession, _ = test_env
    db = TestingSession()
    try:
        _seed_test_lead_172(db)
        res = inspect_and_cleanup_test_lead(db, expected_name="wrong name", apply=True, mode="archive")
        assert res["status"] == "identity_mismatch_aborted"
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=172).one().status == "PENDING"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_cleanup_lead_172_archive_preserves_opt_outs_and_blocks_telecrm_reimport(test_env):
    _, TestingSession, _ = test_env
    db = TestingSession()
    try:
        _seed_test_lead_172(db, opted_out=True, revoked_consent=True)

        # Hard-delete MUST refuse when opt-out or revoked consent exists
        refused = inspect_and_cleanup_test_lead(db, mode="delete", apply=True)
        assert refused["status"] == "refused_opt_out_preservation"
        assert db.query(models.Lead).filter_by(id=172).count() == 1
        assert db.query(models.LeadConsentRecord).filter_by(lead_id=172).count() == 1

        # Archive mode cancels pending jobs, preserves audit & opt-out, blocks reimport
        applied = inspect_and_cleanup_test_lead(db, mode="archive", apply=True)
        assert applied["status"] == "applied"
        assert applied["audit_log_id"] is not None

        target = db.query(models.Lead).filter_by(id=172).one()
        assert target.historical_import is True
        assert target.communication_pending is False
        assert target.status == "Inactive"
        assert target.opted_out is True
        assert target.whatsapp_opted_out is True

        # Pending jobs cleared ONLY for lead 172
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=172).one().status == "CANCELLED"
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=172).one().status == "CANCELLED"
        assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=172).one().status == "CANCELLED"
        assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=172).one().status == "CANCELLED"
        assert db.query(models.LeadEmailFollowup).filter_by(lead_id=172).one().status == "cancelled"
        assert db.query(models.JobLock).filter_by(lock_key="lead_comm_lock_172").count() == 0

        # Audit logs, consent revocation, and communication event preserved
        assert db.query(models.AuditLog).filter_by(event_type="PRIOR_AUDIT_172", lead_id=172).count() == 1
        assert db.query(models.AuditLog).filter_by(event_type="TEST_LEAD_CLEANUP", lead_id=172).count() == 1
        assert db.query(models.LeadConsentRecord).filter_by(lead_id=172, consent_granted=False).count() == 1
        assert db.query(models.CommunicationEvent).filter_by(lead_id=172).count() == 1

        # Unrelated lead 173 untouched
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=173).one().status == "PENDING"
        assert db.query(models.JobLock).filter_by(lock_key="lead_comm_lock_173").count() == 1
    finally:
        db.close()

    # TeleCRM sync polling the same external ID MUST NOT reimport or enqueue outreach
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    raw = {
        "id": DEFAULT_EXTERNAL_ID,
        "status": "Fresh Lead",
        "fields": {
            "name": DEFAULT_LEAD_NAME,
            "phone": "9840000172",
            "email": "test172@example.com",
            "lead_source": "Facebook",
            "created_on": now_ms,
        },
    }
    is_new = await LeadSyncScheduler()._process_lead(
        TeleCRMSyncService()._normalise_lead(raw), is_historical_mode=False
    )
    assert is_new is False
    db = TestingSession()
    try:
        assert db.query(models.Lead).filter_by(lead_id=DEFAULT_EXTERNAL_ID).count() == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=172).one().status == "CANCELLED"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_manual_and_facebook_unified_onboarding_meta_delivery_and_timeline(test_env, monkeypatch):
    app, TestingSession, crm_notif_dispatch = test_env
    auth_ts = _iso(-15)

    monkeypatch.setattr(
        settings,
        "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS",
        json.dumps([
            {
                "phone": "+919840811101",
                "authorization_ref": "auth_manual_test_01",
                "scope": "marketing_whatsapp",
                "authorized_at": auth_ts,
            }
        ]),
    )
    monkeypatch.setattr(
        settings,
        "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS",
        json.dumps([
            {
                "fb_campaign": "GenAI_Batch_Jan2027",
                "authorization_ref": "auth_fb_campaign_jan2027",
                "scope": "general_communication",
                "authorized_at": auth_ts,
            }
        ]),
    )

    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    fb_webhook_payload = {
        "eventName": "lead_created",
        "lead": {
            "id": "fb_wh_lead_01",
            "status": "Fresh Lead",
            "fields": {
                "name": "Meera FB",
                "phone": "+91 98408 11102",
                "email": "meera.fb@example.com",
                "lead_source": "Facebook",
                "fb_campaign": "GenAI_Batch_Jan2027",
                "created_on": now_ms,
            },
        },
    }

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        # 1. MANUAL lead with genuine pre-existing authorization
        r_manual = await client.post("/api/leads/", json={
            "lead_id": "manual_auth_lead_01",
            "name": "Arun Manual",
            "phone": "9840811101",
            "email": "arun.manual@example.com",
            "source": "MANUAL",
        })
        assert r_manual.status_code == 200
        manual_db_id = r_manual.json()["id"]
        assert r_manual.json()["source_normalized"] == "MANUAL"

        # Duplicate manual lead MUST be deduped without re-enqueueing
        r_manual_dup = await client.post("/api/leads/", json={
            "lead_id": "manual_auth_lead_01",
            "name": "Arun Manual",
            "phone": "9840811101",
            "email": "arun.manual@example.com",
            "source": "MANUAL",
        })
        assert r_manual_dup.status_code == 200
        assert r_manual_dup.json()["id"] == manual_db_id

        # 2. MANUAL API entry with source="Facebook" preserves FACEBOOK normalization
        r_fb_manual = await client.post("/api/leads/", json={
            "lead_id": "manual_fb_src_01",
            "name": "Karthik FB Direct",
            "phone": "9840811103",
            "email": "karthik.fb@example.com",
            "source": "Facebook",
            "data": {"fb_campaign": "GenAI_Batch_Jan2027"},
        })
        assert r_fb_manual.status_code == 200
        fb_direct_db_id = r_fb_manual.json()["id"]
        assert r_fb_manual.json()["source_normalized"] == "FACEBOOK"

        # 3. FACEBOOK lead via TeleCRM webhook
        r_wh = await client.post(
            "/webhooks/telecrm",
            json=fb_webhook_payload,
            headers={"x-telecrm-token": "test-telecrm-token"},
        )
        assert r_wh.status_code == 200
        assert r_wh.json()["action"] == "created"

    # Assert ALL 3 authorized leads were automatically queued on all 3 channels
    # with ZERO redundant consent capture tokens created!
    db = TestingSession()
    try:
        fb_wh_lead = crud.get_lead_by_external_id(db, "fb_wh_lead_01")
        assert fb_wh_lead is not None
        lead_ids = [manual_db_id, fb_direct_db_id, fb_wh_lead.id]
        expected_phones = {
            manual_db_id: "919840811101",
            fb_direct_db_id: "919840811103",
            fb_wh_lead.id: "919840811102",
        }
        for lid in lead_ids:
            assert db.query(models.ConsentCaptureToken).filter_by(lead_id=lid).count() == 0
            assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lid).count() == 1
            assert db.query(models.EmailPacingQueue).filter_by(lead_id=lid).count() == 1
            assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lid, status="PENDING").count() == 1
    finally:
        db.close()

    # Dispatch WhatsApp via Meta Cloud API mock and verify acceptance + delivery webhook + timeline
    dispatched: list[tuple[str, str]] = []

    async def fake_post(url, json=None, headers=None, **kwargs):
        to_num = json["to"]
        tmpl_name = json["template"]["name"]
        dispatched.append((to_num, tmpl_name))
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "messages": [{"id": f"wamid.TEST_{to_num}", "message_status": "accepted"}]
        }
        return resp

    with patch("app.services.whatsapp_client.httpx.AsyncClient") as mock_http_cls:
        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_post
        mock_http_cls.return_value.__aenter__.return_value = mock_client

        for lid in lead_ids:
            db = TestingSession()
            q_item = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lid).one()
            db.close()
            assert await LeadCommunicationQueueService()._process_queue_item(q_item) is True
            # Second invocation must NOT duplicate send
            await LeadCommunicationQueueService()._process_queue_item(q_item)

    assert sorted(dispatched) == sorted((ph, "aa_freshlead_welcome_v1") for ph in expected_phones.values())

    # Simulate Meta delivered webhooks & check timeline
    for lid, ph in expected_phones.items():
        wamid = f"wamid.TEST_{ph}"
        _dispatch_status_update(
            {
                "id": wamid,
                "status": "delivered",
                "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
                "recipient_id": ph,
            },
            f"test_dlr_{lid}",
        )
        db = TestingSession()
        try:
            ev = db.query(models.CommunicationEvent).filter_by(
                lead_id=lid, channel="whatsapp", message_type="WELCOME_WHATSAPP", wamid=wamid
            ).one()
            assert ev.delivery_status == "DELIVERED"
            timeline = crud.get_lead_timeline(db, lid)
            assert any(
                item.item_type == "WELCOME_WHATSAPP" and item.delivery_status == "DELIVERED"
                for item in timeline
            )
        finally:
            db.close()


@pytest.mark.asyncio
async def test_manual_and_facebook_preserve_genuine_opt_outs(test_env, monkeypatch):
    app, TestingSession, _ = test_env
    auth_ts = _iso(-15)
    monkeypatch.setattr(
        settings,
        "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS",
        json.dumps([
            {
                "fb_campaign": "GenAI_Batch_Jan2027",
                "authorization_ref": "auth_fb_optout_check",
                "scope": "general_communication",
                "authorized_at": auth_ts,
            }
        ]),
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r_opt = await client.post("/api/leads/", json={
            "lead_id": "manual_opted_out_01",
            "name": "Opted Out Manual",
            "phone": "9840811199",
            "email": "optout@example.com",
            "source": "Facebook",
            "data": {"fb_campaign": "GenAI_Batch_Jan2027", "opted_out": True},
        })
        assert r_opt.status_code == 200
        lead_id = r_opt.json()["id"]

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_id)
        assert lead.opted_out is True
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 0
        assert db.query(models.ConsentCaptureToken).filter_by(lead_id=lead_id).count() == 0
    finally:
        db.close()
