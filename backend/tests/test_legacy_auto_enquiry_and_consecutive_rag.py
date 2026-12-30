"""
Tests for restored legacy automatic new-enquiry workflow and removal of manual
consent-capture / reevaluation UI endpoints.

Covers:
1. Qualifying fresh enquiry triggers exactly one email greeting.
2. Qualifying fresh enquiry triggers exactly one approved WhatsApp greeting (aa_freshlead_welcome_v1 / en_US).
3. One internal CRM group notification is recorded independently of customer channels.
4. Repeated TeleCRM polling does not send duplicates.
5. Historical imports do not trigger automatic greetings.
6. Recorded opt-outs prevent the relevant customer channel from sending.
7. Invalid email does not block valid WhatsApp, and invalid phone does not block valid email.
8. Meta acceptance (SENT) and actual delivery (DELIVERED) remain separate statuses.
9. Two consecutive distinct inbound WhatsApp messages both reach RAG and both enqueue replies.
10. A duplicated inbound WAMID is not processed twice.
11. The WhatsApp 24-hour customer service window is respected.
12. Initial follow-ups (INITIAL_5M, INITIAL_30M, INITIAL_1H, INITIAL_6H) are scheduled only after DELIVERED.
13. Removed /api/leads/{id}/eligibility/reevaluate endpoint returns 404.
14. Existing workflow-status and timeline data remain intact.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.config import settings
from app.database import Base, get_db
from app.services.consent_service import ConsentService
from app.services.followup_scheduler import FollowupScheduler
from app.services.greeting_service import GreetingDecision, ensure_fresh_lead_greeting
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.message_handler import MessageHandler
from app.services.onboarding_workflow import OnboardingWorkflow
from app.services.telecrm_service import NormalisedLead
from app.services.whatsapp_client import SessionWindowClosedError, WhatsAppClient


def _now_iso(offset_minutes: int = -10) -> str:
    return (datetime.now(tz=timezone.utc) + timedelta(minutes=offset_minutes)).isoformat()


def _build_env(monkeypatch):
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

    fake_queue = MagicMock()
    fake_queue.pushed = []
    fake_queue._customer_queue = []
    fake_queue._crm_queue = []
    fake_queue._priority_queue = []

    def _push(task_type, payload, request_id, priority=None):
        fake_queue.pushed.append((task_type, payload, request_id, priority))
        return True

    fake_queue.push.side_effect = _push
    fake_queue.get_candidate_queue_depth.return_value = 0
    fake_queue.get_crm_queue_depth.return_value = 0
    fake_queue.get_queue_depth.return_value = 0

    fake_notif = MagicMock()
    fake_notif.enqueue_notification_in_tx.return_value = MagicMock(id=1)
    fake_notif.dispatch_for_lead_now = AsyncMock(return_value=True)

    return engine, TestingSession, fake_queue, fake_notif


def _qualified_telecrm_lead(
    lead_id: str,
    *,
    name: str = "Ananya Rao",
    phone: str = "+919876543210",
    email: str = "ananya@example.com",
    status: str = "Fresh Lead",
    created_at: datetime | None = None,
    include_email_consent: bool = True,
    include_wa_consent: bool = True,
) -> NormalisedLead:
    ts = _now_iso(-15)
    raw_fields = {}
    if include_email_consent:
        raw_fields.update({
            "email_consent": True,
            "email_consent_source": "facebook_lead_form:form_101",
            "email_consent_timestamp": ts,
        })
    if include_wa_consent:
        raw_fields.update({
            "whatsapp_consent": True,
            "whatsapp_consent_source": "facebook_lead_form:form_101",
            "whatsapp_consent_timestamp": ts,
        })
    return NormalisedLead(
        lead_id=lead_id,
        name=name,
        phone=phone,
        email=email,
        status=status,
        source="Facebook Ads",
        created_at=created_at or datetime.now(tz=timezone.utc),
        raw_payload={"fields": raw_fields},
    )


@pytest.mark.asyncio
async def test_qualifying_fresh_enquiry_triggers_email_wa_group_and_no_poll_duplicates(monkeypatch):
    engine, TestingSession, fake_queue, fake_notif = _build_env(monkeypatch)
    sched = LeadSyncScheduler()
    nlead = _qualified_telecrm_lead("ext_legacy_001")

    with (
        patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession),
        patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession),
        patch("app.services.outbound_queue.get_outbound_queue", return_value=fake_queue),
        patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler", return_value=fake_notif),
        patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", new_callable=AsyncMock),
        patch("app.services.lead_sync_scheduler.manager.send_lead_update", new_callable=AsyncMock),
    ):
        is_new_first = await sched._process_lead(nlead, is_historical_mode=False)
        assert is_new_first is True

        # Repeated poll with the exact same lead must NOT duplicate email, WA, or CRM notification
        is_new_second = await sched._process_lead(nlead, is_historical_mode=False)
        assert is_new_second is False

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "ext_legacy_001")
        assert lead is not None
        assert lead.historical_import is False

        crm_events = (
            db.query(models.CommunicationEvent)
            .filter_by(lead_id=lead.id, channel="crm_group", message_type="CRM_NOTIFICATION")
            .all()
        )
        assert len(crm_events) == 1

        email_q = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).all()
        assert len(email_q) == 1

        wa_events = (
            db.query(models.CommunicationEvent)
            .filter_by(lead_id=lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP")
            .all()
        )
        assert len(wa_events) == 1
        assert wa_events[0].template_name == "aa_freshlead_welcome_v1"

        wa_pushes = [p for p in fake_queue.pushed if p[0] == "whatsapp" and p[1].get("welcome_whatsapp")]
        assert len(wa_pushes) == 1
        assert wa_pushes[0][1]["template_name"] == "aa_freshlead_welcome_v1"
        assert wa_pushes[0][1]["language_code"] == "en_US"

        # ensure_fresh_lead_greeting returns QUEUED_ALREADY, preventing duplicate sends
        dec, _, _ = ensure_fresh_lead_greeting(lead, db)
        assert dec == GreetingDecision.QUEUED_ALREADY
    finally:
        db.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_historical_import_does_not_trigger_greetings(monkeypatch):
    engine, TestingSession, fake_queue, fake_notif = _build_env(monkeypatch)
    sched = LeadSyncScheduler()
    old_lead = _qualified_telecrm_lead(
        "ext_hist_001",
        created_at=datetime(2025, 11, 1, 10, 0, tzinfo=timezone.utc),
    )

    with (
        patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession),
        patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession),
        patch("app.services.outbound_queue.get_outbound_queue", return_value=fake_queue),
        patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler", return_value=fake_notif),
        patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", new_callable=AsyncMock),
    ):
        await sched._process_lead(old_lead, is_historical_mode=True)

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "ext_hist_001")
        assert lead is not None
        assert lead.historical_import is True
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 0
        assert db.query(models.CommunicationEvent).filter_by(lead_id=lead.id).count() == 0
        assert len(fake_queue.pushed) == 0
        dec, _, _ = ensure_fresh_lead_greeting(lead, db)
        assert dec == GreetingDecision.TERMINAL
    finally:
        db.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_invalid_email_does_not_block_whatsapp_and_invalid_phone_does_not_block_email(monkeypatch):
    engine, TestingSession, fake_queue, fake_notif = _build_env(monkeypatch)
    sched = LeadSyncScheduler()

    bad_email_lead = _qualified_telecrm_lead("ext_bad_email", email="not-an-email", phone="+919876543211")
    bad_phone_lead = _qualified_telecrm_lead("ext_bad_phone", email="valid@example.com", phone="123")

    with (
        patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession),
        patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession),
        patch("app.services.outbound_queue.get_outbound_queue", return_value=fake_queue),
        patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler", return_value=fake_notif),
        patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", new_callable=AsyncMock),
    ):
        await sched._process_lead(bad_email_lead, is_historical_mode=False)
        await sched._process_lead(bad_phone_lead, is_historical_mode=False)

    db = TestingSession()
    try:
        l_bad_email = crud.get_lead_by_external_id(db, "ext_bad_email")
        l_bad_phone = crud.get_lead_by_external_id(db, "ext_bad_phone")

        # Invalid email: no email queued, WA IS queued, CRM notification IS created
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=l_bad_email.id).count() == 0
        assert db.query(models.CommunicationEvent).filter_by(
            lead_id=l_bad_email.id, channel="whatsapp", message_type="WELCOME_WHATSAPP", delivery_status="QUEUED"
        ).count() == 1
        assert db.query(models.CommunicationEvent).filter_by(
            lead_id=l_bad_email.id, channel="crm_group", message_type="CRM_NOTIFICATION"
        ).count() == 1

        # Invalid phone: email IS queued, WA is NOT queued, CRM notification IS created
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=l_bad_phone.id).count() == 1
        assert db.query(models.CommunicationEvent).filter_by(
            lead_id=l_bad_phone.id, channel="whatsapp", message_type="WELCOME_WHATSAPP", delivery_status="QUEUED"
        ).count() == 0
        assert db.query(models.CommunicationEvent).filter_by(
            lead_id=l_bad_phone.id, channel="crm_group", message_type="CRM_NOTIFICATION"
        ).count() == 1
    finally:
        db.close()
        engine.dispose()


def test_opt_out_blocks_customer_channel_but_meta_sent_vs_delivered_and_followups(monkeypatch):
    engine, TestingSession, _, _ = _build_env(monkeypatch)
    db = TestingSession()
    try:
        ts = _now_iso(-20)
        # Opted-out lead
        opted_out = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id="ext_optout_001",
                name="Opt Out Candidate",
                phone="+919876543215",
                email="optout@example.com",
                status="Fresh Lead",
                source="Facebook Ads",
                data={"fields": {
                    "email_consent": True,
                    "email_consent_source": "facebook_lead_form:form_1",
                    "email_consent_timestamp": ts,
                    "whatsapp_consent": True,
                    "whatsapp_consent_source": "facebook_lead_form:form_1",
                    "whatsapp_consent_timestamp": ts,
                }},
            ),
        )
        ConsentService.record_opt_out(db, opted_out.id, opt_out_type="global", reason="STOP")
        db.refresh(opted_out)
        dec_opt, _, _ = ensure_fresh_lead_greeting(opted_out, db)
        assert dec_opt == GreetingDecision.OPTED_OUT

        # Eligible lead: SENT (accepted) vs DELIVERED -> follow-ups scheduled only after DELIVERED
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id="ext_delivery_001",
                name="Delivery Candidate",
                phone="+919876543216",
                email="delivery@example.com",
                status="Fresh Lead",
                source="Facebook Ads",
                data={"fields": {
                    "whatsapp_consent": True,
                    "whatsapp_consent_source": "facebook_lead_form:form_2",
                    "whatsapp_consent_timestamp": ts,
                }},
            ),
        )
        ev = crud.create_initial_communication_event(
            db,
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient="919876543216",
            message="Template [aa_freshlead_welcome_v1]: Delivery Candidate, Consultant",
            delivery_status="SENT",
            template_name="aa_freshlead_welcome_v1",
            message_version="1.0",
        )
        ev.wamid = "wamid.TEST.SENT.001"
        lead.whatsapp_status = "SENT"
        db.commit()

        # Accepted != Delivered
        dec_sent, _, _ = ensure_fresh_lead_greeting(lead, db)
        assert dec_sent == GreetingDecision.ALREADY_SENT
        assert lead.greeting_delivered_at is None
        assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead.id).count() == 0

        # Simulate Meta webhook status update: sent -> delivered
        from app.api.whatsapp_cloud import _dispatch_status_update
        with (
            patch("app.database.SessionLocal", TestingSession),
            patch("app.services.followup_scheduler.get_followup_scheduler", return_value=MagicMock()),
        ):
            _dispatch_status_update(
                {
                    "id": "wamid.TEST.SENT.001",
                    "status": "delivered",
                    "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
                    "recipient_id": "919876543216",
                },
                "req_wh_deliv",
            )

        db.refresh(lead)
        db.refresh(ev)
        assert ev.delivery_status == "DELIVERED"
        assert lead.whatsapp_status == "DELIVERED"
        assert lead.greeting_delivered_at is not None

        fus = db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead.id).all()
        fu_types = {f.followup_type for f in fus}
        assert {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}.issubset(fu_types)
    finally:
        db.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_two_consecutive_inbound_messages_both_reach_rag_and_dedup_by_wamid(monkeypatch):
    engine, TestingSession, fake_queue, _ = _build_env(monkeypatch)
    db = TestingSession()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="ext_rag_001",
            name="RAG Candidate",
            phone="+919876543219",
            email="rag@example.com",
            status="Fresh Lead",
            source="Facebook Ads",
        ),
    )
    lead.welcome_whatsapp_sent = True
    lead.last_customer_message_at = datetime.now(tz=timezone.utc)
    db.commit()
    lead_id = lead.id
    db.close()

    rag_calls = []

    async def _fake_ai_process(db, lead, message, message_id, request_id, channel="whatsapp"):
        rag_calls.append((message_id, message))
        return schemas.AIResponse(response=f"RAG reply for: {message}", sentiment="positive")

    fake_qm = MagicMock()
    # Explicitly simulate req_1 no longer being "latest" when req_2 arrives!
    fake_qm.is_latest_request.side_effect = lambda phone, req_id: req_id == "req_msg_2"

    with (
        patch("app.database.SessionLocal", TestingSession),
        patch("app.utils.lock_manager.DBLockManager.acquire_job_lock", new_callable=AsyncMock, return_value=True),
        patch("app.utils.lock_manager.DBLockManager.release_job_lock"),
        patch("app.services.ai_gateway.AIGateway.process_message", side_effect=_fake_ai_process),
        patch("app.services.outbound_queue.get_outbound_queue", return_value=fake_queue),
        patch("app.api.webhooks.get_user_queue_manager", return_value=fake_qm),
        patch("app.services.whatsapp_client.WhatsAppClient.send_typing_indicator", new_callable=AsyncMock),
    ):
        await MessageHandler.process_incoming_message(
            from_number="919876543219",
            message="What is the syllabus for Data Analytics?",
            phone="919876543219",
            message_id="wamid.CONSEC.001",
            request_id="req_msg_1",
        )
        await MessageHandler.process_incoming_message(
            from_number="919876543219",
            message="And what is the course fee?",
            phone="919876543219",
            message_id="wamid.CONSEC.002",
            request_id="req_msg_2",
        )
        # Duplicate WAMID must NOT be processed twice
        await MessageHandler.process_incoming_message(
            from_number="919876543219",
            message="What is the syllabus for Data Analytics?",
            phone="919876543219",
            message_id="wamid.CONSEC.001",
            request_id="req_msg_1_dup",
        )

    assert len(rag_calls) == 2
    assert rag_calls[0][0] == "wamid.CONSEC.001"
    assert rag_calls[1][0] == "wamid.CONSEC.002"

    ai_replies = [p for p in fake_queue.pushed if p[0] == "whatsapp" and p[1].get("message_type") == "AI_REPLY"]
    assert len(ai_replies) == 2
    assert "syllabus" in ai_replies[0][1]["message"].lower()
    assert "fee" in ai_replies[1][1]["message"].lower()

    db_chk = TestingSession()
    try:
        convs = crud.get_conversations_by_lead(db_chk, lead_id)
        assert len(convs) == 2
        assert {c.whatsapp_message_id for c in convs} == {"wamid.CONSEC.001", "wamid.CONSEC.002"}
    finally:
        db_chk.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_whatsapp_24h_window_respected(monkeypatch):
    engine, TestingSession, _, _ = _build_env(monkeypatch)
    db = TestingSession()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="ext_win_001",
            name="Window Candidate",
            phone="+919876543222",
            email="win@example.com",
            status="Fresh Lead",
            source="Facebook Ads",
        ),
    )
    # Last inbound message was 25 hours ago -> window closed!
    lead.last_customer_message_at = datetime.now(tz=timezone.utc) - timedelta(hours=25)
    db.commit()
    lead_id = lead.id
    db.close()

    client = WhatsAppClient()
    with patch("app.services.whatsapp_client.SessionLocal", TestingSession):
        with pytest.raises(SessionWindowClosedError):
            await client.send_message(
                to="919876543222",
                message="Plain text outside 24h window",
                lead_id=lead_id,
                allow_live_ai_reply=True,
            )
    engine.dispose()


@pytest.mark.asyncio
async def test_reevaluate_endpoint_removed_and_workflow_status_intact(monkeypatch):
    engine, TestingSession, _, _ = _build_env(monkeypatch)
    from fastapi import FastAPI
    from app.api import leads as leads_api

    app = FastAPI()
    app.include_router(leads_api.router, prefix="/api")

    def _override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db

    db = TestingSession()
    lead = crud.create_lead(
        db,
        schemas.LeadCreate(
            lead_id="ext_wf_001",
            name="Workflow Status Candidate",
            phone="+919876543225",
            email="wf@example.com",
            status="Fresh Lead",
            source="Facebook Ads",
        ),
    )
    lead_id = lead.id
    db.close()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r_reeval = await client.post(f"/api/leads/{lead_id}/eligibility/reevaluate")
        assert r_reeval.status_code == 404

        r_wf = await client.get(f"/api/leads/{lead_id}/workflow-status")
        assert r_wf.status_code == 200
        body = r_wf.json()
        assert body["lead_id"] == lead_id
        assert "channels" in body
        assert "followups" in body

    engine.dispose()
