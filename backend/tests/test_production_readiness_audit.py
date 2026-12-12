"""
Production Readiness & Safety Audit Test Suite.

Covers all 24 required production-blocking verification scenarios using
strictly mocked Meta Cloud API, SMTP, Baileys bridge, and TeleCRM transports
or dry-run mode. Never sends real WhatsApp or email messages.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import aiosmtplib
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.config import settings
from app.database import Base
from app.services.awareness_email_scheduler import AwarenessEmailScheduler, _send_awareness_email
from app.services.awareness_eligibility import awareness_ineligibility_reason
from app.services.baileys_client import BaileysClient
from app.services.communication_admission_controller import CommunicationAdmissionController
from app.services.consent_service import evaluate_lead_consent
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.email_service import EmailService, PermanentSMTPError
from app.services.failed_message_recovery import (
    recover_failed_greeting,
    recover_failed_messages_sequentially,
)
from app.services.followup_arbiter import FollowupArbiter
from app.services.followup_scheduler import FollowupScheduler
from app.services.greeting_service import (
    GreetingDecision,
    build_greeting_parameters,
    ensure_fresh_lead_greeting,
    enqueue_fresh_lead_greeting,
)
from app.services.historical_telecrm_campaign_service import HistoricalTeleCRMCampaignService
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.message_handler import MessageHandler
from app.services.meta_template_registry import MetaTemplateRegistry
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority
from app.services.status_automation_engine import StatusAutomationEngine
from app.services.telecrm_service import NormalisedLead
from app.services.whatsapp_client import (
    LeadOptedOutError,
    MetaTemplateNotFoundError,
    MetaTemplateParamCountMismatchError,
    SessionWindowClosedError,
    WhatsAppClient,
)


@pytest.fixture
def isolated_db(monkeypatch):
    """Create an isolated in-memory SQLite DB and bind SessionLocal across services."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    for target in (
        "app.database.SessionLocal",
        "app.services.whatsapp_client.SessionLocal",
        "app.services.email_service.SessionLocal",
        "app.services.outbound_queue.SessionLocal",
        "app.services.followup_scheduler.SessionLocal",
        "app.services.lead_sync_scheduler.SessionLocal",
        "app.services.lead_communication_queue.SessionLocal",
        "app.services.email_pacing_scheduler.SessionLocal",
        "app.services.awareness_email_scheduler.SessionLocal",
        "app.services.status_automation_engine.SessionLocal",
        "app.services.failed_message_recovery.SessionLocal",
        "app.services.historical_telecrm_campaign_service.SessionLocal",
    ):
        monkeypatch.setattr(target, TestingSessionLocal, raising=False)

    session = TestingSessionLocal()
    try:
        yield session, TestingSessionLocal
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def outbound_on(monkeypatch):
    """Enable OUTBOUND_AUTOMATION_ENABLED only inside controlled mocked tests."""
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    yield


def _create_fresh_lead(
    db,
    *,
    name: str = "Aarav Sharma",
    phone: str | None = None,
    email: str | None = None,
    historical_import: bool = False,
    opted_out: bool = False,
    marketing_opted_out: bool = False,
    status: str = "Fresh Lead",
    data: dict | None = None,
) -> models.Lead:
    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"telecrm_prod_{uid}",
        name=name,
        phone=phone if phone is not None else f"9198{uuid.uuid4().int % 100000000:08d}",
        email=email if email is not None else f"candidate_{uid}@example.com",
        status=status,
        source="TeleCRM",
        historical_import=historical_import,
        opted_out=opted_out,
        marketing_opted_out=marketing_opted_out,
        conversation_state="NEW",
        created_at=datetime.now(tz=timezone.utc),
        data=data or {},
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


def _grant_consent(
    db,
    lead_id: int,
    channel: str,
    source: str = "website_form_checkbox",
    ts: datetime | None = None,
) -> models.LeadConsentRecord:
    return HistoricalTeleCRMCampaignService.record_consent(
        db=db,
        lead_id=lead_id,
        channel=channel,
        consent_granted=True,
        consent_source=source,
        consent_timestamp=ts or datetime.now(tz=timezone.utc),
    )


# ── 1 & 2. Fresh Lead WhatsApp Consent vs Missing WhatsApp Consent ───────────

@pytest.mark.asyncio
async def test_01_fresh_lead_with_valid_whatsapp_consent(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)
    _grant_consent(db, lead.id, "whatsapp", source="meta_lead_ad_form")

    consent = evaluate_lead_consent(db, lead, "whatsapp")
    assert consent.allowed is True
    assert consent.status == "GRANTED"
    assert consent.consent_source == "meta_lead_ad_form"
    assert consent.consent_timestamp is not None

    admission = CommunicationAdmissionController.evaluate_admission(db, lead.id, channel="whatsapp")
    assert admission.allowed is True

    decision, _, _ = ensure_fresh_lead_greeting(lead, db)
    assert decision == GreetingDecision.SEND_NEW

    wa = WhatsAppClient()
    with patch.object(wa, "_post_meta_graph_api", AsyncMock(return_value={"success": True, "wamid": "wamid.ok.1"})) as mock_post:
        res = await wa.send_template(
            to=lead.phone,
            template_name="aa_freshlead_welcome_v1",
            template_params=["Aarav Sharma", "Lokha"],
            lead_id=lead.id,
            request_id="req_01",
        )
    assert res["success"] is True
    assert res["wamid"] == "wamid.ok.1"
    mock_post.assert_awaited_once()


@pytest.mark.asyncio
async def test_02_fresh_lead_without_whatsapp_consent_blocked_everywhere(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db, opted_out=False, marketing_opted_out=False)

    consent = evaluate_lead_consent(db, lead, "whatsapp")
    assert consent.allowed is False
    assert consent.status == "UNAVAILABLE_PENDING_REVIEW"

    admission = CommunicationAdmissionController.evaluate_admission(db, lead.id, channel="whatsapp")
    assert admission.allowed is False

    decision, _, reason = ensure_fresh_lead_greeting(lead, db)
    assert decision != GreetingDecision.SEND_NEW
    assert "consent" in (reason or "").lower() or "unavailable" in (reason or "").lower()

    wa = WhatsAppClient()
    with patch.object(wa, "_post_meta_graph_api", AsyncMock()) as mock_post:
        res = await wa.send_template(
            to=lead.phone,
            template_name="aa_freshlead_welcome_v1",
            template_params=["Aarav Sharma", "Lokha"],
            lead_id=lead.id,
            request_id="req_02",
        )
    assert res["success"] is False
    assert res["status"] == "suppressed"
    mock_post.assert_not_called()

    lead.welcome_whatsapp_sent = True
    lead.greeting_sent_at = datetime.now(tz=timezone.utc) - timedelta(hours=1)
    db.commit()
    assert FollowupScheduler.schedule_initial_followups(db, lead.id, lead.greeting_sent_at, request_id="req_02_fu") == 0


# ── 3 & 4. Fresh Lead Email Consent vs Missing Email Consent ─────────────────

@pytest.mark.asyncio
async def test_03_fresh_lead_with_valid_email_consent(isolated_db, outbound_on, monkeypatch):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)
    _grant_consent(db, lead.id, "email", source="webinar_signup")

    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@example.com")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "test-secret")

    admission = CommunicationAdmissionController.evaluate_admission(db, lead.id, channel="email")
    assert admission.allowed is True

    es = EmailService()
    with patch.object(es, "_smtp_send", AsyncMock(return_value="250 OK")) as mock_smtp:
        detail = await es.send_welcome_email_detailed(
            name=lead.name,
            email=lead.email,
            lead_id=lead.id,
        )
    assert detail["success"] is True
    assert detail["status"] == "sent"
    mock_smtp.assert_awaited_once()


@pytest.mark.asyncio
async def test_04_fresh_lead_without_email_consent_blocked_everywhere(isolated_db, outbound_on, monkeypatch):
    db, _ = isolated_db
    lead = _create_fresh_lead(db, opted_out=False, marketing_opted_out=False)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@example.com")

    assert CommunicationAdmissionController.evaluate_admission(db, lead.id, channel="email").allowed is False
    assert EmailPacingScheduler().enqueue_lead(lead.id, "req_04") is None
    assert "consent" in (awareness_ineligibility_reason(lead, db=db) or "")

    es = EmailService()
    with patch.object(es, "_smtp_send", AsyncMock()) as mock_smtp:
        detail = await es.send_welcome_email_detailed(
            name=lead.name,
            email=lead.email,
            lead_id=lead.id,
        )
    assert detail["success"] is False
    assert detail["status"] == "suppressed"
    mock_smtp.assert_not_called()

    status_res = StatusAutomationEngine.process_status_change(db, lead.id, "Call Not Picked")
    assert status_res["email_triggered"] is False


# ── 5, 6, 7. Revoked Consent, Missing Timestamp, Missing Source ──────────────

def test_05_revoked_consent_fails_closed(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)
    rec = _grant_consent(db, lead.id, "whatsapp", source="landing_page")
    rec.revoked_at = datetime.now(tz=timezone.utc)
    db.commit()

    res = evaluate_lead_consent(db, lead, "whatsapp")
    assert res.allowed is False
    assert res.status == "DENIED"
    assert "revoked" in res.reason


def test_06_missing_or_invalid_consent_timestamp_rejected(isolated_db, outbound_on):
    db, _ = isolated_db
    # DB schema & record_consent both reject missing timestamp (never fabricated)
    lead_db = _create_fresh_lead(db)
    with pytest.raises(ValueError):
        HistoricalTeleCRMCampaignService.record_consent(
            db, lead_db.id, "whatsapp", True, "telecrm_form", None  # type: ignore[arg-type]
        )

    # Mocked/detached record missing timestamp must also fail closed in evaluate_lead_consent
    detached_rec = models.LeadConsentRecord(
        id=999,
        lead_id=lead_db.id,
        channel="whatsapp",
        consent_granted=True,
        consent_source="telecrm_form",
        consent_timestamp=None,
    )
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.order_by.return_value.first.return_value = detached_rec
    r1 = evaluate_lead_consent(mock_db, lead_db, "whatsapp")
    assert r1.allowed is False
    assert "timestamp" in r1.reason.lower()

    # Payload consent missing timestamp
    lead_payload = _create_fresh_lead(db, data={
        "fields": {"email_consent": True, "email_consent_source": "web_form"}
    })
    r2 = evaluate_lead_consent(db, lead_payload, "email")
    assert r2.allowed is False
    assert "timestamp" in r2.reason

    # Payload consent with unparseable timestamp
    lead_bad_ts = _create_fresh_lead(db, data={
        "fields": {
            "whatsapp_consent": True,
            "whatsapp_consent_source": "web_form",
            "whatsapp_consent_timestamp": "not-a-timestamp",
        }
    })
    r3 = evaluate_lead_consent(db, lead_bad_ts, "whatsapp")
    assert r3.allowed is False


def test_07_missing_consent_source_rejected(isolated_db, outbound_on):
    db, _ = isolated_db
    lead_db = _create_fresh_lead(db)
    db.add(models.LeadConsentRecord(
        lead_id=lead_db.id,
        channel="email",
        consent_granted=True,
        consent_source="",
        consent_timestamp=datetime.now(tz=timezone.utc),
    ))
    db.commit()
    r1 = evaluate_lead_consent(db, lead_db, "email")
    assert r1.allowed is False

    lead_payload = _create_fresh_lead(db, data={
        "fields": {
            "whatsapp_consent": True,
            "whatsapp_consent_timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }
    })
    r2 = evaluate_lead_consent(db, lead_payload, "whatsapp")
    assert r2.allowed is False
    assert "source" in r2.reason


# ── 8 & 9. Global Opt-Out & Marketing Opt-Out ────────────────────────────────

@pytest.mark.asyncio
async def test_08_global_opt_out_blocks_all_candidate_channels(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db, opted_out=True)
    _grant_consent(db, lead.id, "whatsapp")
    _grant_consent(db, lead.id, "email")

    assert evaluate_lead_consent(db, lead, "whatsapp").reason == "global_opt_out"
    assert evaluate_lead_consent(db, lead, "email").reason == "global_opt_out"

    wa = WhatsAppClient()
    with pytest.raises(LeadOptedOutError):
        await wa.send_template(
            to=lead.phone,
            template_name="aa_freshlead_welcome_v1",
            template_params=["Aarav", "Lokha"],
            lead_id=lead.id,
        )

    es = EmailService()
    with patch.object(es, "_smtp_send", AsyncMock()) as mock_smtp:
        assert await es.send_conversational_reply(lead.email, lead.name, "Re: Course", "Reply", "<p>Reply</p>") is False
        mock_smtp.assert_not_called()


def test_09_marketing_opt_out_overrides_prior_consent(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db, marketing_opted_out=True)
    _grant_consent(db, lead.id, "whatsapp")
    _grant_consent(db, lead.id, "email")

    wa_c = evaluate_lead_consent(db, lead, "whatsapp")
    em_c = evaluate_lead_consent(db, lead, "email")
    assert wa_c.allowed is False and wa_c.reason == "marketing_opt_out"
    assert em_c.allowed is False and em_c.reason == "marketing_opt_out"

    dec = FollowupArbiter.evaluate(db, lead.id, "INITIAL_30M")
    assert dec.allowed is False
    assert dec.status == "CANCEL"
    assert dec.reason == "candidate_opted_out"


# ── 10. Historical Lead Exclusion ────────────────────────────────────────────

def test_10_historical_lead_excluded_and_flag_preserved(isolated_db, outbound_on):
    db, _ = isolated_db
    hist = _create_fresh_lead(db, historical_import=True, status="Fresh Lead")

    assert CommunicationAdmissionController.evaluate_admission(db, hist.id, channel="whatsapp").allowed is False
    dec = FollowupArbiter.evaluate(db, hist.id, "INITIAL_30M")
    assert dec.allowed is False and dec.reason == "historical_lead_excluded"
    greet_dec, _, _ = ensure_fresh_lead_greeting(hist, db)
    assert greet_dec == GreetingDecision.TERMINAL

    db.refresh(hist)
    assert hist.historical_import is True


# ── 11. Duplicate TeleCRM Polling Event ──────────────────────────────────────

@pytest.mark.asyncio
async def test_11_duplicate_telecrm_polling_event_idempotent(isolated_db, outbound_on):
    db, _ = isolated_db
    scheduler = LeadSyncScheduler()
    now_utc = datetime.now(tz=timezone.utc)
    ext_id = f"telecrm_dup_{uuid.uuid4().hex[:8]}"
    phone = f"+9197{uuid.uuid4().int % 100000000:08d}"

    norm = NormalisedLead(
        lead_id=ext_id,
        name="Dup Lead",
        phone=phone,
        email="dup@example.com",
        status="Fresh Lead",
        source="TeleCRM",
        created_at=now_utc,
        raw_payload={
            "lead_id": ext_id,
            "whatsapp_consent": True,
            "whatsapp_consent_source": "telecrm_form",
            "whatsapp_consent_timestamp": now_utc.isoformat(),
        },
    )

    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif, \
         patch("app.services.outbound_queue.get_outbound_queue") as mock_oq:
        mock_notif.return_value.enqueue_notification_in_tx = MagicMock()
        mock_oq.return_value.push = MagicMock(return_value=True)
        first = await scheduler._process_lead(norm, is_historical_mode=False)
        second = await scheduler._process_lead(norm, is_historical_mode=False)

    assert first is True
    assert second is False
    assert db.query(models.Lead).filter(models.Lead.lead_id == ext_id).count() == 1


# ── 12 & 13. Candidate Reply & Human Handoff Stop Follow-ups ─────────────────

@pytest.mark.asyncio
async def test_12_candidate_reply_stops_initial_followups(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db, status="Fresh Lead")
    _grant_consent(db, lead.id, "whatsapp")
    anchor = datetime.now(tz=timezone.utc) - timedelta(minutes=2)
    lead.welcome_whatsapp_sent = True
    lead.greeting_sent_at = anchor
    lead.greeting_delivered_at = anchor
    lead.awaiting_response = True
    lead.conversation_state = "WAITING_FOR_REPLY"
    db.commit()

    scheduled = FollowupScheduler.schedule_initial_followups(db, lead.id, anchor, request_id="req_12_sched")
    assert scheduled == 4

    with patch("app.services.ai_gateway.AIGateway.process_message", new=AsyncMock(return_value=MagicMock(reply_text="Sure!", handoff_required=False, handoff_reason=None, retrieved_context=[], intent="fees", validation_passed=True, final_response_contract={}))) , \
         patch("app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound", return_value=(False, "mock_stop")), \
         patch.object(MessageHandler, "_notify_conversation_started", AsyncMock()):
        await MessageHandler.process_incoming_message(
            from_number=lead.phone,
            phone=lead.phone,
            message="Hi, what are the program fees?",
            request_id="req_reply_12",
            message_id=f"wamid.in.{uuid.uuid4().hex[:6]}",
        )

    db.refresh(lead)
    assert lead.initial_followup_sequence_stopped is True
    assert "replied" in (lead.sequence_stop_reason or "")
    pending_rows = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == lead.id,
        models.LeadFollowupSchedule.status == "PENDING",
    ).all()
    assert len(pending_rows) == 0

    dec = FollowupArbiter.evaluate(db, lead.id, "INITIAL_30M")
    assert dec.allowed is False
    assert dec.status == "CANCEL"


def test_13_human_handoff_stops_followups(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)
    _grant_consent(db, lead.id, "whatsapp")
    lead.handoff_active = True
    lead.conversation_state = "HANDOFF_ACTIVE"
    db.commit()

    dec = FollowupArbiter.evaluate(db, lead.id, "INITIAL_5M")
    assert dec.allowed is False
    assert dec.status == "CANCEL"
    assert dec.reason == "human_handoff_active"


# ── 14. Consent Revocation While Message Is Queued ───────────────────────────

@pytest.mark.asyncio
async def test_14_consent_revoked_while_queued_blocks_delayed_dispatch(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)
    _grant_consent(db, lead.id, "whatsapp")
    _grant_consent(db, lead.id, "email")

    # Simulate delayed/queued items created while consent was valid
    comm_item = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}_{uuid.uuid4().hex[:6]}",
        task_category="GREETING",
        status="PENDING",
    )
    email_item = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id=f"email_{lead.id}_{uuid.uuid4().hex[:6]}",
        status="SCHEDULED",
        scheduled_send_at=datetime.now(tz=timezone.utc),
    )
    db.add_all([comm_item, email_item])
    db.commit()
    db.refresh(comm_item)
    db.refresh(email_item)

    # Revoke consent before workers dispatch
    HistoricalTeleCRMCampaignService.record_opt_out(
        db, lead.id, opt_out_type="marketing", reason="revoked_in_queue"
    )

    # 1. LeadCommunicationQueue must suppress before WhatsAppClient call
    comm_svc = LeadCommunicationQueueService()
    with patch("app.services.whatsapp_client.WhatsAppClient.send_template", AsyncMock()) as mock_wa:
        await comm_svc._process_queue_item(comm_item)
        mock_wa.assert_not_called()

    # 2. EmailPacingScheduler must suppress before SMTP call
    email_svc = EmailPacingScheduler()
    with patch("app.services.email_service.EmailService.send_welcome_email", AsyncMock()) as mock_em:
        await email_svc._process_email_task(email_item)
        mock_em.assert_not_called()

    # 3. OutboundQueue._send_whatsapp must suppress before WhatsAppClient call
    oq = OutboundQueue()
    with patch("app.services.whatsapp_client.WhatsAppClient.send_message", AsyncMock()) as mock_oq_wa:
        with pytest.raises((LeadOptedOutError, ValueError)):
            await oq._send_whatsapp(
                {
                    "lead_id": lead.id,
                    "phone": lead.phone,
                    "message_type": "template",
                    "template_name": "aa_freshlead_welcome_v1",
                    "template_params": [lead.name, "Lokha"],
                },
                "req_oq_revoked",
            )
        mock_oq_wa.assert_not_called()


# ── 15. Closed WhatsApp Session Window ───────────────────────────────────────

@pytest.mark.asyncio
async def test_15_closed_whatsapp_session_window_blocks_freeform_text(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)
    _grant_consent(db, lead.id, "whatsapp")
    lead.last_customer_message_at = datetime.now(tz=timezone.utc) - timedelta(hours=25)
    lead.welcome_whatsapp_sent = True
    lead.greeting_sent_at = datetime.now(tz=timezone.utc) - timedelta(hours=26)
    db.commit()

    wa = WhatsAppClient()
    assert wa.is_session_window_open(lead) is False
    with pytest.raises(SessionWindowClosedError):
        await wa.send_text(
            to=lead.phone,
            text="Freeform text outside 24h window",
            lead_id=lead.id,
            request_id="req_window_15",
        )

    with patch("app.services.followup_arbiter.is_business_hours", return_value=True):
        dec = FollowupArbiter.evaluate(db, lead.id, "INITIAL_30M")
    assert dec.allowed is False
    assert dec.status == "DEFER"
    assert dec.reason == "whatsapp_session_window_closed"


# ── 16, 17, 18. Meta Templates Validation & v1/v2 Parameters ─────────────────

@pytest.mark.asyncio
async def test_16_invalid_or_blacklisted_meta_template_rejected(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)
    _grant_consent(db, lead.id, "whatsapp")

    ok_bad, _ = MetaTemplateRegistry.validate_preflight("non_existent_tmpl_xyz", "en_US", [])
    assert ok_bad is False
    ok_lang, _ = MetaTemplateRegistry.validate_preflight("aa_freshlead_welcome_v1", "fr", ["A", "B"])
    assert ok_lang is False

    wa = WhatsAppClient()
    with pytest.raises(MetaTemplateNotFoundError):
        await wa.send_template(
            to=lead.phone,
            template_name="aa_freshlead_welcome_unregistered",
            template_params=["A"],
            lead_id=lead.id,
        )


@pytest.mark.asyncio
async def test_17_incorrect_meta_template_param_count_rejected(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)
    _grant_consent(db, lead.id, "whatsapp")

    ok_1, _ = MetaTemplateRegistry.validate_preflight("aa_freshlead_welcome_v2", "en_US", ["OnlyOne"])
    assert ok_1 is False
    ok_empty, _ = MetaTemplateRegistry.validate_preflight("aa_freshlead_welcome_v2", "en_US", ["Aarav", "   "])
    assert ok_empty is False

    wa = WhatsAppClient()
    with pytest.raises(MetaTemplateParamCountMismatchError):
        await wa.send_template(
            to=lead.phone,
            template_name="aa_freshlead_welcome_v2",
            template_params=["OnlyOne"],
            lead_id=lead.id,
        )


def test_18_v1_and_v2_welcome_template_parameters_consistent(isolated_db, monkeypatch):
    db, _ = isolated_db
    lead = _create_fresh_lead(db, name="Priya Verma")

    for tmpl in ("aa_freshlead_welcome_v1", "aa_freshlead_welcome_v2"):
        spec, params = MetaTemplateRegistry.extract_parameters_for_template(tmpl, lead)
        assert spec.expected_param_count == 2
        assert spec.variables == ["lead_name", "consultant_name"]
        assert len(params) == 2
        assert params[0] == "Priya Verma"
        assert isinstance(params[1], str) and len(params[1].strip()) > 0
        ok, _ = MetaTemplateRegistry.validate_preflight(tmpl, spec.language, params)
        assert ok is True

        monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", tmpl)
        resolved_name, resolved_params = build_greeting_parameters(lead)
        assert resolved_name == tmpl
        assert resolved_params == params


# ── 19 & 20. Email & WhatsApp Recovery Paths ─────────────────────────────────

@pytest.mark.asyncio
async def test_19_email_recovery_transient_retry_succeeds(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)
    _grant_consent(db, lead.id, "email")

    es = EmailService()
    with patch("app.services.email_service.RETRY_DELAY_SECONDS", 0.01), \
         patch.object(
             es,
             "_smtp_send",
             AsyncMock(side_effect=[aiosmtplib.SMTPServerDisconnected("temp drop"), "250 OK"]),
         ) as mock_smtp:
        outcome = {}
        ok = await es._send_with_retry(
            to_email=lead.email,
            to_name=lead.name,
            subject="Welcome",
            plain_text="Hello",
            html="<p>Hello</p>",
            event_tag="WELCOME_EMAIL",
            lead_id=lead.id,
            outcome_out=outcome,
        )
    assert ok is True
    assert outcome["status"] == "sent"
    assert mock_smtp.await_count == 2


@pytest.mark.asyncio
async def test_20_whatsapp_greeting_recovery_respects_consent_and_v2(isolated_db, outbound_on, monkeypatch):
    db, _ = isolated_db
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v2")
    lead_consented = _create_fresh_lead(db, name="Rohan Mehta")
    _grant_consent(db, lead_consented.id, "whatsapp")

    lead_unconsented = _create_fresh_lead(db, name="NoConsent Lead")

    with patch("app.services.whatsapp_client.WhatsAppClient.send_template", AsyncMock(return_value={"success": True, "wamid": "wamid.rec.1"})) as mock_wa:
        res_ok = await recover_failed_greeting(lead_id=lead_consented.id, force_manual=False, enqueue_only=False, db=db)
        res_blk = await recover_failed_greeting(lead_id=lead_unconsented.id, force_manual=False, enqueue_only=False, db=db)

    assert res_ok["success"] is True
    assert mock_wa.call_args.kwargs["template_name"] == "aa_freshlead_welcome_v2"
    assert len(mock_wa.call_args.kwargs["template_params"]) == 2
    assert mock_wa.call_args.kwargs["template_params"][0].startswith("Rohan")
    assert res_blk["success"] is False
    assert res_blk["code"] == "CONSENT_SUPPRESSED"
    assert mock_wa.await_count == 1


# ── 21. Internal CRM Group Notification Without Candidate Marketing Consent ──

@pytest.mark.asyncio
async def test_21_internal_crm_group_allowed_without_candidate_consent_never_personal_phone(isolated_db):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)  # NO marketing consent granted!

    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
    grp_consent = evaluate_lead_consent(db, lead, "crm_group", group_name="Crm Testing")
    assert grp_consent.allowed is True
    assert grp_consent.status == "OPERATIONAL_EXEMPT"

    # Must block internal group routing if targeted at candidate's personal phone
    bad_target = evaluate_lead_consent(db, lead, "crm_group", recipient=lead.phone)
    assert bad_target.allowed is False

    wa = WhatsAppClient()
    with patch("app.services.baileys_client.BaileysClient.send_group_notification", AsyncMock(return_value=MagicMock(success=True, message_id="bmsg_1", error_message=None))) as mock_b:
        res = await wa.send_message(
            to="Crm Testing",
            group_name="Crm Testing",
            message="New Fresh Lead Arrived",
            lead_id=lead.id,
        )
    assert res["success"] is True
    mock_b.assert_awaited_once()

    # Personal phone passed as group_name must fail closed in BaileysClient
    bc = BaileysClient()
    bad_res = await bc.send_group_notification(lead.phone, "Leak test", "corr_bad")
    assert bad_res.success is False
    assert bad_res.error_code == "INVALID_GROUP_TARGET"


# ── 22. Outbound Master Switch Disabled ──────────────────────────────────────

def test_22_outbound_switches_disabled_by_default(isolated_db, monkeypatch):
    db, _ = isolated_db
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
    assert settings.OUTBOUND_AUTOMATION_ENABLED is False
    assert settings.TELECRM_POLLING_ENABLED is False
    assert settings.CATCHUP_CAMPAIGN_ENABLED is False
    assert settings.HISTORICAL_TELECRM_CAMPAIGN_ENABLED is False
    assert settings.INITIAL_SYNC_SKIP_COMMUNICATION is True
    assert settings.RUN_FOLLOWUP_SCHEDULER is False

    lead = _create_fresh_lead(db)
    _grant_consent(db, lead.id, "whatsapp")
    _grant_consent(db, lead.id, "email")

    oq = OutboundQueue()
    assert oq.push("whatsapp", {"lead_id": lead.id, "phone": lead.phone, "queue_lane": QueueLane.CUSTOMER_META}, "req_22a") is False
    assert oq.push("email", {"lead_id": lead.id, "email": lead.email, "queue_lane": QueueLane.EMAIL}, "req_22b") is False
    assert oq.push("whatsapp", {"group_name": "Crm Testing", "message": "Op alert", "crm_notification": True, "queue_lane": QueueLane.CRM_BAILEYS}, "req_22c") is True


# ── 23. Scheduler Restart and Idempotency ────────────────────────────────────

@pytest.mark.asyncio
async def test_23_scheduler_restart_recovery_idempotency_and_consent_recheck(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)
    _grant_consent(db, lead.id, "whatsapp")

    # Already delivered event must not recover; revoked queued event must be suppressed
    delivered_ev = crud.create_communication_event(
        db,
        schemas.CommunicationEventCreate(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            message="Already sent",
            delivery_status="DELIVERED",
            template_name="aa_freshlead_welcome_v1",
            template_params=[lead.name, "Lokha"],
        ),
    )
    assert delivered_ev.delivery_status == "DELIVERED"

    lead2 = _create_fresh_lead(db)
    _grant_consent(db, lead2.id, "whatsapp")
    queued_ev = crud.create_communication_event(
        db,
        schemas.CommunicationEventCreate(
            lead_id=lead2.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead2.phone,
            message="Queued before opt-out",
            delivery_status="QUEUED",
            template_name="aa_freshlead_welcome_v1",
            template_params=[lead2.name, "Lokha"],
        ),
    )
    # Revoke consent before scheduler restart recovery runs
    HistoricalTeleCRMCampaignService.record_opt_out(db, lead2.id, opt_out_type="marketing", reason="revoked")

    oq = OutboundQueue()
    await oq._recover_queued_tasks()

    db.refresh(queued_ev)
    assert queued_ev.delivery_status in ("OPTED_OUT", "SUPPRESSED")
    assert oq.get_candidate_queue_depth() == 0


# ── 24. Provider Failure and Retry Behavior ──────────────────────────────────

@pytest.mark.asyncio
async def test_24_provider_failure_and_retry_classification(isolated_db, outbound_on):
    db, _ = isolated_db
    lead = _create_fresh_lead(db)
    _grant_consent(db, lead.id, "email")

    # Permanent SMTP error must NOT retry and must report is_permanent=True
    es = EmailService()
    with patch.object(es, "_smtp_send", AsyncMock(side_effect=PermanentSMTPError(550, "5.1.1 User Unknown"))) as mock_smtp:
        outcome = {}
        ok = await es._send_with_retry(
            to_email=lead.email,
            to_name=lead.name,
            subject="Hi",
            plain_text="Hi",
            html="<p>Hi</p>",
            event_tag="WELCOME_EMAIL",
            lead_id=lead.id,
            outcome_out=outcome,
        )
    assert ok is False
    assert outcome["is_permanent"] is True
    assert mock_smtp.await_count == 1

    # Baileys bridge returning HTTP 200 without messageId must NOT count as delivered
    bc = BaileysClient()
    fake_resp = MagicMock(status_code=200)
    fake_resp.json.return_value = {"success": True}  # missing messageId
    with patch.object(bc, "_resolve_group_jid", AsyncMock(return_value="120363426881135941@g.us")), \
         patch("httpx.AsyncClient.post", AsyncMock(return_value=fake_resp)):
        b_res = await bc.send_group_notification("Crm Testing", "Alert", "corr_24")
    assert b_res.success is False
    assert b_res.error_code == "BAILEYS_UNCONFIRMED_SEND"
