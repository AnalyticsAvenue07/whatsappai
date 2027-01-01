"""
Regression tests for:
  - Centralized WhatsApp authorization resolver across all 6 admission/dispatch services
  - Keeping aa_freshlead_welcome_v1 strictly MARKETING
  - Preserving non-empty actions/field_data lists on partial TeleCRM updates
  - TeleCRM v2 action timeline recovery (nested item.fields & structured actions)
  - Automatic re-evaluation of pending/suppressed leads without email clicks
  - Meta `held_for_quality_assessment` lifecycle & webhook reconciliation
  - End-to-end verification of 3 distinct fresh authorized leads across all 3 channels
    (CRM notification, SMTP welcome email, Meta WhatsApp Cloud API) with distinct
    normalized phone numbers and zero duplicate sends.

All external providers (Meta Cloud API, SMTP, Baileys bridge, TeleCRM HTTP) are mocked.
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
from app.services.communication_admission_controller import CommunicationAdmissionController
from app.services.consent_service import (
    ConsentService,
    resolve_whatsapp_authorization,
    resolve_whatsapp_template_purpose,
)
from app.services.greeting_service import GreetingDecision, ensure_fresh_lead_greeting
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.onboarding_workflow import OnboardingWorkflow
from app.services.telecrm_service import TeleCRMSyncService
from app.services.whatsapp_client import WhatsAppClient
from app.utils.comm_utils import (
    extract_telecrm_actions_authorization,
    resolve_meta_delivery_status,
)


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
    monkeypatch.setattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(settings, "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS", "[]")
    monkeypatch.setattr(settings, "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS", "[]")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.mock.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-secret")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "TELECRM_ACCESS_TOKEN", "mock-telecrm-token")
    monkeypatch.setattr(settings, "TELECRM_ENTERPRISE_ID", "ent_test_123")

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


# 1. Partial TeleCRM updates with empty lists must NOT wipe prior consent actions/field_data
def test_merge_preserving_consent_data_keeps_non_empty_lists():
    ts = _iso(-15)
    existing = {
        "id": "tc_m1",
        "actions": [{"id": "act_1", "fields": {"note": "Customer granted communication permission"}, "created_on": ts}],
        "fields": {
            "field_data": [{"name": "general_consent", "values": ["Yes, I agree"]}],
            "name": "Existing Name",
        },
    }
    incoming = {
        "id": "tc_m1",
        "actions": [],
        "fields": {
            "field_data": [],
            "name": "Updated Name",
        },
    }
    merged = ConsentService.merge_preserving_consent_data(existing, incoming)
    assert len(merged["actions"]) == 1
    assert merged["actions"][0]["id"] == "act_1"
    assert len(merged["fields"]["field_data"]) == 1
    assert merged["fields"]["name"] == "Updated Name"


# 2. Nested TeleCRM v2 action fields parsing (grant vs enquiry vs denial)
def test_extract_telecrm_actions_reads_nested_fields_accurately():
    ts = _iso(-10)
    grant_payload = {
        "actions": [
            {
                "id": "act_g1",
                "type": "NOTE",
                "fields": {"note": "Customer granted communication permission during screening"},
                "created_on": ts,
            }
        ]
    }
    assert extract_telecrm_actions_authorization(grant_payload)["classification"] == "GENERAL_PERMISSION"

    denial_payload = {
        "actions": [
            {
                "id": "act_g1",
                "type": "NOTE",
                "fields": {"note": "Customer granted communication permission"},
                "created_on": _iso(-20),
            },
            {
                "id": "act_d1",
                "type": "NOTE",
                "fields": {"note": "Customer opted out - do not contact"},
                "created_on": ts,
            },
        ]
    }
    assert extract_telecrm_actions_authorization(denial_payload)["classification"] == "DENIED"

    inbound_wa_payload = {
        "actions": [
            {
                "id": "act_wa1",
                "type": "WHATSAPP_MESSAGE",
                "direction": "INCOMING",
                "fields": {"message": "Hi, share course syllabus"},
                "created_on": ts,
            }
        ]
    }
    res_in = extract_telecrm_actions_authorization(inbound_wa_payload)
    assert res_in["classification"] == "ENQUIRY_RESPONSE"
    assert res_in["inbound_whatsapp"] is True


# 3. Meta held_for_quality_assessment lifecycle -> sent -> delivered -> duplicate prevention
@pytest.mark.asyncio
async def test_held_for_quality_assessment_lifecycle_and_webhook_reconciliation(env):
    TestingSession, _ = env
    ts = _iso(-5)
    raw = _make_telecrm_lead(
        "tc_hold_01",
        name="Ananya Iyer",
        phone="+91 98111 22233",
        email="ananya.hold@example.com",
        extra_fields={
            "general_communication_consent": True,
            "consent_source": "facebook_lead_form:HoldTest",
            "consent_timestamp": ts,
        },
    )
    sched = LeadSyncScheduler()
    await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw), is_historical_mode=False)

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_hold_01")
        q_item = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()
        assert q_item is not None
        lead_id = lead.id
    finally:
        db.close()

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "messages": [{"id": "wamid.HOLD001", "message_status": "held_for_quality_assessment"}]
    }
    post_count = 0

    async def fake_post(url, json=None, headers=None, **kwargs):
        nonlocal post_count
        post_count += 1
        return mock_resp

    with patch("app.services.whatsapp_client.httpx.AsyncClient") as mock_http_cls:
        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_post
        mock_http_cls.return_value.__aenter__.return_value = mock_client
        wa_client = WhatsAppClient()
        with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_client):
            assert await LeadCommunicationQueueService()._process_queue_item(q_item) is True
            # Duplicate retry while held MUST NOT call Meta a second time (atomic claim guard)
            assert await LeadCommunicationQueueService()._process_queue_item(q_item) is False

    assert post_count == 1
    assert resolve_meta_delivery_status("held_for_quality_assessment") == "HELD_FOR_QUALITY_ASSESSMENT"

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_id)
        ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead_id, channel="whatsapp").first()
        assert lead.whatsapp_status == "HELD_FOR_QUALITY_ASSESSMENT"
        assert lead.greeting_sent_at is None
        assert lead.welcome_whatsapp_sent is True
        assert ev.delivery_status == "HELD_FOR_QUALITY_ASSESSMENT"
        assert ev.provider_status == "held_for_quality_assessment"
        assert ev.wamid == "wamid.HOLD001"
        assert ev.sent_at is None

        # Greeting decision engine must treat quality-hold as already sent (no duplicate!)
        dec, _, _ = ensure_fresh_lead_greeting(lead, db)
        assert dec == GreetingDecision.ALREADY_SENT

        # Status snapshot exposes HELD_FOR_QUALITY_ASSESSMENT accurately
        wf_status = OnboardingWorkflow.get_workflow_status(db, lead_id)
        assert wf_status["channels"]["welcome_whatsapp"]["display_status"] == "HELD_FOR_QUALITY_ASSESSMENT"
        assert wf_status["channels"]["welcome_whatsapp"]["awaiting_delivery_confirmation"] is True

        # Webhook `sent` releases hold and stamps sent_at / greeting_sent_at
        t_sent = int(datetime.now(tz=timezone.utc).timestamp())
        _dispatch_status_update({"id": "wamid.HOLD001", "status": "sent", "timestamp": str(t_sent)}, "wh_sent")
        db.refresh(lead)
        db.refresh(ev)
        assert lead.whatsapp_status == "SENT"
        assert ev.delivery_status == "SENT"
        assert ev.sent_at is not None
        assert lead.greeting_sent_at is not None

        # Webhook `delivered` completes delivery confirmation and schedules follow-ups once
        _dispatch_status_update({"id": "wamid.HOLD001", "status": "delivered", "timestamp": str(t_sent + 5)}, "wh_deliv")
        _dispatch_status_update({"id": "wamid.HOLD001", "status": "delivered", "timestamp": str(t_sent + 10)}, "wh_deliv_dup")
        db.refresh(lead)
        db.refresh(ev)
        assert lead.whatsapp_status == "DELIVERED"
        assert ev.delivery_status == "DELIVERED"
        assert ev.delivered_at is not None
    finally:
        db.close()


# 4. Held message receiving `failed` webhook (132015) transitions cleanly to FAILED
@pytest.mark.asyncio
async def test_held_for_quality_assessment_failed_webhook_transitions_to_failed(env):
    TestingSession, _ = env
    db = TestingSession()
    try:
        lead = crud.create_lead(
            db,
            __import__("app.schemas", fromlist=["LeadCreate"]).LeadCreate(
                lead_id="tc_hold_fail",
                name="Fail Test",
                phone="919811133344",
                email="holdfail@example.com",
                source="Facebook",
                status="Fresh Lead",
                data={"general_communication_consent": True, "consent_source": "fb_form", "consent_timestamp": _iso(-5)},
            ),
        )
        ev = models.CommunicationEvent(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient="919811133344",
            message="Template [aa_freshlead_welcome_v1]",
            delivery_status="HELD_FOR_QUALITY_ASSESSMENT",
            whatsapp_status="HELD_FOR_QUALITY_ASSESSMENT",
            provider_status="held_for_quality_assessment",
            wamid="wamid.HOLD_FAIL_1",
            message_version="1.0",
        )
        lead.welcome_whatsapp_sent = True
        lead.whatsapp_status = "HELD_FOR_QUALITY_ASSESSMENT"
        db.add(ev)
        db.commit()

        _dispatch_status_update(
            {
                "id": "wamid.HOLD_FAIL_1",
                "status": "failed",
                "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
                "errors": [{"code": 132015, "title": "Template paused", "message": "Quality score paused template"}],
            },
            "wh_fail_held",
        )
        db.refresh(lead)
        db.refresh(ev)
        assert ev.delivery_status == "FAILED"
        assert ev.provider_error_code == 132015
        assert lead.whatsapp_status == "FAILED"
        assert lead.welcome_whatsapp_sent is False
    finally:
        db.close()


# 5. Three distinct fresh authorized leads -> verify ALL 3 channels & centralized resolver
@pytest.mark.asyncio
async def test_three_distinct_fresh_authorized_leads_all_three_channels(env, monkeypatch):
    TestingSession, crm_notif_dispatch = env
    assert resolve_whatsapp_template_purpose("aa_freshlead_welcome_v1") == "MARKETING"
    assert settings.PREAUTHORIZED_WHATSAPP_TEST_CONTACTS == "[]"

    ts = _iso(-15)
    monkeypatch.setattr(
        settings,
        "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS",
        json.dumps([
            {
                "fb_campaign": "AA_DS_Cohort_2027",
                "authorization_ref": "meta-campaign-ds-cohort-2027-v1",
                "scope": "general_business_communication",
                "authorized_at": _iso(-120),
                "business_name": "Analytics Avenue",
                "source": "meta_lead_ads_disclosure",
            }
        ]),
    )

    # Lead 1: General permission directly in TeleCRM fields (no WA-specific checkbox)
    raw_l1 = _make_telecrm_lead(
        "tc_3lead_01",
        name="Siddharth Rao",
        phone="+91 98220 11101",
        email="siddharth.l1@example.com",
        source="Facebook",
        extra_fields={
            "general_communication_consent": True,
            "consent_source": "facebook_lead_form:GenAI_2027",
            "consent_timestamp": ts,
        },
    )
    # Lead 2: Verified campaign-level authorization via fb_campaign
    raw_l2 = _make_telecrm_lead(
        "tc_3lead_02",
        name="Kavya Sundar",
        phone="09822022202",
        email="kavya.l2@example.com",
        source="Facebook",
        extra_fields={"fb_campaign": "AA_DS_Cohort_2027"},
    )
    # Lead 3: Initially lacks inline consent, recovered via TeleCRM v2 /action/search!
    raw_l3 = _make_telecrm_lead(
        "tc_3lead_03",
        name="Nikhil Verma",
        phone="9822033303",
        email="nikhil.l3@example.com",
        source="Website",
    )

    sched = LeadSyncScheduler()
    for raw in (raw_l1, raw_l2, raw_l3):
        assert await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw), is_historical_mode=False) is True

    # All 3 leads got CRM group notifications and welcome emails scheduled immediately
    assert crm_notif_dispatch.await_count == 3

    db = TestingSession()
    try:
        l1 = crud.get_lead_by_external_id(db, "tc_3lead_01")
        l2 = crud.get_lead_by_external_id(db, "tc_3lead_02")
        l3 = crud.get_lead_by_external_id(db, "tc_3lead_03")

        # Lead 1 & Lead 2 queued WA immediately; Lead 3 waits until TeleCRM action recovery
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=l1.id).count() == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=l2.id).count() == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=l3.id).count() == 0

        # Mock TeleCRM v2 API action recovery returning genuine permission note for Lead 3
        mock_telecrm = MagicMock()
        mock_telecrm.fetch_lead_detail = AsyncMock(return_value=None)
        mock_telecrm.fetch_lead_actions = AsyncMock(
            return_value=[
                {
                    "id": "act_rec_303",
                    "type": "NOTE",
                    "fields": {"note": "Lead granted communication permission for updates"},
                    "created_on": ts,
                }
            ]
        )
        reeval_stats = await OnboardingWorkflow.reevaluate_pending_whatsapp_leads(
            db,
            lead_ids=[l3.id],
            telecrm_service=mock_telecrm,
            fetch_telecrm_actions=True,
            request_id="test_reeval_l3",
        )
        assert reeval_stats["telecrm_recovered"] == 1
        assert reeval_stats["authorized"] == 1
        assert reeval_stats["queued"] == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=l3.id).count() == 1

        # Verify ALL 3 channels: CRM group notif queue + Email pacing queue + WA comm queue (no duplicates!)
        for lead in (l1, l2, l3):
            assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead.id).count() == 1
            assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 1
            assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 1
            assert resolve_whatsapp_authorization(db, lead, lead_id=lead.id).allowed is True
            assert CommunicationAdmissionController.evaluate_admission(db, lead.id, channel="whatsapp").allowed is True
    finally:
        db.close()

    # Dispatch all 3 via mocked Meta Cloud API and verify distinct normalized phone numbers
    dispatched_recipients: list[str] = []
    dispatched_templates: list[str] = []

    async def fake_meta_post(url, json=None, headers=None, **kwargs):
        dispatched_recipients.append(json["to"])
        dispatched_templates.append(json["template"]["name"])
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "messages": [{"id": f"wamid.{json['to']}", "message_status": "accepted"}]
        }
        return resp

    with patch("app.services.whatsapp_client.httpx.AsyncClient") as mock_http_cls:
        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_meta_post
        mock_http_cls.return_value.__aenter__.return_value = mock_client
        wa_client = WhatsAppClient()
        with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_client):
            db = TestingSession()
            try:
                for ext_id in ("tc_3lead_01", "tc_3lead_02", "tc_3lead_03"):
                    lead = crud.get_lead_by_external_id(db, ext_id)
                    q_item = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()
                    assert await LeadCommunicationQueueService()._process_queue_item(q_item) is True
                    # Re-running queue worker must NEVER double-send (atomic claim guard)
                    assert await LeadCommunicationQueueService()._process_queue_item(q_item) is False
            finally:
                db.close()

    assert dispatched_recipients == ["919822011101", "919822022202", "919822033303"]
    assert dispatched_templates == ["aa_freshlead_welcome_v1"] * 3
    assert crm_notif_dispatch.await_count == 3


# 6. Newly imported lead automatically runs TeleCRM detail/action recovery (no manual call)
@pytest.mark.asyncio
async def test_new_lead_automatic_telecrm_recovery_and_failure_isolation(env):
    TestingSession, crm_notif_dispatch = env
    ts = _iso(-5)
    sched = LeadSyncScheduler()

    # Case A: Inline consent missing, TeleCRM action timeline returns genuine permission -> auto-queued!
    sched._telecrm_service = MagicMock()
    sched._telecrm_service.fetch_lead_detail = AsyncMock(return_value=None)
    sched._telecrm_service.fetch_lead_actions = AsyncMock(
        return_value=[
            {
                "id": "act_auto_901",
                "type": "NOTE",
                "fields": {"note": "Customer granted communication permission during onboarding call"},
                "created_on": ts,
            }
        ]
    )
    raw_auto = _make_telecrm_lead(
        "tc_auto_rec_1",
        name="Auto Recover",
        phone="9833011111",
        email="autorec@example.com",
        source="Website",
    )
    assert await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_auto), is_historical_mode=False) is True
    assert sched._telecrm_service.fetch_lead_actions.await_count == 1

    # Case B: TeleCRM API throws timeout/failure -> CRM group notif & email are NOT interrupted!
    sched._telecrm_service.fetch_lead_detail = AsyncMock(side_effect=RuntimeError("TeleCRM 503 timeout"))
    sched._telecrm_service.fetch_lead_actions = AsyncMock(side_effect=RuntimeError("TeleCRM 429 rate limit"))
    raw_fail = _make_telecrm_lead(
        "tc_auto_fail_1",
        name="Resilient Lead",
        phone="9833022222",
        email="resilient@example.com",
        source="Website",
    )
    assert await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_fail), is_historical_mode=False) is True
    assert crm_notif_dispatch.await_count == 2

    db = TestingSession()
    try:
        lead_ok = crud.get_lead_by_external_id(db, "tc_auto_rec_1")
        lead_fail = crud.get_lead_by_external_id(db, "tc_auto_fail_1")
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_ok.id).count() == 1
        assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead_ok.id).count() == 1
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_ok.id).count() == 1

        # TeleCRM error did NOT block CRM notification or welcome email, and did NOT fabricate WA consent
        assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead_fail.id).count() == 1
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_fail.id).count() == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_fail.id).count() == 0
    finally:
        db.close()


# 7. Periodic re-evaluation skips historical/INITIAL_IMPORT_LOCK, respects opt-outs, recovers pending leads
@pytest.mark.asyncio
async def test_periodic_reevaluation_startup_safety_and_cooldown(env):
    TestingSession, _ = env
    ts = _iso(-5)
    sched = LeadSyncScheduler()
    sched._telecrm_service = MagicMock()
    sched._telecrm_service.fetch_lead_detail = AsyncMock(return_value=None)
    sched._telecrm_service.fetch_lead_actions = AsyncMock(return_value=[])

    # Create one pending non-historical lead, one opted-out lead, and one historical lead
    db = TestingSession()
    try:
        pending = crud.create_lead(
            db,
            __import__("app.schemas", fromlist=["LeadCreate"]).LeadCreate(
                lead_id="tc_per_pend", name="Pending Lead", phone="919844011111", email="pend@example.com", status="Fresh Lead", source="Website"
            ),
        )
        opted_out = crud.create_lead(
            db,
            __import__("app.schemas", fromlist=["LeadCreate"]).LeadCreate(
                lead_id="tc_per_optout", name="OptOut Lead", phone="919844022222", email="optout@example.com", status="Fresh Lead", source="Website"
            ),
        )
        opted_out.opted_out = True
        hist = crud.create_historical_lead(
            db,
            __import__("app.schemas", fromlist=["LeadCreate"]).LeadCreate(
                lead_id="tc_per_hist", name="Hist Lead", phone="919844033333", email="hist@example.com", status="Fresh Lead", source="Website"
            ),
        )
        sync_st = db.query(models.TeleCRMSyncState).filter_by(id=1).first()
        sync_st.lock_state = "INITIAL_IMPORT_LOCK"
        db.commit()
        pend_id, opt_id, hist_id = pending.id, opted_out.id, hist.id
    finally:
        db.close()

    # Blocked during INITIAL_IMPORT_LOCK and is_historical_mode=True
    assert await sched._reevaluate_pending_whatsapp_authorizations(is_historical_mode=True, force=True) is None
    assert await sched._reevaluate_pending_whatsapp_authorizations(is_historical_mode=False, force=True) is None
    assert sched._telecrm_service.fetch_lead_actions.await_count == 0

    # Unlock to LIVE_MODE and return genuine permission only for pending lead
    db = TestingSession()
    try:
        db.query(models.TeleCRMSyncState).filter_by(id=1).first().lock_state = "LIVE_MODE"
        db.commit()
    finally:
        db.close()

    sched._telecrm_service.fetch_lead_actions = AsyncMock(
        return_value=[
            {
                "id": "act_per_1",
                "type": "NOTE",
                "fields": {"note": "Customer agreed to receive updates"},
                "created_on": ts,
            }
        ]
    )
    stats = await sched._reevaluate_pending_whatsapp_authorizations(is_historical_mode=False, force=True)
    assert stats["inspected"] == 1
    assert stats["queued"] == 1

    # Immediate non-forced rerun must honor interval cooldown
    assert await sched._reevaluate_pending_whatsapp_authorizations(is_historical_mode=False, force=False) is None

    db = TestingSession()
    try:
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=pend_id).count() == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=opt_id).count() == 0
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=hist_id).count() == 0
    finally:
        db.close()


# 8. TeleCRM v2 action pagination, timeout retry, and 429 rate-limit backoff handling
@pytest.mark.asyncio
async def test_telecrm_fetch_actions_pagination_timeout_and_rate_limit(monkeypatch):
    import httpx
    svc = TeleCRMSyncService()
    svc.access_token = "mock-telecrm-token"
    svc.enterprise_id = "ent_123"
    svc.timeout = 5.0

    sleeps: list[float] = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr("app.services.telecrm_service.asyncio.sleep", fake_sleep)

    calls: list[dict] = []
    responses = [
        # Attempt 1 on page 0 -> 429 rate limited with Retry-After: 1
        MagicMock(status_code=429, headers={"retry-after": "1"}),
        # Attempt 2 on page 0 -> 200 with full page of 2 items
        MagicMock(
            status_code=200,
            json=MagicMock(return_value={"data": [{"id": "a1"}, {"id": "a2"}], "total_count": 3}),
        ),
        # Attempt 1 on page 1 -> Timeout
        httpx.TimeoutException("read timed out"),
        # Attempt 2 on page 1 -> 200 with final 1 item
        MagicMock(
            status_code=200,
            json=MagicMock(return_value={"data": [{"id": "a3"}], "total_count": 3}),
        ),
    ]

    async def fake_post(url, json=None, params=None, headers=None, **kwargs):
        calls.append({"url": url, "params": params})
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    with patch("app.services.telecrm_service.httpx.AsyncClient") as mock_http_cls:
        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_post
        mock_http_cls.return_value.__aenter__.return_value = mock_client
        actions = await svc.fetch_lead_actions("lead_pag_1", limit=2, max_pages=5)

    assert [a["id"] for a in actions] == ["a1", "a2", "a3"]
    assert len(calls) == 4
    assert calls[0]["params"] == {"skip": 0, "limit": 2}
    assert calls[2]["params"] == {"skip": 2, "limit": 2}
    assert 1.0 in sleeps

    # Verify non-retryable 404 fails closed immediately with zero retries
    mock_404 = MagicMock(status_code=404, headers={})
    with patch("app.services.telecrm_service.httpx.AsyncClient") as mock_http_cls:
        mock_client = AsyncMock()
        mock_client.get.return_value = mock_404
        mock_http_cls.return_value.__aenter__.return_value = mock_client
        assert await svc.fetch_lead_detail("missing_lead") is None
        assert mock_client.get.await_count == 1

