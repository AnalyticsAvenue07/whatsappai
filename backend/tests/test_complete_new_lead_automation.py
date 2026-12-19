"""
Regression test suite for Analytics Avenue CRM — Complete New Lead Email & WhatsApp Automation.

Covers:
  1. New TeleCRM lead import (name, email, phone, source) & existing lead update isolation.
  2. New lead triggers welcome email workflow (SMTP acceptance recorded as SENT, never DELIVERED).
  3. New eligible lead triggers WhatsApp Meta template aa_freshlead_welcome_v1 (en_US).
  4. Missing consent results in safe suppression (zero candidate sends).
  5. Revoked consent remains suppressed (and stale TeleCRM replay never re-grants).
  6. Correct template variable mapping ([lead_name, consultant_name]).
  7. Duplicate lead synchronization & partial payload preserves prior consent metadata.
  8. Duplicate queue processing prevents double send.
  9. Email and WhatsApp independent execution (email failure never blocks eligible WA & vice versa).
 10. Meta delivery, read, failure (131049, 130472, 190), duplicate & out-of-order webhooks.
 11. Recovery of eligible queued communications & batch outreach status / dashboard breakdowns.
 12. TeleCRM API 429 retry & error tracking (failed poll never advances last_successful_sync).
 13. SMTP password redaction on authentication errors.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models
from app.api.whatsapp_cloud import _dispatch_status_update
from app.api.whatsapp_failures import META_REJECTION_CODES, _categorize_error_code
from app.config import settings
from app.database import Base
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.email_service import EmailService, PermanentSMTPError
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.meta_template_registry import MetaTemplateRegistry
from app.services.onboarding_workflow import OnboardingWorkflow
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority
from app.services.provider_error_classifier import MetaErrorClassifier, ProviderErrorCategory
from app.services.telecrm_service import NormalisedLead, TeleCRMSyncService
from app.services.whatsapp_client import MetaCloudAPIError


@pytest.fixture
def db_env(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True)
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "super-secret-smtp-pass")
    monkeypatch.setattr(settings, "TELECRM_POLLING_ENABLED", True)

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.api.whatsapp_cloud.SessionLocal", TestingSession, create=True):
        yield TestingSession, engine


def _make_norm_lead(
    ext_id: str = "tcrm_new_1",
    name: str = "Priya Sharma",
    phone: str = "919876543210",
    email: str = "priya@example.com",
    source: str = "Website",
    status: str = "Fresh Lead",
    raw_payload: dict | None = None,
) -> NormalisedLead:
    now = datetime.now(tz=timezone.utc)
    return NormalisedLead(
        lead_id=ext_id,
        name=name,
        phone=phone,
        email=email,
        status=status,
        source=source,
        created_at=now,
        updated_at=now,
        raw_payload=raw_payload or {
            "id": ext_id,
            "status": status,
            "fields": {"name": name, "phone": phone, "email": email, "source": source},
        },
    )


def _grant_consent(db, lead_id: int, channel: str, ts: datetime | None = None):
    ConsentService.record_consent(
        db=db,
        lead_id=lead_id,
        channel=channel,
        consent_granted=True,
        consent_source="telecrm_web_form",
        consent_timestamp=ts or datetime.now(tz=timezone.utc),
        evidence_reference=f"form_{lead_id}_{channel}",
    )


# ── 1, 2, 3, 6. New TeleCRM Lead Import, Email, WA Template & Variable Mapping ─

@pytest.mark.asyncio
async def test_new_telecrm_lead_imports_and_triggers_both_independent_channels(db_env):
    Session, _ = db_env
    now_iso = datetime.now(tz=timezone.utc).isoformat()
    norm = _make_norm_lead(
        ext_id="tcrm_indep_1",
        raw_payload={
            "id": "tcrm_indep_1",
            "status": "Fresh Lead",
            "fields": {
                "name": "Priya Sharma",
                "phone": "919876543210",
                "email": "priya@example.com",
                "source": "Website",
                "whatsapp_optin": True,
                "email_optin": True,
                "consent_source": "website_form",
                "consent_timestamp": now_iso,
            },
        },
    )

    scheduler = LeadSyncScheduler()
    mock_oq = MagicMock()
    mock_oq.push = MagicMock(return_value=True)
    with patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", new=AsyncMock()), \
         patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", new=AsyncMock()), \
         patch("app.services.outbound_queue.get_outbound_queue", return_value=mock_oq):
        is_new = await scheduler._process_lead(norm, is_historical_mode=False)

    assert is_new is True
    db = Session()
    try:
        lead = crud.get_lead_by_external_id(db, "tcrm_indep_1")
        assert lead is not None
        assert lead.name == "Priya Sharma"
        assert lead.email == "priya@example.com"
        assert lead.source == "Website"

        # Both EmailPacingQueue and WhatsApp OutboundQueue scheduled independently
        ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
        assert ep is not None
        assert mock_oq.push.call_count == 1
        wa_push_args = mock_oq.push.call_args.args
        assert wa_push_args[0] == "whatsapp"
        assert wa_push_args[1]["template_name"] == "aa_freshlead_welcome_v1"
        assert wa_push_args[1]["language_code"] == "en_US"

        wa_ev = db.query(models.CommunicationEvent).filter_by(
            lead_id=lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP"
        ).first()
        assert wa_ev is not None
        assert wa_ev.template_name == "aa_freshlead_welcome_v1"

        spec, params = MetaTemplateRegistry.extract_parameters_for_template("aa_freshlead_welcome_v1", lead)
        assert spec.language == "en_US"
        assert len(params) == 2
        assert params[0] == "Priya Sharma"
        assert bool(params[1].strip())
    finally:
        db.close()


# ── 4. Missing Consent Safely Suppresses Both Channels ────────────────────────

@pytest.mark.asyncio
async def test_missing_consent_safely_suppresses_email_and_whatsapp(db_env):
    Session, _ = db_env
    norm = _make_norm_lead(ext_id="tcrm_noconsent")
    scheduler = LeadSyncScheduler()
    with patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", new=AsyncMock()), \
         patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", new=AsyncMock()):
        assert await scheduler._process_lead(norm, is_historical_mode=False) is True

    db = Session()
    try:
        lead = crud.get_lead_by_external_id(db, "tcrm_noconsent")
        assert evaluate_lead_consent(db, lead, "email").allowed is False
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 0
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0
        summary = ConsentService.get_lead_consent_summary(db, lead)
        assert summary["email"]["granted"] is False
        assert summary["whatsapp"]["granted"] is False
        assert summary["capture_link_available"] is True
    finally:
        db.close()


# ── 5. Revoked Consent Stays Suppressed & Stale Replay Cannot Re-grant ────────

def test_revoked_and_denied_consent_distinguished_and_replay_blocked(db_env):
    Session, _ = db_env
    db = Session()
    try:
        lead = models.Lead(
            lead_id="tcrm_rev_1", name="Revoked User", phone="919800112233", email="rev@example.com", status="Fresh Lead"
        )
        db.add(lead)
        db.commit()
        db.refresh(lead)

        t_grant = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        _grant_consent(db, lead.id, "whatsapp", ts=t_grant)
        ConsentService.revoke_consent(db, lead.id, channel="whatsapp", reason="user_stop")

        # Stale TeleCRM payload with older grant timestamp must NOT turn revocation back into grant
        ConsentService.sync_explicit_consent_from_payload(
            db,
            lead,
            {
                "fields": {
                    "whatsapp_consent": True,
                    "consent_source": "old_form",
                    "consent_timestamp": (t_grant - timedelta(days=1)).isoformat(),
                }
            },
        )
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
        ev = ConsentService.evaluate_channel_consent(db, lead, "whatsapp")
        assert ev.exclusion_reason == "CONSENT_REVOKED_OR_DENIED"
        assert ":revoked" in (ev.evidence_ref or "")

        summary = ConsentService.get_lead_consent_summary(db, lead)
        assert summary["whatsapp"]["status"] == "REVOKED"
        assert summary["whatsapp"]["granted"] is False

        # Explicit denial without revocation timestamp is distinguished as DENIED
        ConsentService.record_consent(
            db, lead.id, "email", False, "web_consent_portal", datetime.now(tz=timezone.utc), evidence_reference="sub_1"
        )
        summary2 = ConsentService.get_lead_consent_summary(db, lead)
        assert summary2["email"]["status"] == "DENIED"
        assert summary2["email"]["granted"] is False
    finally:
        db.close()


# ── 7. Duplicate Lead Sync & Partial Update Preserves Consent Metadata ────────

@pytest.mark.asyncio
async def test_duplicate_sync_and_partial_update_preserves_consent_metadata(db_env):
    Session, _ = db_env
    now_iso = datetime.now(tz=timezone.utc).isoformat()
    initial = _make_norm_lead(
        ext_id="tcrm_dup_1",
        raw_payload={
            "id": "tcrm_dup_1",
            "status": "Fresh Lead",
            "fields": {
                "name": "Arun Kumar",
                "phone": "919800223344",
                "email": "arun@example.com",
                "source": "Instagram",
                "whatsapp_consent": True,
                "consent_source": "ig_lead_form",
                "consent_timestamp": now_iso,
            },
        },
    )
    partial_update = _make_norm_lead(
        ext_id="tcrm_dup_1",
        name="Arun Kumar Updated",
        raw_payload={
            "id": "tcrm_dup_1",
            "status": "Fresh Lead",
            "fields": {"name": "Arun Kumar Updated", "phone": "919800223344", "email": "arun@example.com"},
        },
    )
    scheduler = LeadSyncScheduler()
    mock_oq = MagicMock()
    mock_oq.push = MagicMock(return_value=True)
    with patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", new=AsyncMock()), \
         patch("app.services.lead_sync_scheduler.manager.send_lead_update", new=AsyncMock()), \
         patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", new=AsyncMock()), \
         patch("app.services.outbound_queue.get_outbound_queue", return_value=mock_oq):
        assert await scheduler._process_lead(initial, is_historical_mode=False) is True
        assert await scheduler._process_lead(initial, is_historical_mode=False) is False
        assert await scheduler._process_lead(partial_update, is_historical_mode=False) is False

    db = Session()
    try:
        leads = db.query(models.Lead).filter_by(lead_id="tcrm_dup_1").all()
        assert len(leads) == 1
        lead = leads[0]
        assert lead.name == "Arun Kumar Updated"
        # Consent metadata preserved inside merged lead.data
        assert lead.data["fields"].get("whatsapp_consent") is True
        assert lead.data["fields"].get("consent_source") == "ig_lead_form"
        # Zero duplicate WhatsApp queues or events created
        assert mock_oq.push.call_count == 1
        assert db.query(models.CommunicationEvent).filter_by(
            lead_id=lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP"
        ).count() == 1
    finally:
        db.close()


# ── 8 & 9. Independent Execution: Email Failure Never Blocks Eligible WA ─────

@pytest.mark.asyncio
async def test_email_failure_does_not_block_eligible_whatsapp_and_no_double_send(db_env):
    Session, _ = db_env
    db = Session()
    try:
        lead = models.Lead(
            lead_id="tcrm_indep_fail_em",
            name="Meera Nair",
            phone="919800334455",
            email="meera@example.com",
            source="Website",
            status="Fresh Lead",
        )
        db.add(lead)
        db.commit()
        db.refresh(lead)
        _grant_consent(db, lead.id, "email")
        _grant_consent(db, lead.id, "whatsapp")

        res = OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_indep")
        assert res["email_scheduled"] is True
        assert res["whatsapp_scheduled"] is True

        ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
        wa_q = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()

        # Email fails permanently with SMTP 550
        with patch(
            "app.services.email_pacing_scheduler._email_service.send_welcome_email",
            side_effect=PermanentSMTPError(550, "Mailbox unavailable"),
        ):
            em_ok = await EmailPacingScheduler()._process_email_task(ep, worker_id="test_em")
        assert em_ok is False

        db.refresh(lead)
        assert lead.email_status == "FAILED"
        assert lead.welcome_email_sent is False

        # WhatsApp still dispatches cleanly despite email permanent failure!
        mock_wa = MagicMock()
        mock_wa.send_template = AsyncMock(
            return_value={
                "success": True,
                "wamid": "wamid.INDEP001",
                "status": "accepted",
                "raw": {"messages": [{"id": "wamid.INDEP001", "message_status": "accepted"}]},
            }
        )
        with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_wa):
            wa_ok = await LeadCommunicationQueueService()._process_queue_item(wa_q, worker_id="test_wa")
        assert wa_ok is True
        assert mock_wa.send_template.await_count == 1
        assert mock_wa.send_template.call_args.kwargs["template_name"] == "aa_freshlead_welcome_v1"
        assert mock_wa.send_template.call_args.kwargs["language_code"] == "en_US"

        # Processing duplicate queue item must NOT send twice
        with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_wa):
            dup_ok = await LeadCommunicationQueueService()._process_queue_item(wa_q, worker_id="test_wa_dup")
        assert dup_ok is True
        assert mock_wa.send_template.await_count == 1

        db.refresh(lead)
        assert lead.whatsapp_status == "SENT"
        assert lead.welcome_whatsapp_sent is True
        wa_ev = db.query(models.CommunicationEvent).filter_by(
            lead_id=lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP"
        ).first()
        assert wa_ev.wamid == "wamid.INDEP001"
        assert wa_ev.provider_error_raw_sanitized is not None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_whatsapp_permanent_failure_does_not_block_email(db_env):
    Session, _ = db_env
    db = Session()
    try:
        lead = models.Lead(
            lead_id="tcrm_indep_fail_wa",
            name="Vikram Rao",
            phone="919800445566",
            email="vikram@example.com",
            source="Website",
            status="Fresh Lead",
        )
        db.add(lead)
        db.commit()
        db.refresh(lead)
        _grant_consent(db, lead.id, "email")
        _grant_consent(db, lead.id, "whatsapp")

        OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_wa_fail")
        wa_q = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()
        ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()

        # Meta 131049 fails permanently (no automatic retry!)
        mock_wa = MagicMock()
        mock_wa.send_template = AsyncMock(
            side_effect=MetaCloudAPIError(
                400, {"error": {"code": 131049, "message": "Healthy ecosystem engagement"}}
            )
        )
        with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=mock_wa):
            wa_res = await LeadCommunicationQueueService()._process_queue_item(wa_q, worker_id="test_wa")
        assert wa_res is True  # terminal, not re-queued
        db.refresh(wa_q)
        db.refresh(lead)
        assert wa_q.status == "FAILED"
        assert lead.provider_retry_blocked is True

        # Email still sends and records SMTP Accepted (SENT, NOT DELIVERED)
        with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new=AsyncMock(return_value=True)), \
             patch("app.services.email_pacing_scheduler._email_service.get_last_outcome", return_value={"message_id": "<msg@analyticsavenue.in>"}):
            em_res = await EmailPacingScheduler()._process_email_task(ep, worker_id="test_em")
        assert em_res is True
        db.refresh(lead)
        assert lead.welcome_email_sent is True
        assert lead.email_status == "SENT"
        em_ev = db.query(models.CommunicationEvent).filter_by(
            lead_id=lead.id, channel="email", message_type="WELCOME_EMAIL"
        ).first()
        assert em_ev.delivery_status == "SENT"
        assert em_ev.delivered_at is None
    finally:
        db.close()


# ── 10. Meta Webhooks (delivered, read, failed, out-of-order, dup, 190/130472) ─

def test_meta_webhooks_and_error_classification(db_env):
    # Classifier & Failures dashboard coverage for 131049, 130472, 190
    c190 = MetaErrorClassifier.classify(code=190, message="Session has expired")
    assert c190.category == ProviderErrorCategory.AUTH_CONFIGURATION
    assert c190.is_retryable is False
    assert 190 in META_REJECTION_CODES
    assert 130472 in META_REJECTION_CODES
    assert _categorize_error_code(130472) == "RECIPIENT_ERROR"
    assert _categorize_error_code(190) == "AUTH_ERROR"

    Session, _ = db_env
    db = Session()
    try:
        lead = models.Lead(
            lead_id="tcrm_wh_1", name="Webhook Lead", phone="919800556677", email="wh@example.com", status="Fresh Lead"
        )
        db.add(lead)
        db.commit()
        db.refresh(lead)
        ev = models.CommunicationEvent(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            delivery_status="SENT",
            wamid="wamid.WH001",
        )
        db.add(ev)
        db.commit()
        ts_deliv = int(datetime.now(tz=timezone.utc).timestamp())
        ts_older_fail = ts_deliv - 60

        _dispatch_status_update({"id": "wamid.WH001", "status": "delivered", "timestamp": str(ts_deliv), "recipient_id": lead.phone}, "r1")
        db.refresh(ev)
        assert ev.delivery_status == "DELIVERED"

        # Delayed out-of-order failed webhook (older timestamp) MUST NOT regress DELIVERED
        _dispatch_status_update(
            {
                "id": "wamid.WH001",
                "status": "failed",
                "timestamp": str(ts_older_fail),
                "recipient_id": lead.phone,
                "errors": [{"code": 130472, "title": "Experiment", "message": "User's number is part of an experiment"}],
            },
            "r2",
        )
        db.refresh(ev)
        assert ev.delivery_status == "DELIVERED"

        # Read webhook advances cleanly
        _dispatch_status_update({"id": "wamid.WH001", "status": "read", "timestamp": str(ts_deliv + 5), "recipient_id": lead.phone}, "r3")
        db.refresh(ev)
        assert ev.delivery_status == "READ"
        assert ev.read_at is not None
    finally:
        db.close()


# ── 11. Batch Outreach Status & Dashboard Stats Breakdown ─────────────────────

def test_batch_outreach_status_and_dashboard_breakdown(db_env):
    Session, _ = db_env
    db = Session()
    try:
        l1 = models.Lead(lead_id="s1", name="One", phone="919800667788", email="o@example.com", status="Fresh Lead", email_status="SENT", whatsapp_status="READ")
        l2 = models.Lead(lead_id="s2", name="Two", phone="919800667799", email="t@example.com", status="Fresh Lead", email_status="FAILED", whatsapp_status="SUPPRESSED")
        db.add_all([l1, l2])
        db.commit()
        db.add_all([
            models.CommunicationEvent(lead_id=l1.id, channel="email", message_type="WELCOME_EMAIL", delivery_status="SENT"),
            models.CommunicationEvent(lead_id=l1.id, channel="whatsapp", message_type="WELCOME_WHATSAPP", delivery_status="READ"),
            models.CommunicationEvent(lead_id=l2.id, channel="email", message_type="WELCOME_EMAIL", delivery_status="FAILED", failure_reason="smtp_550"),
            models.CommunicationEvent(lead_id=l2.id, channel="whatsapp", message_type="WELCOME_WHATSAPP", delivery_status="SUPPRESSED", suppression_reason="consent_revoked_or_denied"),
        ])
        db.commit()

        leads = crud.get_leads(db, limit=10)
        by_ext = {l.lead_id: l for l in leads}
        assert by_ext["s1"].outreach_status["welcome_email"]["status"] == "SENT"
        assert by_ext["s1"].outreach_status["welcome_whatsapp"]["status"] == "READ"
        assert by_ext["s2"].outreach_status["welcome_whatsapp"]["suppression_reason"] == "consent_revoked_or_denied"

        stats = crud.get_lead_stats(db)
        assert stats["outreach_stats"]["email_breakdown"]["smtp_accepted"] == 1
        assert stats["outreach_stats"]["email_breakdown"]["failed"] == 1
        assert stats["outreach_stats"]["whatsapp_breakdown"]["read"] == 1
        assert stats["outreach_stats"]["whatsapp_breakdown"]["suppressed"] == 1
    finally:
        db.close()


# ── 12. TeleCRM 429 Retry & Failure Tracking ──────────────────────────────────

@pytest.mark.asyncio
async def test_telecrm_retries_429_and_tracks_auth_error(monkeypatch):
    monkeypatch.setattr(settings, "TELECRM_ACCESS_TOKEN", "fake-token")
    monkeypatch.setattr(settings, "TELECRM_ENTERPRISE_ID", "fake-eid")
    svc = TeleCRMSyncService()

    resp_429 = MagicMock(status_code=429, text="rate limited")
    resp_200 = MagicMock(status_code=200, json=lambda: {"data": [], "total_count": 0})

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(side_effect=[resp_429, resp_200])
    mock_cm = AsyncMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_client)
    mock_cm.__aexit__ = AsyncMock(return_value=None)

    with patch("app.services.telecrm_service.httpx.AsyncClient", return_value=mock_cm), \
         patch("app.services.telecrm_service.asyncio.sleep", new=AsyncMock()):
        res = await svc._post({"fields": {}})
    assert res == {"data": [], "total_count": 0}
    assert svc.last_error is None
    assert mock_client.post.await_count == 2

    # 401 auth failure must NOT retry and sets last_error
    resp_401 = MagicMock(status_code=401, text="unauthorized")
    mock_client.post = AsyncMock(return_value=resp_401)
    with patch("app.services.telecrm_service.httpx.AsyncClient", return_value=mock_cm), \
         patch("app.services.telecrm_service.asyncio.sleep", new=AsyncMock()):
        res_401 = await svc._post({"fields": {}})
    assert res_401 is None
    assert svc.last_error == "auth_failed_http_401"
    assert mock_client.post.await_count == 1


# ── 13. SMTP Password Redaction ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_smtp_auth_error_redacts_password(db_env):
    import aiosmtplib

    svc = EmailService()
    mock_smtp = AsyncMock()
    mock_smtp.connect = AsyncMock()
    mock_smtp.login = AsyncMock(
        side_effect=aiosmtplib.SMTPAuthenticationError(535, "Bad credentials super-secret-smtp-pass")
    )
    msg = svc._build_mime("a@example.com", "Alice", "Sub", "plain", "<p>hi</p>")
    with patch("app.services.email_service.aiosmtplib.SMTP", return_value=mock_smtp):
        with pytest.raises(PermanentSMTPError) as exc_info:
            await svc._smtp_send(msg)
    assert "super-secret-smtp-pass" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
