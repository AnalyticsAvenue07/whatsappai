"""
Production-readiness regression tests for Meta WhatsApp automatic onboarding:
  - Actual production TeleCRM nested fields (fb_campaign, fb_ad, ad_set_id, ad_set_name,
    lead_source, lead_id, created_on, captured_on, modified_on, top-level actions)
  - Campaign-level authorization matching on fields.fb_campaign and fields.ad_set_id
  - Purpose classification: aa_freshlead_welcome_v1 (MARKETING) strictly blocks
    enquiry-response-only authorization; UTILITY acknowledgement template allowed separately
  - General business communication permission (no WhatsApp-specific checkbox required)
  - Email-only isolation, opt-outs, DNC flags, revocations, denials, bare leads suppressed
  - Dynamic recipient extraction across 3 distinct fresh leads with zero per-lead config
  - Consent portal domain https://184-193-154-249.sslip.io, GET preview never records consent,
    POST records consent and schedules WhatsApp without duplicating email or CRM group notif
  - Existing suppressed lead automatically reevaluated when genuine authorization arrives
  - Mocked Meta Cloud API delivery + webhook progression (sent -> delivered)

All external providers (Meta Cloud API, SMTP, Baileys group bridge) are mocked.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models
from app.api import consent as consent_api
from app.api.whatsapp_cloud import _dispatch_status_update
from app.config import settings
from app.database import Base, get_db
from app.services.consent_service import (
    ConsentService,
    evaluate_lead_consent,
    is_non_promotional_acknowledgement_template,
    resolve_whatsapp_template_purpose,
)
from app.services.email_renderer import render_welcome_email_content
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.meta_template_registry import MetaTemplateRegistry, MetaTemplateSpec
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
        "lead_source": source,
        "lead_id": f"inner_{lead_id}",
        "created_on": now_ms,
        "captured_on": now_ms,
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
    monkeypatch.setattr(settings, "CONSENT_PORTAL_BASE_URL", "https://184-193-154-249.sslip.io")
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
            "fb_campaign": "GenAI_Nationwide_2026",
            "ad_set_id": "12021000999888",
            "ad_set_name": "Data_Eng_Chennai",
            "fb_ad": "Video_Creative_01",
            "general_communication_consent": True,
            "general_permission_text": "I agree to receive program updates and communications from Analytics Avenue.",
            "consent_timestamp": ts,
            "consent_source": "facebook_lead_form:GenAI_Nationwide_2026",
        },
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    assert norm.fb_campaign_id == "GenAI_Nationwide_2026"
    sched = LeadSyncScheduler()
    inserted = await sched._process_lead(norm, is_historical_mode=False)
    assert inserted is True
    assert crm_notif_dispatch.await_count == 1

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_gen_001")
        assert lead is not None
        assert lead.fb_campaign_id == "GenAI_Nationwide_2026"
        assert evaluate_lead_consent(db, lead, "whatsapp", lead_id=lead.id, message_purpose="MARKETING").allowed is True
        q_item = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()
        assert q_item is not None and q_item.status == "PENDING"
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first() is not None
    finally:
        db.close()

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
            assert await LeadCommunicationQueueService()._process_queue_item(q_item) is True

    assert len(captured_posts) == 1
    assert "123456789012345/messages" in captured_posts[0]["url"]
    assert captured_posts[0]["body"]["to"] == "919840111111"
    assert captured_posts[0]["body"]["template"]["name"] == "aa_freshlead_welcome_v1"
    assert captured_posts[0]["body"]["template"]["language"]["code"] == "en_US"
    assert len(captured_posts[0]["body"]["template"]["components"][0]["parameters"]) == 2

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
            "fb_campaign": "IG_GenAI_2026",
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
        assert evaluate_lead_consent(db, lead_gen, "whatsapp", lead_id=lead_gen.id, message_purpose="MARKETING").allowed is True
        assert evaluate_lead_consent(db, lead_em, "whatsapp", lead_id=lead_em.id, message_purpose="MARKETING").allowed is False
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_gen.id).first() is not None
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_em.id).first() is None
    finally:
        db.close()


# 3. Purpose classification: aa_freshlead_welcome_v1 (MARKETING) BLOCKS enquiry-only auth;
#    genuinely non-promotional UTILITY acknowledgement template is allowed separately.
@pytest.mark.asyncio
async def test_marketing_welcome_blocks_enquiry_only_auth_while_utility_ack_allowed(env, monkeypatch):
    TestingSession, _ = env
    assert is_non_promotional_acknowledgement_template("aa_freshlead_welcome_v1") is False
    assert resolve_whatsapp_template_purpose("aa_freshlead_welcome_v1") == "MARKETING"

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

    # Register a hypothetical approved UTILITY acknowledgement template (in-test only)
    util_spec = MetaTemplateSpec(
        stage="enquiry_ack_utility",
        meta_template_name="aa_enquiry_ack_utility_v1",
        category="UTILITY",
        language="en_US",
        expected_param_count=1,
        variables=["lead_name"],
        description="Non-promotional enquiry received confirmation",
        status="APPROVED",
    )
    monkeypatch.setitem(MetaTemplateRegistry._BY_META_NAME, "aa_enquiry_ack_utility_v1", util_spec)
    assert is_non_promotional_acknowledgement_template("aa_enquiry_ack_utility_v1") is True
    assert resolve_whatsapp_template_purpose("aa_enquiry_ack_utility_v1") == "ENQUIRY_RESPONSE"

    db = TestingSession()
    try:
        for ext_id in ("tc_enq_act", "tc_enq_pref"):
            lead = crud.get_lead_by_external_id(db, ext_id)
            # Promotional MARKETING template aa_freshlead_welcome_v1 MUST NOT be dispatched on enquiry-only auth
            marketing_eval = evaluate_lead_consent(
                db, lead, "whatsapp", lead_id=lead.id, message_purpose=resolve_whatsapp_template_purpose("aa_freshlead_welcome_v1")
            )
            assert marketing_eval.allowed is False
            assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first() is None

            # Genuine non-promotional UTILITY acknowledgement template IS eligible
            utility_eval = evaluate_lead_consent(
                db, lead, "whatsapp", lead_id=lead.id, message_purpose=resolve_whatsapp_template_purpose("aa_enquiry_ack_utility_v1")
            )
            assert utility_eval.allowed is True
            assert utility_eval.status == "ENQUIRY_RESPONSE_AUTHORIZED"

            # Welcome email omits the permission-confirmation button while keeping wa.me continuation
            _, plain_u, html_u = render_welcome_email_content(lead.name, lead.email, "Website", lead_id=lead.id)
            assert "/api/consent/" not in html_u
            assert "/api/consent/" not in plain_u
            assert "Confirm Preferences" not in html_u
            assert "Confirm communication preferences" not in plain_u
            assert "https://wa.me/917550279838" in html_u
    finally:
        db.close()


# 4. Campaign-level authorization matches actual production TeleCRM fb_campaign & ad_set_id
#    across 3 distinct dynamic phone numbers with ZERO per-lead config
@pytest.mark.asyncio
async def test_three_distinct_leads_match_telecrm_fb_campaign_and_ad_set_id(env, monkeypatch):
    TestingSession, _ = env
    monkeypatch.setattr(
        settings,
        "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS",
        json.dumps([
            {
                "fb_campaign": "AA_GenAI_LeadGen_Dec2026",
                "authorization_ref": "meta-campaign-genai-dec2026-disclosure-v1",
                "scope": "general_business_communication",
                "authorized_at": _iso(-120),
                "business_name": "Analytics Avenue",
                "source": "meta_lead_ads_disclosure",
            },
            {
                "ad_set_id": "12021555666777",
                "authorization_ref": "meta-adset-ds-dec2026-disclosure-v1",
                "scope": "general_business_communication",
                "authorized_at": _iso(-120),
                "business_name": "Analytics Avenue",
                "source": "meta_lead_ads_disclosure",
            },
        ]),
    )
    assert settings.PREAUTHORIZED_WHATSAPP_TEST_CONTACTS == "[]"

    leads_spec = [
        ("tc_dyn_1", "Lead One", "+91 98406 11111", "one@example.com", "919840611111", {"fb_campaign": "AA_GenAI_LeadGen_Dec2026"}),
        ("tc_dyn_2", "Lead Two", "09840622222", "two@example.com", "919840622222", {"ad_set_id": "12021555666777", "ad_set_name": "DS_Working_Pros"}),
        ("tc_dyn_3", "Lead Three", "9840633333", "three@example.com", "919840633333", {"fb_campaign": "AA_GenAI_LeadGen_Dec2026", "fb_ad": "Carousel_V2"}),
    ]
    sched = LeadSyncScheduler()
    for lid, name, phone, email, _, extra in leads_spec:
        raw = _make_telecrm_lead(lid, name=name, phone=phone, email=email, source="Facebook", extra_fields=extra)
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
                for lid, _, _, _, _, _ in leads_spec:
                    lead = crud.get_lead_by_external_id(db, lid)
                    q_item = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()
                    assert q_item is not None
                    await LeadCommunicationQueueService()._process_queue_item(q_item)
                    await LeadCommunicationQueueService()._process_queue_item(q_item)
            finally:
                db.close()

    assert dispatched_to == ["919840611111", "919840622222", "919840633333"]


# 5. GET preview of https://184-193-154-249.sslip.io/api/consent/{token} NEVER records consent;
#    explicit POST records consent and queues WA without duplicating email or CRM group notif
@pytest.mark.asyncio
async def test_consent_portal_get_is_readonly_and_post_triggers_wa_only_once(env):
    TestingSession, crm_notif_dispatch = env
    raw = _make_telecrm_lead("tc_portal_01", name="Priya S", phone="9840700001", email="priya.s@example.com")
    sched = LeadSyncScheduler()
    await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw), is_historical_mode=False)
    assert crm_notif_dispatch.await_count == 1

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_portal_01")
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first() is None
        link_info = ConsentService.create_consent_capture_link(db, lead.id)
        assert link_info["url"].startswith("https://184-193-154-249.sslip.io/api/consent/")
        token = link_info["token"]
        csrf = link_info["csrf_token"]
        lead_id = lead.id
        email_q_count_before = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count()
        assert email_q_count_before == 1
    finally:
        db.close()

    app = FastAPI()
    app.include_router(consent_api.router, prefix="/api")

    def _override_db():
        s = TestingSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://184-193-154-249.sslip.io") as client:
        # Link preview / email scanner GET must NEVER record consent or queue WhatsApp
        r_get = await client.get(f"/api/consent/{token}")
        assert r_get.status_code == 200
        assert "no-store" in r_get.headers.get("cache-control", "")
        assert "noindex" in r_get.headers.get("x-robots-tag", "")
        assert "checked" not in r_get.text.lower().split("type=\"checkbox\"")[1][:30]

        db = TestingSession()
        try:
            assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead_id, channel="whatsapp").count() == 0
            assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 0
        finally:
            db.close()

        # Explicit user POST records consent and queues WA without duplicating email or CRM notif
        r_post = await client.post(
            f"/api/consent/{token}",
            json={"email_consent": False, "whatsapp_consent": True, "csrf_token": csrf},
        )
        assert r_post.status_code == 200
        body = r_post.json()
        assert body["accepted"] is True
        assert body["whatsapp_consent"] is True
        assert body["queue_summary"]["whatsapp_queued"] is True
        assert body["queue_summary"]["email_queued"] is False

    db = TestingSession()
    try:
        assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead_id, channel="whatsapp", consent_granted=True).count() == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 1
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count() == 1
        assert crm_notif_dispatch.await_count == 1
    finally:
        db.close()


# 6. Existing suppressed lead is automatically re-evaluated when genuine authorization arrives
#    without duplicating welcome email or CRM group notification
@pytest.mark.asyncio
async def test_existing_suppressed_lead_reevaluated_when_authorization_arrives(env):
    TestingSession, crm_notif_dispatch = env
    sched = LeadSyncScheduler()
    raw_initial = _make_telecrm_lead(
        "tc_reeval_01", name="Vikram Rao", phone="9840711111", email="vikram@example.com",
        source="Facebook", extra_fields={"fb_campaign": "Camp_Pending_Auth"},
    )
    assert await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_initial), is_historical_mode=False) is True
    assert crm_notif_dispatch.await_count == 1

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_reeval_01")
        assert lead.whatsapp_status == "SUPPRESSED"
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 1
    finally:
        db.close()

    # Later TeleCRM sync delivers genuine general business communication permission
    raw_updated = _make_telecrm_lead(
        "tc_reeval_01", name="Vikram Rao", phone="9840711111", email="vikram@example.com",
        source="Facebook", extra_fields={
            "fb_campaign": "Camp_Pending_Auth",
            "general_communication_consent": True,
            "consent_source": "facebook_lead_form:Camp_Pending_Auth",
            "consent_timestamp": _iso(-2),
        },
    )
    assert await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_updated), is_historical_mode=False) is False

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_reeval_01")
        assert lead.whatsapp_status == "QUEUED"
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 1
        # Email & CRM group notif were NOT duplicated
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 1
        assert crm_notif_dispatch.await_count == 1
    finally:
        db.close()


# 7. Opt-outs, DNC, denials, activity-history opt-out, bare leads remain suppressed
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
            ev = evaluate_lead_consent(db, lead, "whatsapp", lead_id=lead.id, message_purpose="MARKETING")
            assert ev.allowed is False, f"{raw['id']} should remain blocked"
            assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first() is None
    finally:
        db.close()


# 8. Multi-key AND semantics, TeleCRM aliases, rule conflict handling, specificity, and 4 follow-ups
@pytest.mark.asyncio
async def test_campaign_auth_multi_key_aliases_specificity_and_followups(env, monkeypatch):
    TestingSession, _ = env
    ts_auth = _iso(-120)
    monkeypatch.setattr(
        settings,
        "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS",
        json.dumps([
            # Broad rule (single key)
            {
                "fb_campaign_id": "Camp_GenAI_2027",
                "authorization_ref": "ref-broad-genai-2027",
                "scope": "general_business_communication",
                "authorized_at": ts_auth,
                "source": "meta_lead_ads_disclosure",
            },
            # Two distinct multi-key rules sharing campaign_name (coexist!) using TeleCRM aliases
            {
                "campaign_name": "Camp_Scoped",
                "adset_id": "adset_alpha",
                "authorization_ref": "ref-scoped-alpha",
                "scope": "marketing_whatsapp",
                "authorized_at": ts_auth,
                "source": "meta_lead_ads_disclosure",
            },
            {
                "fb_campaign": "Camp_Scoped",
                "ad_set_id": "adset_beta",
                "authorization_ref": "ref-scoped-beta",
                "scope": "marketing_whatsapp",
                "authorized_at": ts_auth,
                "source": "meta_lead_ads_disclosure",
            },
            # More specific rule inside Camp_GenAI_2027 (must beat broad rule)
            {
                "fb_campaign_id": "Camp_GenAI_2027",
                "fb_form_id": "form_special_99",
                "authorization_ref": "ref-specific-form-99",
                "scope": "marketing_whatsapp",
                "authorized_at": ts_auth,
                "source": "meta_lead_ads_disclosure",
            },
            # Conflicting alias values inside a single entry -> rejected
            {
                "form_id": "form_conflict_a",
                "fb_form_id": "form_conflict_b",
                "authorization_ref": "ref-alias-conflict",
                "scope": "marketing_whatsapp",
                "authorized_at": ts_auth,
            },
            # Conflicting duplicate multi-key rule -> both rejected
            {
                "fb_campaign": "Camp_Dup_Conflict",
                "ad_set_id": "adset_dup",
                "authorization_ref": "ref-dup-1",
                "scope": "marketing_whatsapp",
                "authorized_at": ts_auth,
            },
            {
                "campaign_name": "Camp_Dup_Conflict",
                "adset_id": "adset_dup",
                "authorization_ref": "ref-dup-2",
                "scope": "marketing_whatsapp",
                "authorized_at": ts_auth,
            },
        ]),
    )
    rules = ConsentService.get_campaign_level_whatsapp_authorizations()
    refs = {r["authorization_ref"] for r in rules}
    assert refs == {
        "ref-broad-genai-2027",
        "ref-scoped-alpha",
        "ref-scoped-beta",
        "ref-specific-form-99",
    }

    sched = LeadSyncScheduler()
    sched._telecrm_service.fetch_lead_detail = AsyncMock(return_value=None)
    sched._telecrm_service.fetch_lead_actions = AsyncMock(return_value=[])
    leads_data = [
        # Matches BOTH campaign AND ad_set_id -> allowed (alpha)
        _make_telecrm_lead(
            "tc_mk_match", name="Matched Alpha", phone="9841000001", email="alpha@example.com",
            extra_fields={"fb_campaign": "Camp_Scoped", "ad_set_id": "adset_alpha"},
        ),
        # Partial match ONLY (same campaign, unrelated ad_set_id) -> BLOCKED!
        _make_telecrm_lead(
            "tc_mk_wrong_adset", name="Wrong Adset", phone="9841000002", email="wrongad@example.com",
            extra_fields={"fb_campaign": "Camp_Scoped", "ad_set_id": "adset_unrelated"},
        ),
        # Partial match ONLY (different campaign, matching ad_set_id) -> BLOCKED!
        _make_telecrm_lead(
            "tc_mk_wrong_camp", name="Wrong Camp", phone="9841000003", email="wrongcamp@example.com",
            extra_fields={"fb_campaign": "Camp_Other", "ad_set_id": "adset_alpha"},
        ),
        # Matches broad + specific -> specific rule wins!
        _make_telecrm_lead(
            "tc_mk_specific", name="Specific Lead", phone="9841000004", email="spec@example.com",
            extra_fields={"fb_campaign_id": "Camp_GenAI_2027", "fb_form_id": "form_special_99"},
        ),
    ]
    for raw in leads_data:
        await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw), is_historical_mode=False)

    from app.services.followup_arbiter import FollowupArbiter
    from app.services.followup_scheduler import FollowupScheduler

    monkeypatch.setattr(settings, "FOLLOWUP_5M_ENABLED", True)
    monkeypatch.setattr(settings, "FOLLOWUP_30M_ENABLED", True)
    monkeypatch.setattr(settings, "FOLLOWUP_1H_ENABLED", True)
    monkeypatch.setattr(settings, "FOLLOWUP_6H_ENABLED", True)

    db = TestingSession()
    try:
        l_match = crud.get_lead_by_external_id(db, "tc_mk_match")
        l_wrong_ad = crud.get_lead_by_external_id(db, "tc_mk_wrong_adset")
        l_wrong_c = crud.get_lead_by_external_id(db, "tc_mk_wrong_camp")
        l_spec = crud.get_lead_by_external_id(db, "tc_mk_specific")

        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=l_match.id).count() == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=l_wrong_ad.id).count() == 0
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=l_wrong_c.id).count() == 0
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=l_spec.id).count() == 1

        spec_rec = db.query(models.LeadConsentRecord).filter_by(lead_id=l_spec.id, channel="whatsapp").one()
        assert spec_rec.evidence_reference == "ref-specific-form-99"

        # Verify matched campaign permission covers all 4 initial follow-ups and FollowupArbiter
        now_dt = datetime.now(tz=timezone.utc)
        l_match.welcome_whatsapp_sent = True
        l_match.greeting_sent_at = now_dt
        l_match.greeting_delivered_at = now_dt
        db.commit()
        count = FollowupScheduler.schedule_initial_followups(db, l_match.id, now_dt, "test_camp_fu")
        assert count == 4
        with patch("app.services.followup_arbiter.is_business_hours", return_value=True), \
             patch("app.services.whatsapp_client.WhatsAppClient.is_session_window_open", return_value=True):
            arb = FollowupArbiter.evaluate(db, l_match.id, "INITIAL_5M", now_dt=now_dt + timedelta(minutes=10))
            assert arb.allowed is True, f"Expected follow-up arbiter ALLOW, got {arb}"
    finally:
        db.close()


# 9. Word-boundary fix in extract_telecrm_actions_authorization prevents DNC narrowing
def test_action_denial_word_boundary_preserves_global_opt_out():
    from app.utils.comm_utils import extract_telecrm_actions_authorization

    ts = _iso(-5)
    for note in (
        "email unsubscribed, do not contact",
        "do not contact on whatsapp",
        "customer requested all channels opt out",
    ):
        res = extract_telecrm_actions_authorization({"actions": [{"id": "a1", "text": note, "created_on": ts}]})
        assert res is not None and res["classification"] == "DENIED" and res["scope"] == "all", f"Failed for {note!r}: {res}"

    # Email-only unsubscribe intentionally does NOT shadow WhatsApp evidence
    email_only = extract_telecrm_actions_authorization(
        {"actions": [{"id": "a2", "text": "customer unsubscribed from email", "created_on": ts}]}
    )
    assert email_only is None


# 10. RECIPIENT_CONFIRMED_DELIVERY stays protected across greeting checks and periodic re-eval
@pytest.mark.asyncio
async def test_recipient_confirmed_delivery_protected_from_resend_and_reeval(env):
    TestingSession, _ = env
    from app.services.greeting_service import GreetingDecision, ensure_fresh_lead_greeting

    db = TestingSession()
    try:
        lead = models.Lead(
            lead_id="tc_166_protect",
            name="Lead 166 Protect",
            phone="919841000166",
            email="lead166p@example.com",
            status="Fresh Lead",
            source="Facebook",
            whatsapp_status="RECIPIENT_CONFIRMED_DELIVERY",
            welcome_whatsapp_sent=False,
            data={
                "general_communication_consent": True,
                "consent_source": "meta_form",
                "consent_timestamp": _iso(-10),
            },
        )
        db.add(lead)
        db.flush()
        ev = models.CommunicationEvent(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient="919841000166",
            delivery_status="RECIPIENT_CONFIRMED_DELIVERY",
            whatsapp_status="RECIPIENT_CONFIRMED_DELIVERY",
            provider_status="held_for_quality_assessment",
            wamid="wamid.PROTECT166",
            message_version="1.0",
        )
        db.add(ev)
        db.commit()

        dec, _, _ = ensure_fresh_lead_greeting(lead, db)
        assert dec == GreetingDecision.ALREADY_DELIVERED
    finally:
        db.close()

    sched = LeadSyncScheduler()
    sched._telecrm_service = MagicMock()
    sched._telecrm_service.fetch_lead_actions = AsyncMock(return_value=[])
    stats = await sched._reevaluate_pending_whatsapp_authorizations(is_historical_mode=False, force=True)
    assert stats["inspected"] == 0
    assert sched._telecrm_service.fetch_lead_actions.await_count == 0


# 11. TeleCRM webhook campaign lead skips unused consent token creation and triggers all 3 channels once
@pytest.mark.asyncio
async def test_telecrm_webhook_campaign_lead_skips_consent_token_and_dispatches_all_channels(env, monkeypatch):
    TestingSession, crm_notif_dispatch = env
    from app.api import webhooks as webhooks_api

    monkeypatch.setattr(settings, "TELECRM_ENABLED", True)
    monkeypatch.setattr(settings, "TELECRM_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "TELECRM_ACCESS_TOKEN", "mock-wh-token")
    monkeypatch.setattr(
        settings,
        "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS",
        json.dumps([
            {
                "fb_campaign": "Webhook_Meta_Campaign_2027",
                "authorization_ref": "meta-wh-disclosure-2027-v1",
                "scope": "marketing_whatsapp",
                "authorized_at": _iso(-60),
                "source": "meta_lead_ads_disclosure",
            }
        ]),
    )

    app = FastAPI()
    app.include_router(webhooks_api.router)

    def _override_db():
        s = TestingSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_db

    payload = {
        "eventName": "lead_created",
        "lead": _make_telecrm_lead(
            "tc_wh_camp_01",
            name="Webhook Candidate",
            phone="+91 98419 55501",
            email="whcamp01@example.com",
            source="Facebook",
            extra_fields={"fb_campaign": "Webhook_Meta_Campaign_2027"},
        ),
    }

    with patch("app.api.webhooks.SessionLocal", TestingSession), \
         patch("app.api.webhooks._get_fresh_db", TestingSession), \
         patch("app.utils.lock_manager.DBLockManager.acquire_job_lock", new_callable=AsyncMock, return_value=True), \
         patch("app.utils.lock_manager.DBLockManager.release_job_lock"):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            r1 = await client.post(
                "/webhooks/telecrm",
                json=payload,
                headers={"x-telecrm-token": "mock-wh-token"},
            )
            r2 = await client.post(
                "/webhooks/telecrm",
                json=payload,
                headers={"x-telecrm-token": "mock-wh-token"},
            )
    assert r1.status_code == 200 and r2.status_code == 200
    assert crm_notif_dispatch.await_count == 1

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_wh_camp_01")
        assert lead is not None
        assert db.query(models.ConsentCaptureToken).filter_by(lead_id=lead.id).count() == 0
        assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id, channel="whatsapp", consent_granted=True).count() == 1
        assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead.id).count() == 1
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 1
    finally:
        db.close()
