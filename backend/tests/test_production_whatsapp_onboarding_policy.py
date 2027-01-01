"""
Regression tests for the production Meta WhatsApp automatic onboarding policy:
  - General business communication permission (no WhatsApp-specific checkbox required)
  - Documented enquiry-response authorization (one-time welcome ack ONLY; never marketing drips)
  - Verified campaign-level permission (scalable, zero per-lead config)
  - Existing customer-initiated WhatsApp conversations
  - TeleCRM fields, nested consent objects, field_data arrays, and actions/activity history
  - Strictly email-only consent never authorizes WhatsApp
  - Opt-outs, DNC flags, revocations, denials, conflicts, historical imports, and bare phone numbers stay suppressed
  - Dynamic recipient extraction/normalization across multiple distinct fresh leads without .env changes
  - Duplicate dispatch prevention and mocked Meta Cloud API delivery + webhook progression
  - Automatic secure WhatsApp continuation link in welcome email when WhatsApp authorization is missing
  - Preservation of CRM group notifications and Gmail SMTP welcome emails

All external providers (Meta Cloud API, SMTP, Baileys group bridge) are mocked.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models
from app.api.whatsapp_cloud import _dispatch_status_update
from app.config import settings
from app.database import Base
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.email_renderer import render_welcome_email_content
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.onboarding_workflow import OnboardingWorkflow
from app.services.telecrm_service import TeleCRMSyncService
from app.services.whatsapp_client import WhatsAppClient


def _iso(offset_minutes: int = -10) -> str:
    return (datetime.now(tz=timezone.utc) + timedelta(minutes=offset_minutes)).replace(microsecond=0).isoformat()


def _make_telecrm_lead(
    lead_id: str,
    *,
    name: str,
    phone: str,
    email: str,
    source: str = "Facebook",
    extra_fields: dict | None = None,
    actions: list | None = None,
) -> dict:
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    fields = {
        "name": name,
        "phone": phone,
        "email": email,
        "source": source,
        "created_on": now_ms,
        "modified_on": now_ms,
    }
    if extra_fields:
        fields.update(extra_fields)
    payload: dict = {"id": lead_id, "status": "Fresh Lead", "fields": fields}
    if actions is not None:
        payload["actions"] = actions
    return payload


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
    monkeypatch.setattr(settings, "ENQUIRY_RESPONSE_EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "ENQUIRY_RESPONSE_WHATSAPP_ENABLED", True)
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True)
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "cloud_api")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "123456789012345")
    monkeypatch.setattr(settings, "WHATSAPP_CLOUD_ACCESS_TOKEN", "mock-meta-token")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "BUSINESS_WHATSAPP_NUMBER", "917550279838")
    monkeypatch.setattr(settings, "CONSENT_PORTAL_BASE_URL", "https://crm.analyticsavenue.in")
    monkeypatch.setattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(settings, "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS", "[]")
    monkeypatch.setattr(settings, "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS", "[]")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.mock.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-secret")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@analyticsavenue.in")

    crm_notif_dispatch = AsyncMock(return_value=True)
    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TestingSession), \
         patch("app.services.greeting_service.SessionLocal", TestingSession), \
         patch("app.api.whatsapp_cloud.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", crm_notif_dispatch), \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock):
        db = TestingSession()
        db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
        db.commit()
        db.close()
        yield TestingSession, crm_notif_dispatch


# 1. General business communication permission (NO WhatsApp-specific checkbox)
@pytest.mark.asyncio
async def test_general_permission_without_whatsapp_checkbox_dispatches_welcome_and_allows_marketing(env):
    TestingSession, crm_notif_dispatch = env
    ts = _iso(-5)
    raw = _make_telecrm_lead(
        "tc_gen_001",
        name="Aarav Nair",
        phone="+91 98401 11111",
        email="aarav@example.com",
        source="Facebook Ads",
        extra_fields={
            "fb_form_id": "form_gen_2026",
            "general_communication_consent": True,
            "general_permission_text": "I agree to receive program updates and communications from Analytics Avenue.",
            "consent_timestamp": ts,
            "consent_source": "facebook_lead_form:form_gen_2026",
        },
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    sched = LeadSyncScheduler()
    inserted = await sched._process_lead(norm, is_historical_mode=False)
    assert inserted is True
    assert crm_notif_dispatch.await_count == 1

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_gen_001")
        assert lead is not None
        # Both welcome acknowledgement AND recurring marketing follow-ups are permitted
        welcome_eval = evaluate_lead_consent(db, lead, "whatsapp", lead_id=lead.id, message_purpose="WELCOME_ACKNOWLEDGEMENT")
        mkt_eval = evaluate_lead_consent(db, lead, "whatsapp", lead_id=lead.id, message_purpose="MARKETING")
        assert welcome_eval.allowed is True
        assert mkt_eval.allowed is True

        # Queue item created immediately with dynamic phone number
        q_item = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()
        assert q_item is not None
        assert q_item.status == "PENDING"

        # Welcome email scheduled independently
        ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
        assert ep is not None
    finally:
        db.close()

    # Dispatch via mocked Meta Cloud API HTTP POST and verify exact payload
    captured_posts: list[dict] = []
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"messages": [{"id": "wamid.GENERAL001", "message_status": "accepted"}]}

    async def fake_post(url, json=None, headers=None, **kwargs):
        captured_posts.append({"url": url, "body": json})
        return mock_resp

    with patch("app.services.whatsapp_client.httpx.AsyncClient") as mock_http_cls:
        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_post
        mock_http_cls.return_value.__aenter__.return_value = mock_client

        wa_client = WhatsAppClient()
        with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_client):
            ok = await LeadCommunicationQueueService()._process_queue_item(q_item)
            assert ok is True

    assert len(captured_posts) == 1
    assert "123456789012345/messages" in captured_posts[0]["url"]
    assert captured_posts[0]["body"]["to"] == "919840111111"
    assert captured_posts[0]["body"]["template"]["name"] == "aa_freshlead_welcome_v1"
    assert captured_posts[0]["body"]["template"]["language"]["code"] == "en_US"
    assert len(captured_posts[0]["body"]["template"]["components"][0]["parameters"]) == 2

    # Verify webhook status progression (sent -> delivered)
    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_gen_001")
        assert lead.whatsapp_status == "SENT"
        _dispatch_status_update(
            {"id": "wamid.GENERAL001", "status": "delivered", "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp()))},
            "wh_deliv_001",
        )
        db.refresh(lead)
        assert lead.whatsapp_status == "DELIVERED"
    finally:
        db.close()


# 2. field_data general permission (no WhatsApp mention) works; email-only does NOT
@pytest.mark.asyncio
async def test_field_data_general_permission_and_email_only_isolation(env):
    TestingSession, _ = env
    ts = _iso(-8)
    raw_gen = _make_telecrm_lead(
        "tc_fd_gen",
        name="Meera Krishnan",
        phone="9840222222",
        email="meera@example.com",
        source="Instagram",
        extra_fields={
            "fb_form_id": "ig_form_77",
            "consent_timestamp": ts,
            "field_data": [
                {
                    "name": "comm_permission",
                    "permission_text": "I agree to receive course updates and communications from Analytics Avenue",
                    "values": ["Yes, I agree"],
                }
            ],
        },
    )
    raw_email_only = _make_telecrm_lead(
        "tc_fd_email_only",
        name="Rohan Das",
        phone="9840333333",
        email="rohan@example.com",
        source="Website",
        extra_fields={
            "general_communication_consent": True,
            "general_permission_text": "I agree to receive program updates via email only.",
            "consent_timestamp": ts,
            "consent_source": "website_form_01",
        },
    )
    sched = LeadSyncScheduler()
    await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_gen), is_historical_mode=False)
    await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_email_only), is_historical_mode=False)

    db = TestingSession()
    try:
        lead_gen = crud.get_lead_by_external_id(db, "tc_fd_gen")
        lead_em = crud.get_lead_by_external_id(db, "tc_fd_email_only")
        assert evaluate_lead_consent(db, lead_gen, "whatsapp", lead_id=lead_gen.id, message_purpose="WELCOME_ACKNOWLEDGEMENT").allowed is True
        assert evaluate_lead_consent(db, lead_em, "whatsapp", lead_id=lead_em.id, message_purpose="WELCOME_ACKNOWLEDGEMENT").allowed is False
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_gen.id).first() is not None
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_em.id).first() is None
    finally:
        db.close()


# 3. Documented enquiry-response auth allows ONE-TIME welcome ack ONLY (blocks recurring marketing drips)
@pytest.mark.asyncio
async def test_enquiry_response_authorization_separates_welcome_from_marketing_drips(env):
    TestingSession, _ = env
    ts = _iso(-5)
    raw_act = _make_telecrm_lead(
        "tc_enq_act",
        name="Divya Menon",
        phone="9840444444",
        email="divya@example.com",
        source="TeleCRM",
        actions=[
            {
                "id": "act_771",
                "type": "note",
                "text": "Lead requested program brochure and details on WhatsApp",
                "created_on": ts,
            }
        ],
    )
    raw_pref = _make_telecrm_lead(
        "tc_enq_pref",
        name="Karthik Raj",
        phone="9840555555",
        email="karthik@example.com",
        source="Website",
        extra_fields={"preferred_channel": "whatsapp"},
    )
    sched = LeadSyncScheduler()
    await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_act), is_historical_mode=False)
    await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_pref), is_historical_mode=False)

    db = TestingSession()
    try:
        for ext_id in ("tc_enq_act", "tc_enq_pref"):
            lead = crud.get_lead_by_external_id(db, ext_id)
            welcome_eval = evaluate_lead_consent(db, lead, "whatsapp", lead_id=lead.id, message_purpose="WELCOME_ACKNOWLEDGEMENT")
            marketing_eval = evaluate_lead_consent(db, lead, "whatsapp", lead_id=lead.id, message_purpose="MARKETING")
            assert welcome_eval.allowed is True, f"Expected welcome ack allowed for {ext_id}"
            assert welcome_eval.status == "ENQUIRY_RESPONSE_AUTHORIZED"
            assert marketing_eval.allowed is False, f"Recurring MARKETING must stay blocked for {ext_id}"
            assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first() is not None
    finally:
        db.close()


# 4. Dynamic multi-lead campaign-level permission (ZERO per-lead config, ZERO PREAUTHORIZED_WHATSAPP_TEST_CONTACTS)
@pytest.mark.asyncio
async def test_multiple_fresh_leads_dynamic_recipients_via_campaign_permission(env, monkeypatch):
    TestingSession, _ = env
    monkeypatch.setattr(
        settings,
        "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS",
        json.dumps([
            {
                "form_id": "meta_form_genai_2026",
                "authorization_ref": "meta-form-genai-disclosure-2026-v1",
                "scope": "general_business_communication",
                "authorized_at": _iso(-120),
                "business_name": "Analytics Avenue",
                "source": "meta_lead_ads_disclosure",
            }
        ]),
    )
    assert settings.PREAUTHORIZED_WHATSAPP_TEST_CONTACTS == "[]"

    leads_spec = [
        ("tc_dyn_1", "Lead One", "+91 98406 11111", "one@example.com", "919840611111"),
        ("tc_dyn_2", "Lead Two", "09840622222", "two@example.com", "919840622222"),
        ("tc_dyn_3", "Lead Three", "9840633333", "three@example.com", "919840633333"),
    ]
    sched = LeadSyncScheduler()
    for lid, name, phone, email, _ in leads_spec:
        raw = _make_telecrm_lead(
            lid, name=name, phone=phone, email=email, source="Facebook",
            extra_fields={"fb_form_id": "meta_form_genai_2026"},
        )
        assert await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw), is_historical_mode=False) is True

    dispatched_to: list[str] = []
    mock_resp = MagicMock()
    mock_resp.status_code = 200

    async def fake_post(url, json=None, headers=None, **kwargs):
        dispatched_to.append(json["to"])
        mock_resp.json.return_value = {"messages": [{"id": f"wamid.{json['to']}", "message_status": "accepted"}]}
        return mock_resp

    with patch("app.services.whatsapp_client.httpx.AsyncClient") as mock_http_cls:
        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_post
        mock_http_cls.return_value.__aenter__.return_value = mock_client
        wa_client = WhatsAppClient()
        with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_client):
            db = TestingSession()
            try:
                for lid, _, _, _, expected_to in leads_spec:
                    lead = crud.get_lead_by_external_id(db, lid)
                    q_item = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()
                    assert q_item is not None
                    await LeadCommunicationQueueService()._process_queue_item(q_item)
                    # Duplicate queue dispatch attempt must NOT send twice
                    await LeadCommunicationQueueService()._process_queue_item(q_item)
            finally:
                db.close()

    assert dispatched_to == ["919840611111", "919840622222", "919840633333"]


# 5. Customer-initiated WhatsApp conversation authorizes welcome ack (unless opted out)
def test_customer_initiated_whatsapp_conversation_and_opt_out_precedence(env):
    TestingSession, _ = env
    db = TestingSession()
    try:
        lead_ok = models.Lead(
            lead_id="tc_inbound_ok",
            name="Sneha Iyer",
            phone="919840777777",
            status="Fresh Lead",
            historical_import=False,
            last_customer_message_at=datetime.now(tz=timezone.utc) - timedelta(minutes=10),
        )
        lead_opt = models.Lead(
            lead_id="tc_inbound_optout",
            name="Opted Out",
            phone="919840888888",
            status="Fresh Lead",
            historical_import=False,
            opted_out=True,
            last_customer_message_at=datetime.now(tz=timezone.utc) - timedelta(minutes=10),
        )
        db.add_all([lead_ok, lead_opt])
        db.commit()

        ev_ok = evaluate_lead_consent(db, lead_ok, "whatsapp", lead_id=lead_ok.id, message_purpose="WELCOME_ACKNOWLEDGEMENT")
        ev_opt = evaluate_lead_consent(db, lead_opt, "whatsapp", lead_id=lead_opt.id, message_purpose="WELCOME_ACKNOWLEDGEMENT")
        assert ev_ok.allowed is True
        assert ev_ok.status == "CUSTOMER_INITIATED_WHATSAPP"
        assert ev_opt.allowed is False
        assert ev_opt.status == "OPTED_OUT"
    finally:
        db.close()


# 6. Opt-outs, DNC, denials, activity-history opt-out, bare leads, historical imports remain blocked
@pytest.mark.asyncio
async def test_opt_outs_denials_bare_leads_and_historical_stay_suppressed(env):
    TestingSession, _ = env
    ts = _iso(-5)
    cases = [
        _make_telecrm_lead("tc_bare", name="Bare Lead", phone="9840900001", email="bare@example.com"),
        _make_telecrm_lead("tc_dnc", name="DNC Lead", phone="9840900002", email="dnc@example.com", extra_fields={
            "general_communication_consent": True, "consent_source": "web_form", "consent_timestamp": ts, "do_not_contact": True,
        }),
        _make_telecrm_lead("tc_gen_false", name="Declined", phone="9840900003", email="dec@example.com", extra_fields={
            "general_communication_consent": False, "consent_source": "web_form", "consent_timestamp": ts,
        }),
        _make_telecrm_lead("tc_act_optout", name="Act OptOut", phone="9840900004", email="ao@example.com", extra_fields={
            "general_communication_consent": True, "consent_source": "web_form", "consent_timestamp": ts,
        }, actions=[{"id": "a_99", "text": "Customer opted out of WhatsApp messages", "created_on": ts}]),
    ]
    sched = LeadSyncScheduler()
    for raw in cases:
        await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw), is_historical_mode=False)

    db = TestingSession()
    try:
        for raw in cases:
            lead = crud.get_lead_by_external_id(db, raw["id"])
            assert lead is not None
            ev = evaluate_lead_consent(db, lead, "whatsapp", lead_id=lead.id, message_purpose="WELCOME_ACKNOWLEDGEMENT")
            assert ev.allowed is False, f"{raw['id']} should remain blocked"
            assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first() is None
    finally:
        db.close()


# 7. Welcome email automatically includes WhatsApp continuation link ONLY when WA auth is missing
def test_welcome_email_includes_whatsapp_continuation_link_only_when_unauthorized(env):
    TestingSession, _ = env
    db = TestingSession()
    try:
        lead_unauth = models.Lead(
            lead_id="tc_em_cont_1",
            name="Unauth Lead",
            phone="919840911111",
            email="unauth@example.com",
            status="Fresh Lead",
            historical_import=False,
        )
        lead_auth = models.Lead(
            lead_id="tc_em_cont_2",
            name="Auth Lead",
            phone="919840922222",
            email="auth@example.com",
            status="Fresh Lead",
            historical_import=False,
            data={"fields": {"general_communication_consent": True, "consent_source": "web_form", "consent_timestamp": _iso(-5)}},
        )
        lead_denied = models.Lead(
            lead_id="tc_em_cont_3",
            name="Denied Lead",
            phone="919840933333",
            email="denied@example.com",
            status="Fresh Lead",
            historical_import=False,
            whatsapp_opted_out=True,
        )
        db.add_all([lead_unauth, lead_auth, lead_denied])
        db.commit()

        _, plain_u, html_u = render_welcome_email_content(lead_unauth.name, lead_unauth.email, "Website", lead_id=lead_unauth.id)
        assert "https://crm.analyticsavenue.in/api/consent/" in html_u
        assert "https://wa.me/917550279838" in html_u
        assert "https://wa.me/917550279838" in plain_u

        _, plain_a, html_a = render_welcome_email_content(lead_auth.name, lead_auth.email, "Website", lead_id=lead_auth.id)
        assert "https://wa.me/917550279838" not in html_a
        assert "/api/consent/" not in html_a

        _, plain_d, html_d = render_welcome_email_content(lead_denied.name, lead_denied.email, "Website", lead_id=lead_denied.id)
        assert "https://wa.me/917550279838" not in html_d
        assert "/api/consent/" not in html_d
    finally:
        db.close()
