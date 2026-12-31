"""
Regression test suite for TeleCRM permission mapping, nested payload persistence,
automatic onboarding eligibility, duplicate prevention, and Meta DELIVERED follow-up gating.

All external message-sending services (Meta Cloud API, SMTP, Baileys group bridge,
OutboundQueue) are mocked. No real messages are sent.

Scenarios covered:
 1. New TeleCRM lead with genuine WhatsApp permission only.
 2. New TeleCRM lead with genuine email permission only.
 3. Both channel permissions present.
 4. Missing permission evidence (consent_evidence_unavailable_pending_review).
 5. Explicit channel opt-out (channel-specific and global).
 6. Partial TeleCRM update preserving existing permission evidence (including raw_payload
    wrapper unwrapping and partial consent.<channel> dicts; explicit denial still wins).
 7. Nested custom_fields and form_data parsing (including fields.form_data, fields.consent,
    custom_fields.field_data, blank unfilled sibling field, and no fabricated fallback evidence_ref).
 8. Duplicate polling without duplicate messages.
 9. Meta delivery webhook triggering follow-ups only after DELIVERED (not SENT/accepted).
10. Invalid or ambiguous permission evidence rejected (placeholders, generated fallback refs,
    future timestamps, ambiguous text, cross-container conflicts).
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
from app.api import leads as leads_api
from app.api import whatsapp_cloud
from app.config import settings
from app.database import Base, get_db
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.historical_telecrm_campaign_service import HistoricalTeleCRMCampaignService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.telecrm_service import TeleCRMSyncService
from app.utils.comm_utils import (
    extract_field_data_channel_consent,
    extract_source_and_permission_metadata,
)


def _iso(offset_minutes: int = -15) -> str:
    return (datetime.now(tz=timezone.utc) + timedelta(minutes=offset_minutes)).isoformat()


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
    monkeypatch.setattr(settings, "ENQUIRY_RESPONSE_EMAIL_ENABLED", False)
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True)
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(settings, "INITIAL_SYNC_SKIP_COMMUNICATION", False)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "crm@example.com")

    app = FastAPI()
    app.include_router(leads_api.router, prefix="/api")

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
    fake_queue.get_candidate_queue_depth.return_value = 0
    fake_queue.get_crm_queue_depth.return_value = 0
    fake_queue.get_queue_depth.return_value = 0
    fake_queue.get_live_customer_event_ids.return_value = set()
    fake_queue.mark_customer_delivered.return_value = None

    fake_notif = MagicMock()
    fake_notif.enqueue_notification_in_tx.return_value = MagicMock(id=1)
    fake_notif.dispatch_for_lead_now = AsyncMock(return_value=True)

    fake_email_sched = MagicMock()
    fake_email_sched.enqueued = []

    def _enqueue_email(lead_id, correlation_id, anchor_time=None):
        fake_email_sched.enqueued.append((lead_id, correlation_id))
        db = TestingSession()
        try:
            return crud.enqueue_email_pacing_task(
                db, lead_id=lead_id, correlation_id=correlation_id, anchor_time=anchor_time
            )
        finally:
            db.close()

    fake_email_sched.enqueue_lead.side_effect = _enqueue_email

    fake_fu_sched = MagicMock()
    fake_fu_sched.wake.return_value = None

    monkeypatch.setattr("app.services.lead_communication_queue.SessionLocal", TestingSession)
    db = TestingSession()
    db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
    db.commit()
    db.close()

    return {
        "Session": TestingSession,
        "app": app,
        "queue": fake_queue,
        "notif": fake_notif,
        "email_sched": fake_email_sched,
        "fu_sched": fake_fu_sched,
    }


def _patch_runtime(env):
    return (
        patch("app.services.lead_sync_scheduler.SessionLocal", env["Session"]),
        patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler", return_value=env["notif"]),
        patch("app.services.email_pacing_scheduler.get_email_pacing_scheduler", return_value=env["email_sched"]),
        patch("app.services.outbound_queue.get_outbound_queue", return_value=env["queue"]),
        patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", new_callable=AsyncMock),
        patch("app.services.lead_sync_scheduler.manager.send_lead_update", new_callable=AsyncMock),
        patch("app.database.SessionLocal", env["Session"]),
        patch("app.services.followup_scheduler.get_followup_scheduler", return_value=env["fu_sched"]),
    )


def _telecrm_raw(lead_id: str, *, extra_fields: dict | None = None, email: str = "learner@example.com", phone: str = "+919876543210"):
    fields = {
        "name": "Karthik Nair",
        "phone": phone,
        "email": email,
        "source": "Facebook Ads",
        "created_on": int(datetime.now(tz=timezone.utc).timestamp() * 1000),
    }
    if extra_fields:
        fields.update(extra_fields)
    return {
        "id": lead_id,
        "status": "Fresh Lead",
        "fields": fields,
    }


# 1. Genuine WhatsApp permission only
@pytest.mark.asyncio
async def test_01_new_telecrm_lead_whatsapp_permission_only(env):
    ts = _iso(-20)
    raw = _telecrm_raw(
        "tc_wa_only_01",
        extra_fields={
            "whatsapp_consent": True,
            "whatsapp_consent_source": "facebook_lead_form:form_wa_01",
            "whatsapp_consent_timestamp": ts,
            "whatsapp_evidence_ref": "meta_sub_wa_01",
        },
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    sched = LeadSyncScheduler()
    p1, p2, p3, p4, p5, p6, p7, p8 = _patch_runtime(env)
    with p1, p2, p3, p4, p5, p6, p7, p8:
        await sched._process_lead(norm, is_historical_mode=False)

    assert len(env["email_sched"].enqueued) == 0
    db_chk1 = env["Session"]()
    try:
        lead_chk1 = crud.get_lead_by_external_id(db_chk1, "tc_wa_only_01")
        assert db_chk1.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_chk1.id).one().status == "PENDING"
        wa_ev1 = db_chk1.query(models.CommunicationEvent).filter_by(
            lead_id=lead_chk1.id, channel="whatsapp", message_type="WELCOME_WHATSAPP"
        ).one()
        assert wa_ev1.template_name == "aa_freshlead_welcome_v1"
        assert wa_ev1.delivery_status == "QUEUED"
    finally:
        db_chk1.close()
    env["notif"].dispatch_for_lead_now.assert_awaited_once()

    db = env["Session"]()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_wa_only_01")
        assert lead.whatsapp_status == "QUEUED"
        assert lead.email_status == "SUPPRESSED"
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
        assert evaluate_lead_consent(db, lead, "email").reason == "consent_evidence_unavailable_pending_review"
    finally:
        db.close()


# 2. Genuine email permission only
@pytest.mark.asyncio
async def test_02_new_telecrm_lead_email_permission_only(env):
    ts = _iso(-20)
    raw = _telecrm_raw(
        "tc_em_only_02",
        extra_fields={
            "email_consent": "Yes, I agree",
            "email_consent_source": "website_enquiry_form",
            "email_consent_timestamp": ts,
            "email_evidence_ref": "web_sub_em_02",
        },
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    sched = LeadSyncScheduler()
    p1, p2, p3, p4, p5, p6, p7, p8 = _patch_runtime(env)
    with p1, p2, p3, p4, p5, p6, p7, p8:
        await sched._process_lead(norm, is_historical_mode=False)

    assert len(env["email_sched"].enqueued) == 1
    assert len(env["queue"].pushed) == 0
    env["notif"].dispatch_for_lead_now.assert_awaited_once()

    db = env["Session"]()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_em_only_02")
        assert lead.email_status == "SCHEDULED"
        assert lead.whatsapp_status == "SUPPRESSED"
        assert evaluate_lead_consent(db, lead, "email").allowed is True
        assert evaluate_lead_consent(db, lead, "whatsapp").reason == "consent_evidence_unavailable_pending_review"
    finally:
        db.close()


# 3. Both channel permissions present
@pytest.mark.asyncio
async def test_03_new_telecrm_lead_both_permissions(env):
    ts = _iso(-20)
    raw = _telecrm_raw(
        "tc_both_03",
        extra_fields={
            "email_consent": True,
            "email_consent_source": "telecrm_verified_form",
            "email_consent_timestamp": ts,
            "email_evidence_ref": "em_ref_03",
            "whatsapp_consent": True,
            "whatsapp_consent_source": "telecrm_verified_form",
            "whatsapp_consent_timestamp": ts,
            "whatsapp_evidence_ref": "wa_ref_03",
        },
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    sched = LeadSyncScheduler()
    p1, p2, p3, p4, p5, p6, p7, p8 = _patch_runtime(env)
    with p1, p2, p3, p4, p5, p6, p7, p8:
        await sched._process_lead(norm, is_historical_mode=False)

    assert len(env["email_sched"].enqueued) == 1
    db_chk = env["Session"]()
    try:
        lead_chk = crud.get_lead_by_external_id(db_chk, "tc_both_03")
        assert db_chk.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_chk.id).one().status == "PENDING"
        wa_ev = db_chk.query(models.CommunicationEvent).filter_by(
            lead_id=lead_chk.id, channel="whatsapp", message_type="WELCOME_WHATSAPP"
        ).one()
        assert wa_ev.template_name == "aa_freshlead_welcome_v1"
        assert wa_ev.delivery_status == "QUEUED"
    finally:
        db_chk.close()
    env["notif"].dispatch_for_lead_now.assert_awaited_once()

    db = env["Session"]()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_both_03")
        assert lead.email_status == "SCHEDULED"
        assert lead.whatsapp_status == "QUEUED"
    finally:
        db.close()


# 4. Missing permission evidence fails closed while internal CRM notification still runs
@pytest.mark.asyncio
async def test_04_missing_permission_evidence_suppressed(env):
    raw = _telecrm_raw("tc_missing_04")
    norm = TeleCRMSyncService()._normalise_lead(raw)
    sched = LeadSyncScheduler()
    p1, p2, p3, p4, p5, p6, p7, p8 = _patch_runtime(env)
    with p1, p2, p3, p4, p5, p6, p7, p8:
        await sched._process_lead(norm, is_historical_mode=False)

    assert len(env["email_sched"].enqueued) == 0
    assert len(env["queue"].pushed) == 0
    env["notif"].dispatch_for_lead_now.assert_awaited_once()

    db = env["Session"]()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_missing_04")
        assert lead.email_status == "SUPPRESSED"
        assert lead.whatsapp_status == "SUPPRESSED"
        assert lead.outreach_status["welcome_email"]["suppression_reason"] == "consent_evidence_unavailable_pending_review"
        assert lead.outreach_status["welcome_whatsapp"]["suppression_reason"] == "consent_evidence_unavailable_pending_review"
        assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead.id).count() == 0
    finally:
        db.close()


# 5. Explicit channel opt-out suppresses opted-out channel while preserving the other
@pytest.mark.asyncio
async def test_05_explicit_channel_opt_out(env):
    ts = _iso(-30)
    db = env["Session"]()
    try:
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id="tc_optout_05",
                name="Meera Krishnan",
                phone="+919876543215",
                email="meera@example.com",
                source="TeleCRM",
                data={
                    "fields": {
                        "email_consent": True,
                        "email_consent_source": "verified_form",
                        "email_consent_timestamp": ts,
                        "whatsapp_consent": True,
                        "whatsapp_consent_source": "verified_form",
                        "whatsapp_consent_timestamp": ts,
                    }
                },
            ),
        )
        ConsentService.record_channel_unsubscribe(db, lead.id, "whatsapp", reason="user_stop_wa")
        assert evaluate_lead_consent(db, lead, "whatsapp").allowed is False
        assert evaluate_lead_consent(db, lead, "whatsapp").status == "OPTED_OUT"
        assert evaluate_lead_consent(db, lead, "email").allowed is True

        # Global opt-out overrides even email
        ConsentService.record_opt_out(db, lead.id, opt_out_type="all", reason="user_stop_all")
        db.refresh(lead)
        assert evaluate_lead_consent(db, lead, "email").allowed is False
        assert evaluate_lead_consent(db, lead, "email").status == "OPTED_OUT"
    finally:
        db.close()


# 6. Partial TeleCRM update preserves existing nested permission evidence (including raw_payload wrapper)
@pytest.mark.asyncio
async def test_06_partial_update_preserves_nested_and_wrapped_evidence(env):
    ts = _iso(-25)
    # Webhook-wrapped existing lead payload with nested fields.form_data + consent provenance
    webhook_wrapped_existing = {
        "lead_id": "tc_partial_06",
        "name": "Divya Menon",
        "raw_payload": {
            "id": "tc_partial_06",
            "fields": {
                "name": "Divya Menon",
                "phone": "+919876543216",
                "email": "divya@example.com",
                "source": "Facebook Ads",
                "form_data": {
                    "custom_fields": {
                        "whatsapp_consent": True,
                        "whatsapp_consent_source": "meta_form:9001",
                        "whatsapp_consent_timestamp": ts,
                        "whatsapp_evidence_ref": "meta_ev_9001",
                    }
                },
            },
            "consent": {
                "email": {
                    "granted": True,
                    "source": "website_form",
                    "timestamp": ts,
                    "evidence_ref": "web_ev_9001",
                }
            },
        },
    }
    # Incoming partial TeleCRM poll update omits consent, custom_fields, and form_data;
    # also passes a partial consent.email dict missing source/timestamp/evidence_ref
    partial_incoming = {
        "id": "tc_partial_06",
        "fields": {"name": "Divya Menon Updated", "phone": "+919876543216", "email": "divya@example.com"},
        "consent": {"email": {"granted": True}},
    }

    merged = ConsentService.merge_preserving_consent_data(webhook_wrapped_existing, partial_incoming)
    assert merged["consent"]["email"]["source"] == "website_form"
    assert merged["consent"]["email"]["timestamp"] == ts
    assert merged["consent"]["email"]["evidence_ref"] == "web_ev_9001"
    assert merged["fields"]["form_data"]["custom_fields"]["whatsapp_consent"] is True
    assert merged["fields"]["form_data"]["custom_fields"]["whatsapp_evidence_ref"] == "meta_ev_9001"

    # Explicit denial/revocation MUST win over prior grant
    denial_incoming = {
        "id": "tc_partial_06",
        "consent": {"email": {"granted": False, "revoked_at": _iso(-5)}},
    }
    merged_denied = ConsentService.merge_preserving_consent_data(merged, denial_incoming)
    assert merged_denied["consent"]["email"]["granted"] is False
    assert merged_denied["consent"]["email"]["revoked_at"] is not None


# 7. Nested custom_fields and form_data parsing (plus blank sibling field & no fabricated fallback ref)
@pytest.mark.asyncio
async def test_07_nested_custom_fields_and_form_data_parsing(env):
    ts = _iso(-18)
    raw = {
        "id": "tc_nested_07",
        "status": "Fresh Lead",
        "fields": {
            "name": "Rohan Kulkarni",
            "phone": "+919876543217",
            "email": "rohan@example.com",
            "source": "Instagram Lead Ad",
            "whatsapp_consent": "",  # Unfilled flat TeleCRM field must NOT trigger false ambiguity
            "form_data": {
                "source": "instagram_lead_form:ig_777",
                "custom_fields": {
                    "field_data": [
                        {
                            "name": "whatsapp_opt_in",
                            "question": "Do you agree to receive updates on WhatsApp?",
                            "values": ["Yes, I agree"],
                            "source": "instagram_lead_form:ig_777",
                            "timestamp": ts,
                        }
                    ]
                },
            },
            "consent": {
                "email": {
                    "granted": True,
                    "source": "instagram_lead_form:ig_777",
                    "timestamp": ts,
                }
            },
        },
    }

    # Verify extract_field_data_channel_consent finds nested fields.form_data.custom_fields.field_data
    # and does NOT fabricate a fake fallback evidence_ref
    fd_wa = extract_field_data_channel_consent(raw, "whatsapp", raw_source="Instagram Lead Ad")
    assert fd_wa is not None
    assert fd_wa["granted"] is True
    assert fd_wa["evidence_ref"] is None

    meta = extract_source_and_permission_metadata("Instagram Lead Ad", raw)
    assert meta["permission_evidence"]["channels"]["whatsapp"]["classification"] == "EXPLICIT_AGREEMENT"
    assert meta["permission_evidence"]["channels"]["email"]["classification"] == "EXPLICIT_AGREEMENT"

    norm = TeleCRMSyncService()._normalise_lead(raw)
    sched = LeadSyncScheduler()
    p1, p2, p3, p4, p5, p6, p7, p8 = _patch_runtime(env)
    with p1, p2, p3, p4, p5, p6, p7, p8:
        await sched._process_lead(norm, is_historical_mode=False)

    db = env["Session"]()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_nested_07")
        em_ev = HistoricalTeleCRMCampaignService.evaluate_channel_consent(db, lead, "email", require_provenance=True)
        wa_ev = HistoricalTeleCRMCampaignService.evaluate_channel_consent(db, lead, "whatsapp", require_provenance=True)
        assert em_ev.granted is True
        assert em_ev.evidence_ref is None
        assert wa_ev.granted is True
        assert wa_ev.evidence_ref is None
        assert len(env["email_sched"].enqueued) == 1
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one().status == "PENDING"
    finally:
        db.close()


# 8. Duplicate polling without duplicate messages
@pytest.mark.asyncio
async def test_08_duplicate_polling_no_duplicate_messages(env):
    ts = _iso(-20)
    raw = _telecrm_raw(
        "tc_dup_08",
        extra_fields={
            "email_consent": True,
            "email_consent_source": "verified_form",
            "email_consent_timestamp": ts,
            "whatsapp_consent": True,
            "whatsapp_consent_source": "verified_form",
            "whatsapp_consent_timestamp": ts,
        },
    )
    norm1 = TeleCRMSyncService()._normalise_lead(raw)
    norm2 = TeleCRMSyncService()._normalise_lead(raw)
    sched = LeadSyncScheduler()
    p1, p2, p3, p4, p5, p6, p7, p8 = _patch_runtime(env)
    with p1, p2, p3, p4, p5, p6, p7, p8:
        first_is_new = await sched._process_lead(norm1, is_historical_mode=False)
        second_is_new = await sched._process_lead(norm2, is_historical_mode=False)

    assert first_is_new is True
    assert second_is_new is False
    assert len(env["email_sched"].enqueued) == 1
    db_chk = env["Session"]()
    try:
        lead_chk = crud.get_lead_by_external_id(db_chk, "tc_dup_08")
        assert db_chk.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_chk.id).count() == 1
    finally:
        db_chk.close()
    env["notif"].dispatch_for_lead_now.assert_awaited_once()


# 9. Meta delivery webhook triggers follow-ups ONLY after DELIVERED (not SENT)
@pytest.mark.asyncio
async def test_09_followups_only_after_meta_delivered(env):
    ts = _iso(-20)
    wamid = "wamid.HBgMOTE5ODc2NTQzMjE5FQIAERgS"
    db = env["Session"]()
    try:
        lead = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id="tc_deliv_09",
                name="Siddharth Iyer",
                phone="+919876543219",
                email="sid@example.com",
                source="TeleCRM",
                data={
                    "fields": {
                        "whatsapp_consent": True,
                        "whatsapp_consent_source": "verified_form",
                        "whatsapp_consent_timestamp": ts,
                    }
                },
            ),
        )
        ev = crud.create_initial_communication_event(
            db,
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient="+919876543219",
            message="Template [aa_freshlead_welcome_v1]: Siddharth Iyer, Consultant",
            delivery_status="SENT",
            template_name="aa_freshlead_welcome_v1",
            message_version="1.0",
        )
        ev.wamid = wamid
        db.commit()
        lead_id = lead.id
    finally:
        db.close()

    now_epoch = str(int(datetime.now(tz=timezone.utc).timestamp()))
    p1, p2, p3, p4, p5, p6, p7, p8 = _patch_runtime(env)
    with p1, p2, p3, p4, p5, p6, p7, p8:
        # Step A: Meta SENT webhook must NOT schedule follow-ups
        whatsapp_cloud._dispatch_status_update(
            {"id": wamid, "status": "sent", "timestamp": now_epoch, "recipient_id": "919876543219"},
            "req_sent_09",
        )
        db = env["Session"]()
        try:
            assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_id).count() == 0
        finally:
            db.close()

        # Step B: Meta DELIVERED webhook MUST schedule INITIAL_5M, INITIAL_30M, INITIAL_1H, INITIAL_6H
        whatsapp_cloud._dispatch_status_update(
            {"id": wamid, "status": "delivered", "timestamp": now_epoch, "recipient_id": "919876543219"},
            "req_deliv_09",
        )
        db = env["Session"]()
        try:
            fus = db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_id).all()
            fu_types = {f.followup_type for f in fus}
            assert fu_types == {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}
        finally:
            db.close()


# 10. Invalid, fabricated, fallback, future, ambiguous, and conflicting permission evidence rejected
@pytest.mark.asyncio
async def test_10_invalid_and_ambiguous_permission_evidence_rejected(env):
    past_ts = _iso(-15)
    future_ts = _iso(60)
    db = env["Session"]()
    try:
        cases = [
            (
                "placeholder_source",
                {
                    "whatsapp_consent": True,
                    "whatsapp_consent_source": "auto",
                    "whatsapp_consent_timestamp": past_ts,
                },
                "INVALID_CONSENT_SOURCE",
            ),
            (
                "generated_fallback_ref",
                {
                    "whatsapp_consent": True,
                    "whatsapp_consent_source": "verified_form",
                    "whatsapp_consent_timestamp": past_ts,
                    "whatsapp_evidence_ref": "lead.data.fields.whatsapp_consent",
                },
                "INVALID_EVIDENCE_REFERENCE",
            ),
            (
                "future_timestamp",
                {
                    "whatsapp_consent": True,
                    "whatsapp_consent_source": "verified_form",
                    "whatsapp_consent_timestamp": future_ts,
                },
                "FUTURE_CONSENT_TIMESTAMP",
            ),
            (
                "ambiguous_selection",
                {
                    "whatsapp_consent": "maybe later",
                    "whatsapp_consent_source": "verified_form",
                    "whatsapp_consent_timestamp": past_ts,
                },
                "AMBIGUOUS_CONSENT_VALUE",
            ),
            (
                "cross_container_conflict",
                {
                    "whatsapp_consent": True,
                    "whatsapp_consent_source": "verified_form",
                    "whatsapp_consent_timestamp": past_ts,
                    "custom_fields": {"whatsapp_consent": False},
                },
                "CONFLICTING_CONSENT_SIGNALS",
            ),
        ]
        for suffix, f_data, expected_reason in cases:
            lead = crud.create_lead(
                db,
                schemas.LeadCreate(
                    lead_id=f"tc_bad_{suffix}",
                    name="Invalid Test",
                    phone="+919876543220",
                    email="bad@example.com",
                    source="TeleCRM",
                    data={"fields": f_data},
                ),
            )
            ev = HistoricalTeleCRMCampaignService.evaluate_channel_consent(
                db, lead, "whatsapp", require_provenance=True
            )
            assert ev.granted is False, f"{suffix} should be rejected"
            assert ev.exclusion_reason == expected_reason, f"{suffix}: expected {expected_reason}, got {ev.exclusion_reason}"
            assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id, channel="whatsapp", consent_granted=True).count() == 0

        # Also verify manual permission API rejects a generated fallback evidence_ref with HTTP 422
        lead_ok = crud.create_lead(
            db,
            schemas.LeadCreate(
                lead_id="tc_bad_manual_fallback",
                name="Manual Fallback Check",
                phone="+919876543221",
                email="mfb@example.com",
                source="MANUAL",
            ),
        )
        lead_ok_id = lead_ok.id
    finally:
        db.close()

    async with AsyncClient(transport=ASGITransport(app=env["app"]), base_url="http://test") as client:
        resp = await client.post(
            f"/api/leads/{lead_ok_id}/permissions",
            json={
                "whatsapp_permission": {
                    "selection": "Yes, I agree",
                    "permission_text": "I agree to receive WhatsApp updates.",
                    "source": "manual_signed_form",
                    "timestamp": past_ts,
                    "scope": "marketing_whatsapp",
                    "evidence_ref": "field_data:whatsapp_opt_in",
                }
            },
        )
    assert resp.status_code == 422
    assert "generated fallback" in resp.text.lower()
