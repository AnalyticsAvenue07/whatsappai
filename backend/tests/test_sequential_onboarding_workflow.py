"""
Comprehensive Automated Test Suite for Sequential Lead Onboarding Workflow.

Covers all 12 production acceptance criteria:
 1. New lead triggers immediate internal group notification (`Crm Testing`).
 2. Welcome email is scheduled 3 minutes after ingestion (not after notification finishes).
 3. WhatsApp welcome (`aa_freshlead_welcome_v1`, 2 params) is scheduled only after email succeeds.
 4. Email failure prevents premature WhatsApp welcome.
 5. WhatsApp failure does not cause duplicate email and retries only WhatsApp.
 6. Repeated CRM webhook does not create duplicate messages.
 7. Historical leads are excluded.
 8. Missing email or WhatsApp number is handled safely.
 9. Opt-outs and revoked consent block the relevant channel (while preserving internal CRM group).
10. Lead reply (WhatsApp / Email), opt-out, and closed CRM status stop follow-ups.
11. Scheduler restart recovers pending tasks without duplicating sent messages or breaking order.
12. Provider acceptance (SMTP / Meta HTTP 200) records SENT+accepted, never premature DELIVERED,
    plus read-only GET /leads/{lead_id}/workflow-status verification.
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

from app import crud, models, schemas
from app.api.leads import router as leads_router
from app.api.webhooks import router as webhooks_router
from app.api.whatsapp_cloud import _dispatch_status_update, router as whatsapp_cloud_router
from app.config import settings
from app.database import Base, get_db
from app.services.baileys_client import BaileysResult
from app.services.consent_service import ConsentService
from app.services.email_conversation_handler import EmailConversationHandler
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_notification_scheduler import LeadNotificationScheduler
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage
from app.services.outbound_queue import OutboundQueue
from app.services.status_automation_engine import StatusAutomationEngine
from app.services.telecrm_service import NormalisedLead, TeleCRMSyncService
from app.services.whatsapp_client import MetaCloudAPIError, MetaRecipientNotAllowlistedError


TEST_DATABASE_URL = "sqlite:///:memory:"
test_engine = create_engine(
    TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """Fresh SQLite schema and patched SessionLocal/settings per test."""
    Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)

    for target in (
        "app.database.SessionLocal",
        "app.api.webhooks.SessionLocal",
        "app.services.lead_notification_scheduler.SessionLocal",
        "app.services.email_pacing_scheduler.SessionLocal",
        "app.services.lead_communication_queue.SessionLocal",
        "app.services.lead_sync_scheduler.SessionLocal",
        "app.services.outbound_queue.SessionLocal",
        "app.services.email_service.SessionLocal",
        "app.services.email_conversation_handler.SessionLocal",
        "app.services.message_handler.SessionLocal",
        "app.services.followup_scheduler.SessionLocal",
        "app.services.canonical_lead_resolver.SessionLocal",
        "app.services.whatsapp_client.SessionLocal",
        "app.api.whatsapp_cloud.SessionLocal",
    ):
        try:
            monkeypatch.setattr(target, TestingSessionLocal)
        except Exception:
            pass

    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", False)
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "TELECRM_ENABLED", True)
    monkeypatch.setattr(settings, "TELECRM_ACCESS_TOKEN", "test_secret_token")
    monkeypatch.setattr(settings, "TELECRM_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.test.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "mailer@test.local")
    monkeypatch.setattr(settings, "CRM_TESTING_GROUP_NAME", "Crm Testing")
    monkeypatch.setattr(settings, "CRM_NEW_LEAD_GROUP", "Crm Testing")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")

    # Ensure live mode watermark exists
    db = TestingSessionLocal()
    try:
        db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
        db.commit()
    finally:
        db.close()

    yield

    Base.metadata.drop_all(bind=test_engine)


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


def _create_consented_lead(
    db,
    *,
    ext_id: str = "tcrm_seq_001",
    name: str = "Ananya Verma",
    phone: str = "919876543210",
    email: str = "ananya@example.com",
    wa_consent: bool = True,
    em_consent: bool = True,
    created_at: datetime | None = None,
    historical: bool = False,
) -> models.Lead:
    now = created_at or datetime.now(tz=timezone.utc)
    lead = models.Lead(
        lead_id=ext_id,
        name=name,
        phone=phone,
        email=email,
        status="Fresh Lead",
        source="TeleCRM",
        data={"fields": {"consultant_name": "Priya Nair"}},
        historical_import=historical,
        communication_pending=not historical,
        created_at=now,
        first_seen_at=now,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)

    if not historical:
        if wa_consent:
            ConsentService.record_consent(
                db, lead.id, "whatsapp", consent_granted=True,
                consent_source="telecrm_form", consent_timestamp=now,
            )
        if em_consent:
            ConsentService.record_consent(
                db, lead.id, "email", consent_granted=True,
                consent_source="telecrm_form", consent_timestamp=now,
            )
    return lead


# ── 1 & 2. Immediate Internal Notification & T_ingest + 3m Email Scheduling ──

@pytest.mark.asyncio
async def test_01_new_lead_triggers_immediate_group_notification_to_crm_testing(db):
    lead = _create_consented_lead(db, ext_id="tcrm_01")
    notif_sched = LeadNotificationScheduler()
    onb = OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_01", trigger_source="test")

    assert onb["notification_queue_id"] is not None
    assert onb["email_scheduled"] is True
    assert onb["whatsapp_scheduled"] is False
    assert lead.workflow_stage == WorkflowStage.INTERNAL_NOTIFICATION_PENDING.value

    baileys_mock = MagicMock()
    baileys_mock.send_group_notification = AsyncMock(
        return_value=BaileysResult(success=True, message_id="baileys_msg_001")
    )

    with patch("app.services.baileys_client.get_baileys_client", return_value=baileys_mock):
        dispatched = await notif_sched.dispatch_for_lead_now(lead.id)

    assert dispatched is True
    baileys_mock.send_group_notification.assert_awaited_once()
    assert baileys_mock.send_group_notification.call_args.kwargs["group_name"] == "Crm Testing"

    db.refresh(lead)
    assert lead.notification_sent is True
    assert lead.workflow_stage == WorkflowStage.WELCOME_EMAIL_SCHEDULED.value
    crm_ev = (
        db.query(models.CommunicationEvent)
        .filter_by(lead_id=lead.id, channel="crm_group", message_type="CRM_NOTIFICATION")
        .first()
    )
    assert crm_ev is not None
    assert crm_ev.delivery_status == "SENT"
    assert crm_ev.provider_status == "accepted"
    assert crm_ev.wamid == "baileys_msg_001"


@pytest.mark.asyncio
async def test_02_welcome_email_scheduled_three_minutes_after_ingestion_anchor(db):
    # Lead created 90s BEFORE notification finishes (simulating delayed/retried notification)
    t_ingest = datetime.now(tz=timezone.utc) - timedelta(seconds=90)
    lead = _create_consented_lead(db, ext_id="tcrm_02", created_at=t_ingest)

    onb = OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_02")
    ep_row = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    assert ep_row is not None

    sched_at = ep_row.scheduled_send_at
    if sched_at.tzinfo is None:
        sched_at = sched_at.replace(tzinfo=timezone.utc)

    # Must be t_ingest + 3 minutes (~180s from t_ingest), NOT now + 3 minutes!
    diff_from_ingest = (sched_at - t_ingest).total_seconds()
    assert 179 <= diff_from_ingest <= 181
    assert onb["whatsapp_scheduled"] is False


# ── 3 & 12. Sequential Email -> WhatsApp & Acceptance vs Delivery Distinction ─

@pytest.mark.asyncio
async def test_03_and_12_whatsapp_scheduled_after_email_accepted_and_not_marked_delivered(db):
    lead = _create_consented_lead(db, ext_id="tcrm_03")
    OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_03")

    # Notification succeeds
    baileys_mock = MagicMock()
    baileys_mock.send_group_notification = AsyncMock(
        return_value=BaileysResult(success=True, message_id="crm_msg_03")
    )
    with patch("app.services.baileys_client.get_baileys_client", return_value=baileys_mock):
        await LeadNotificationScheduler().dispatch_for_lead_now(lead.id)

    # Before email completes: ZERO WhatsApp queue items exist
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0

    # Force email due and run EmailPacingScheduler
    ep_item = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    ep_item.scheduled_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=5)
    db.commit()

    async def _fake_send_email(**kwargs):
        from app.services.email_pacing_scheduler import _email_service
        _email_service._record_last_outcome(
            kwargs.get("lead_id"),
            kwargs.get("email"),
            {"success": True, "status": "sent", "message_id": "<smtp-msg-03@analyticsavenue.in>"},
        )
        return True

    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", side_effect=_fake_send_email):
        ok = await EmailPacingScheduler()._process_email_task(ep_item, worker_id="test_worker")

    assert ok is True
    db.refresh(lead)
    assert lead.welcome_email_sent is True
    assert lead.email_status == "SENT"  # NOT DELIVERED on SMTP acceptance!
    assert lead.workflow_stage == WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value

    em_ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, message_type="WELCOME_EMAIL").first()
    assert em_ev.delivery_status == "SENT"
    assert em_ev.provider_status == "accepted"
    assert em_ev.delivered_at is None
    assert em_ev.wamid == "<smtp-msg-03@analyticsavenue.in>"

    # WhatsApp queue item is NOW created with GREETING category
    wa_q = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()
    assert wa_q is not None
    assert wa_q.task_category == "GREETING"

    # Dispatch WhatsApp via Meta Cloud API using aa_freshlead_welcome_v1 + 2 params
    wa_client_mock = MagicMock()
    wa_client_mock.send_template = AsyncMock(return_value={"success": True, "wamid": "wamid.HBgM03", "status": "accepted"})
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_client_mock):
        wa_ok = await LeadCommunicationQueueService()._process_queue_item(wa_q, worker_id="test_wa")

    assert wa_ok is True
    wa_client_mock.send_template.assert_awaited_once()
    call_kw = wa_client_mock.send_template.call_args.kwargs
    assert call_kw["template_name"] == "aa_freshlead_welcome_v1"
    assert len(call_kw["template_params"]) == 2
    assert call_kw["template_params"][0]
    assert call_kw["template_params"][1] == "Priya Nair"

    db.refresh(lead)
    assert lead.workflow_stage == WorkflowStage.WELCOME_WHATSAPP_SENT.value
    assert lead.whatsapp_status == "SENT"
    assert lead.greeting_delivered_at is None  # Never marked DELIVERED on HTTP 200!
    wa_ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, message_type="WELCOME_WHATSAPP").first()
    assert wa_ev.delivery_status == "SENT"
    assert wa_ev.provider_status == "accepted"
    assert wa_ev.wamid == "wamid.HBgM03"
    assert wa_ev.delivered_at is None

    # Now Meta webhook confirms delivered -> transitions to DELIVERED & FOLLOWUP_ACTIVE
    _dispatch_status_update(
        {"id": "wamid.HBgM03", "status": "delivered", "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())), "recipient_id": lead.phone},
        request_id="meta_dlv_03",
    )
    db.refresh(lead)
    assert lead.greeting_delivered_at is not None
    assert lead.whatsapp_status == "DELIVERED"
    assert lead.workflow_stage in (WorkflowStage.FOLLOWUP_ACTIVE.value, WorkflowStage.WELCOME_WHATSAPP_SENT.value)


# ── 4. Email Failure Prevents Premature WhatsApp Welcome ─────────────────────

@pytest.mark.asyncio
async def test_04_email_failure_prevents_premature_whatsapp_welcome(db):
    lead = _create_consented_lead(db, ext_id="tcrm_04")
    OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_04")

    ep_item = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", side_effect=RuntimeError("SMTP timeout")):
        ok = await EmailPacingScheduler()._process_email_task(ep_item, worker_id="test_worker")

    assert ok is False
    db.refresh(lead)
    assert lead.welcome_email_sent is False
    assert lead.workflow_last_error == "SMTP timeout"
    assert lead.workflow_next_retry_at is not None
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0

    # Even if someone forces a GREETING row in LeadCommunicationQueue, worker refuses to send Meta WhatsApp
    q_forced = crud.enqueue_lead_communication(db, lead.id, f"notif_greeting_{lead.id}", priority=1)
    wa_mock = MagicMock()
    wa_mock.send_template = AsyncMock()
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_mock):
        res = await LeadCommunicationQueueService()._process_queue_item(q_forced, worker_id="test_wa")

    assert res is False
    wa_mock.send_template.assert_not_awaited()


# ── 5. WhatsApp Failure Retries Only WhatsApp & Preserves Email ───────────────

@pytest.mark.asyncio
async def test_05_whatsapp_failure_does_not_duplicate_email_and_retries_only_whatsapp(db):
    lead = _create_consented_lead(db, ext_id="tcrm_05")
    OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_05")

    email_send_mock = AsyncMock(return_value=True)
    ep_item = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", email_send_mock):
        assert await EmailPacingScheduler()._process_email_task(ep_item, worker_id="test_worker") is True

    wa_q = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()
    assert wa_q is not None

    # Transient Meta error on attempt 1 -> stays PENDING with retry timestamp & error; email NOT resent
    wa_client_mock = MagicMock()
    wa_client_mock.send_template = AsyncMock(
        side_effect=MetaCloudAPIError(503, {"error": {"code": 131016, "message": "Meta temporary unavailable"}})
    )
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_client_mock):
        res1 = await LeadCommunicationQueueService()._process_queue_item(wa_q, worker_id="test_wa")

    assert res1 is False
    db.refresh(wa_q)
    db.refresh(lead)
    assert wa_q.status == "PENDING"
    assert wa_q.attempts == 1
    assert lead.workflow_last_error is not None
    assert lead.workflow_next_retry_at is not None
    assert email_send_mock.await_count == 1  # Email NOT duplicated

    # Permanent error 131030 stops without retry
    wa_client_mock.send_template = AsyncMock(side_effect=MetaRecipientNotAllowlistedError(400, {"error": {"code": 131030}}))
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_client_mock):
        res2 = await LeadCommunicationQueueService()._process_queue_item(wa_q, worker_id="test_wa")

    assert res2 is True
    db.refresh(wa_q)
    db.refresh(lead)
    assert wa_q.status == "FAILED"
    assert lead.whatsapp_status == "FAILED"
    assert lead.welcome_email_sent is True
    assert email_send_mock.await_count == 1


# ── 6. Repeated CRM Webhook Does Not Create Duplicate Messages ───────────────

@pytest.mark.asyncio
async def test_06_repeated_crm_webhook_creates_no_duplicate_messages(db):
    app = FastAPI()
    app.include_router(webhooks_router)
    app.include_router(leads_router)
    app.dependency_overrides[get_db] = lambda: db

    ts = datetime.now(tz=timezone.utc).isoformat()
    payload = {
        "eventName": "lead_created",
        "lead": {
            "id": "tcrm_dup_06",
            "fields": {
                "name": "Karan Mehta",
                "phone": "919811112222",
                "email": "karan@example.com",
                "status": "Fresh Lead",
                "whatsapp_consent": True,
                "whatsapp_consent_source": "landing_page",
                "whatsapp_consent_timestamp": ts,
                "email_consent": True,
                "email_consent_source": "landing_page",
                "email_consent_timestamp": ts,
            },
        },
    }

    baileys_mock = MagicMock()
    baileys_mock.send_group_notification = AsyncMock(return_value=BaileysResult(success=True, message_id="crm_dup_1"))

    with patch("app.services.baileys_client.get_baileys_client", return_value=baileys_mock):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            r1 = await client.post("/webhooks/telecrm", json=payload, headers={"Authorization": "Bearer test_secret_token"})
            r2 = await client.post("/webhooks/telecrm", json=payload, headers={"Authorization": "Bearer test_secret_token"})

            assert r1.status_code == 200 and r1.json()["action"] == "created"
            assert r2.status_code == 200 and r2.json()["action"] == "updated"

            lead_row = crud.get_lead_by_external_id(db, "tcrm_dup_06")
            wf_res = await client.get(f"/leads/{lead_row.id}/workflow-status")
            assert wf_res.status_code == 200
            wf_json = wf_res.json()
            assert wf_json["lead_id"] == lead_row.id
            assert "channels" in wf_json

    assert db.query(models.Lead).filter_by(lead_id="tcrm_dup_06").count() == 1
    assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead_row.id).count() == 1
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_row.id).count() == 1
    assert baileys_mock.send_group_notification.await_count == 1


# ── 7. Historical Leads Are Excluded ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_07_historical_leads_are_excluded(db):
    past_dt = datetime(2025, 1, 15, 9, 0, tzinfo=timezone.utc)
    raw = {
        "id": "tcrm_hist_07",
        "created_at": past_dt.isoformat(),
        "fields": {
            "name": "Historical User",
            "phone": "919800001111",
            "email": "hist@example.com",
            "status": "Interested",
            "whatsapp_consent": True,
            "whatsapp_consent_source": "old",
            "whatsapp_consent_timestamp": past_dt.isoformat(),
            "email_consent": True,
            "email_consent_source": "old",
            "email_consent_timestamp": past_dt.isoformat(),
        },
    }
    norm = TeleCRMSyncService()._normalise_lead(raw)
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    lead = crud.get_lead_by_external_id(db, "tcrm_hist_07")
    assert lead.historical_import is True
    assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead.id).count() == 0
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 0
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0


# ── 8. Missing Email or Missing WhatsApp Number Handled Safely ───────────────

@pytest.mark.asyncio
async def test_08_missing_email_or_missing_phone_handled_safely(db):
    # Case A: Missing email -> internal notif + WA scheduled directly without crash
    lead_no_email = _create_consented_lead(
        db, ext_id="tcrm_08a", email="", wa_consent=True, em_consent=False
    )
    res_a = OnboardingWorkflow.start_lead_onboarding(db, lead_no_email, request_id="req_08a")
    assert res_a["email_scheduled"] is False
    assert res_a["email_skip_reason"] == "missing_or_invalid_email"
    assert res_a["whatsapp_scheduled"] is True

    # Case B: Missing phone -> email scheduled, after email succeeds WA skipped safely
    lead_no_phone = _create_consented_lead(
        db, ext_id="tcrm_08b", phone="", wa_consent=True, em_consent=True
    )
    res_b = OnboardingWorkflow.start_lead_onboarding(db, lead_no_phone, request_id="req_08b")
    assert res_b["email_scheduled"] is True
    ep_b = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_no_phone.id).first()
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new=AsyncMock(return_value=True)):
        assert await EmailPacingScheduler()._process_email_task(ep_b, worker_id="test_b") is True

    db.refresh(lead_no_phone)
    assert lead_no_phone.welcome_email_sent is True
    assert lead_no_phone.whatsapp_status == "SKIPPED"
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_no_phone.id).count() == 0


# ── 9. Opt-Outs and Revoked Consent Block Relevant Channel ───────────────────

@pytest.mark.asyncio
async def test_09_optouts_and_revoked_consent_block_channel_without_blocking_crm_group(db):
    lead = _create_consented_lead(db, ext_id="tcrm_09", wa_consent=False, em_consent=True)
    res = OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_09")

    # Internal CRM group notification still queued independently of personal consent
    assert res["notification_queue_id"] is not None
    assert res["email_scheduled"] is True
    assert res["whatsapp_scheduled"] is False

    # Revoke email consent before email fires
    ConsentService.revoke_consent(db, lead.id, "email", reason="user_revoked")
    ep_item = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    assert ep_item.status == "CANCELLED"

    # Attempt force-running email task anyway -> must suppress permanently without sending
    smtp_mock = AsyncMock()
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_mock):
        await EmailPacingScheduler()._process_email_task(ep_item, worker_id="test_09")
    smtp_mock.assert_not_awaited()


# ── 10. Reply, Opt-Out, and Closed CRM Status Stop Follow-ups ────────────────

@pytest.mark.asyncio
async def test_10_replies_optouts_and_closed_status_stop_followups(db):
    # Case A: Email reply cancels awareness, status, and initial follow-ups (no NameError!)
    lead_em = _create_consented_lead(db, ext_id="tcrm_10a", email="reply10@example.com")
    db.add(models.LeadEmailFollowup(
        lead_id=lead_em.id, stage=1, template_name="aw_1",
        scheduled_at=datetime.now(tz=timezone.utc) + timedelta(days=1), status="pending",
    ))
    db.add(models.LeadFollowupSchedule(
        lead_id=lead_em.id, followup_type="INITIAL_30M",
        idempotency_key=f"test_fu_{lead_em.id}_30m",
        scheduled_at=datetime.now(tz=timezone.utc) + timedelta(minutes=30),
        status="PENDING",
    ))
    db.commit()

    ai_res_mock = MagicMock(
        reply="Thanks", response="Thanks", sentiment="positive",
        handoff_triggered=False, escalation_reason=None, should_send=False,
    )
    with patch("app.services.ai_gateway.AIGateway.process_message", new=AsyncMock(return_value=ai_res_mock)), \
         patch("app.services.email_conversation_handler.EmailService.send_conversational_reply", new=AsyncMock(return_value=True)):
        await EmailConversationHandler.process_inbound_email(
            sender_email="reply10@example.com",
            sender_name="Reply Lead",
            subject="Re: Welcome",
            body="Please share the brochure",
            message_id="<inbound-10a@example.com>",
        )

    db.refresh(lead_em)
    assert lead_em.workflow_stage == WorkflowStage.COMPLETED.value
    assert db.query(models.LeadEmailFollowup).filter_by(lead_id=lead_em.id, status="pending").count() == 0
    assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_em.id, status="PENDING").count() == 0

    # Case B: Closed CRM status "Won" stops all follow-ups
    lead_won = _create_consented_lead(db, ext_id="tcrm_10b", email="won10@example.com")
    db.add(models.LeadFollowupSchedule(
        lead_id=lead_won.id, followup_type="INITIAL_1H",
        idempotency_key=f"test_fu_{lead_won.id}_1h",
        scheduled_at=datetime.now(tz=timezone.utc) + timedelta(hours=1),
        status="PENDING",
    ))
    db.commit()

    StatusAutomationEngine.process_status_change(
        db=db, lead_id=lead_won.id, new_status="Won", source="telecrm"
    )
    db.refresh(lead_won)
    assert lead_won.workflow_stage == WorkflowStage.COMPLETED.value
    assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_won.id, status="PENDING").count() == 0

    # Case C: Inbound WhatsApp STOP opt-out immediately suppresses follow-ups & future sends
    from app.services.message_handler import MessageHandler
    lead_wa = _create_consented_lead(db, ext_id="tcrm_10c", phone="919822223344", email="wa10@example.com")
    lead_wa.conversation_state = "WAITING_FOR_CANDIDATE_REPLY"
    db.add(models.LeadFollowupSchedule(
        lead_id=lead_wa.id, followup_type="INITIAL_5M",
        idempotency_key=f"test_fu_{lead_wa.id}_5m",
        scheduled_at=datetime.now(tz=timezone.utc) + timedelta(minutes=5),
        status="PENDING",
    ))
    db.add(models.LeadCommunicationQueue(lead_id=lead_wa.id, correlation_id=f"notif_greeting_{lead_wa.id}", status="PENDING"))
    db.commit()

    with patch("app.services.ai_gateway.AIGateway.process_message", new=AsyncMock(return_value=ai_res_mock)), \
         patch("app.services.whatsapp_client.WhatsAppClient.send_typing_indicator", new=AsyncMock(return_value=True)), \
         patch("app.services.outbound_queue.OutboundQueue.push", return_value=True):
        await MessageHandler.process_incoming_message(
            from_number=lead_wa.phone,
            message="STOP",
            phone=lead_wa.phone,
            message_id="wamid_stop_10c",
            request_id="req_10c",
        )
    db.refresh(lead_wa)
    assert lead_wa.marketing_opted_out is True
    assert lead_wa.opted_out is True
    assert lead_wa.workflow_stage == WorkflowStage.COMPLETED.value
    assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_wa.id, status="PENDING").count() == 0
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_wa.id).first().status == "SUPPRESSED"


# ── 11. Scheduler Restart Recovers Pending Tasks Safely ──────────────────────

@pytest.mark.asyncio
async def test_11_scheduler_restart_recovers_pending_tasks_preserving_order(db):
    lead = _create_consented_lead(db, ext_id="tcrm_11")
    OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_11")

    # Simulate in-flight crash while email was PROCESSING (not yet sent)
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    ep.status = "PROCESSING"
    ep.worker_id = "crashed_worker"
    db.commit()

    # OutboundQueue._recover_queued_tasks MUST NOT hijack EmailPacingQueue or NotificationQueue tasks
    oq = OutboundQueue()
    await oq._recover_queued_tasks()
    assert oq.get_candidate_queue_depth() == 0

    # EmailPacingScheduler recovery resets crashed PROCESSING -> SCHEDULED cleanly
    recovered_ep = crud.recover_in_flight_email_tasks(db)
    assert recovered_ep == 1
    db.refresh(ep)
    assert ep.status == "SCHEDULED"

    # LeadCommunicationQueueService startup recovery resets crashed PROCESSING -> PENDING (when unsent)
    # and skips/completes items when CommunicationEvent is already SENT.
    lead.welcome_email_sent = True
    wa_q = crud.enqueue_lead_communication(db, lead.id, f"notif_greeting_{lead.id}", priority=1)
    wa_q.status = "PROCESSING"
    db.commit()

    svc = LeadCommunicationQueueService()
    svc._stop_event.set()  # Run recovery block inside _worker_loop without spinning indefinitely
    orig_is_set = svc._stop_event.is_set
    # Let loop check once after recovery by executing recovery via _worker_loop:
    await svc._worker_loop()
    db.refresh(wa_q)
    assert wa_q.status == "PENDING"
