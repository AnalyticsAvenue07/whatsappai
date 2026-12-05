"""
Comprehensive Unit & Integration Tests for the Historical TeleCRM Outreach Campaign.
Covers all 22 required safety, eligibility, consent, pacing, locking, recovery,
provider failure, timeout, authentication, and dry-run invariants.

All external providers (SMTP, Meta Cloud API, Baileys bridge) are strictly mocked.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import aiosmtplib
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.api import historical_telecrm_campaign as hist_api
from app.config import settings
from app.database import Base, get_db
from app.services.business_hours import IST
from app.services.email_service import EmailService, PermanentSMTPError
from app.services.historical_telecrm_campaign_service import (
    DEFAULT_HISTORICAL_CAMPAIGN_ID,
    WINDOW_END_EXCLUSIVE_IST,
    WINDOW_END_EXCLUSIVE_UTC,
    WINDOW_START_IST,
    WINDOW_START_UTC,
    HistoricalTeleCRMCampaignService,
)
from app.services.message_types import MessageType
from app.services.meta_template_registry import MetaTemplateRegistry
from app.services.whatsapp_client import MetaCloudAPIError, WhatsAppClient
from app.utils.lock_manager import DBLockManager


@pytest.fixture
def db_setup(monkeypatch):
    """Isolated in-memory SQLite database patched into service & API modules."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(
        "app.services.historical_telecrm_campaign_service.SessionLocal",
        TestingSessionLocal,
    )
    monkeypatch.setattr("app.services.email_service.SessionLocal", TestingSessionLocal, raising=False)
    monkeypatch.setattr("app.services.whatsapp_client.SessionLocal", TestingSessionLocal)

    session = TestingSessionLocal()
    try:
        yield session, TestingSessionLocal
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


def _make_lead(
    idx: int,
    *,
    created_at: datetime,
    status: str = "Fresh",
    historical_import: bool = True,
    opted_out: bool = False,
    marketing_opted_out: bool = False,
    is_duplicate: bool = False,
    handoff_active: bool = False,
    provider_retry_blocked: bool = False,
    phone: str = "919876543210",
    email: str = "lead@example.com",
    data: dict | None = None,
) -> models.Lead:
    # Generate distinct valid 10-digit Indian mobile starting with 9
    if phone == "919876543210":
        phone = f"9198{idx:08d}"
    if email == "lead@example.com":
        email = f"lead{idx}@example.com"
    return models.Lead(
        lead_id=f"telecrm_hist_{idx}_{uuid.uuid4().hex[:6]}",
        name=f"Candidate {idx}",
        phone=phone,
        email=email,
        status=status,
        source="TeleCRM",
        historical_import=historical_import,
        opted_out=opted_out,
        marketing_opted_out=marketing_opted_out,
        is_duplicate=is_duplicate,
        handoff_active=handoff_active,
        provider_retry_blocked=provider_retry_blocked,
        created_at=created_at,
        data=data or {"fields": {"interested_course": "Data Engineering + GenAI"}},
    )


# ---------------------------------------------------------------------------
# 1. Date-window selection tests
# ---------------------------------------------------------------------------

def test_01_date_window_selection_ist_and_utc(db_setup):
    db, _ = db_setup
    assert WINDOW_START_IST == datetime(2026, 11, 6, 0, 0, 0, tzinfo=IST)
    assert WINDOW_END_EXCLUSIVE_IST == datetime(2026, 11, 29, 0, 0, 0, tzinfo=IST)
    assert WINDOW_START_UTC == datetime(2026, 11, 5, 18, 30, 0, tzinfo=timezone.utc)
    assert WINDOW_END_EXCLUSIVE_UTC == datetime(2026, 11, 28, 18, 30, 0, tzinfo=timezone.utc)

    before = _make_lead(1, created_at=datetime(2026, 11, 5, 18, 29, 59, tzinfo=timezone.utc))
    start_exact = _make_lead(2, created_at=datetime(2026, 11, 5, 18, 30, 0, tzinfo=timezone.utc))
    end_last_sec = _make_lead(3, created_at=datetime(2026, 11, 28, 18, 29, 59, tzinfo=timezone.utc))
    end_exclusive = _make_lead(4, created_at=datetime(2026, 11, 28, 18, 30, 0, tzinfo=timezone.utc))

    assert HistoricalTeleCRMCampaignService.is_in_telecrm_window(before) == (False, "BEFORE_WINDOW_START")
    assert HistoricalTeleCRMCampaignService.is_in_telecrm_window(start_exact) == (True, None)
    assert HistoricalTeleCRMCampaignService.is_in_telecrm_window(end_last_sec) == (True, None)
    assert HistoricalTeleCRMCampaignService.is_in_telecrm_window(end_exclusive) == (False, "ON_OR_AFTER_WINDOW_END")


# ---------------------------------------------------------------------------
# 2. Exact 121 imported cohort + dynamic 85 verification (122 total DB leads)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_02_exact_121_imported_cohort_and_dynamic_eligibility(db_setup):
    db, _ = db_setup
    # 1 pre-existing live lead (non-historical, outside/before window)
    existing_live = _make_lead(
        0,
        created_at=datetime(2026, 10, 15, 10, 0, 0, tzinfo=timezone.utc),
        historical_import=False,
    )
    db.add(existing_live)

    # 121 historical imported leads in window:
    # 85 eligible + 15 Not Interested + 10 Wrong Number + 6 Dead Lead + 5 invalid email
    base_dt = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    for i in range(1, 122):
        status = "Fresh"
        email = f"hist{i}@example.com"
        if i <= 15:
            status = "Not Interested"
        elif i <= 25:
            status = "Wrong Number"
        elif i <= 31:
            status = "Dead Lead"
        elif i <= 36:
            email = "bad-email"
        db.add(_make_lead(i, created_at=base_dt + timedelta(minutes=i), status=status, email=email))
    db.commit()

    with patch.object(
        HistoricalTeleCRMCampaignService,
        "verify_live_meta_template",
        AsyncMock(return_value={"approved": True, "live_status": "APPROVED"}),
    ), patch.object(
        HistoricalTeleCRMCampaignService,
        "check_whatsapp_bridge_status",
        AsyncMock(return_value={"connected": True, "group_found": True, "status": "connected"}),
    ):
        dry = await HistoricalTeleCRMCampaignService.run_dry_run(db)

    assert dry["total_database_leads"] == 122
    assert dry["total_imported_historical_leads"] == 121
    assert dry["cohort_in_range_count"] == 121
    assert dry["eligible_candidates"] == 85
    assert dry["excluded_statuses"]["not interested"] == 15
    assert dry["excluded_statuses"]["wrong number"] == 10
    assert dry["excluded_statuses"]["dead lead"] == 6
    assert dry["invalid_email_count"] == 5
    # Without documented marketing consent, email & whatsapp consent eligible counts must be 0 (not 85!)
    assert dry["email_consent_eligible_count"] == 0
    assert dry["whatsapp_consent_eligible_count"] == 0
    assert dry["channel_eligible_counts"]["crm_group"] == 85


# ---------------------------------------------------------------------------
# 3-7. Excluded statuses, opt-outs, consent, invalid email & phone
# ---------------------------------------------------------------------------

def test_03_excluded_statuses(db_setup):
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    for idx, st in enumerate(["Not Interested", "not interested", "Wrong Number", "Dead Lead", "DEAD LEAD"]):
        lead = _make_lead(idx + 1, created_at=base_dt, status=st)
        ok, reasons = HistoricalTeleCRMCampaignService.evaluate_base_eligibility(lead)
        assert not ok
        assert any(r.startswith("EXCLUDED_STATUS_") for r in reasons)

    allowed = _make_lead(99, created_at=base_dt, status="Interested")
    ok_allowed, reasons_allowed = HistoricalTeleCRMCampaignService.evaluate_base_eligibility(allowed)
    assert ok_allowed
    assert reasons_allowed == []


def test_04_opt_out_suppression_and_mid_campaign_opt_out(db_setup):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)

    l_opt = _make_lead(1, created_at=base_dt, opted_out=True)
    l_mkt = _make_lead(2, created_at=base_dt, marketing_opted_out=True)
    ok1, r1 = HistoricalTeleCRMCampaignService.evaluate_base_eligibility(l_opt)
    ok2, r2 = HistoricalTeleCRMCampaignService.evaluate_base_eligibility(l_mkt)
    assert not ok1 and "OPTED_OUT" in r1
    assert not ok2 and "MARKETING_OPTED_OUT" in r2

    # Recipient-level opt-out revokes consent and suppresses pending marketing events
    l_active = _make_lead(3, created_at=base_dt)
    db.add(l_active)
    db.commit()
    db.refresh(l_active)

    HistoricalTeleCRMCampaignService.record_consent(
        db,
        lead_id=l_active.id,
        channel="email",
        consent_granted=True,
        consent_source="telecrm_web_form",
        consent_timestamp=base_dt,
    )
    assert HistoricalTeleCRMCampaignService.evaluate_channel_consent(db, l_active, "email").granted is True

    ev_em = models.HistoricalCampaignEvent(
        campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
        lead_id=l_active.id,
        channel="email",
        message_type="WELCOME_EMAIL",
        message_version="welcome_v2",
        idempotency_key=f"{DEFAULT_HISTORICAL_CAMPAIGN_ID}:{l_active.id}:email:welcome_v2",
        status="PENDING",
    )
    db.add(ev_em)
    db.commit()

    res = HistoricalTeleCRMCampaignService.record_opt_out(db, l_active.id, opt_out_type="marketing")
    db.refresh(ev_em)
    assert res["marketing_opted_out"] is True
    assert ev_em.status == "SUPPRESSED"
    assert HistoricalTeleCRMCampaignService.evaluate_channel_consent(db, l_active, "email").granted is False


def test_05_consent_evidence_validation_and_channel_independence(db_setup):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)

    # Absence of opt-out is NOT consent!
    l_no_consent = _make_lead(1, created_at=base_dt, opted_out=False, marketing_opted_out=False)
    db.add(l_no_consent)
    db.commit()

    c_em = HistoricalTeleCRMCampaignService.evaluate_channel_consent(db, l_no_consent, "email")
    c_wa = HistoricalTeleCRMCampaignService.evaluate_channel_consent(db, l_no_consent, "whatsapp")
    c_grp = HistoricalTeleCRMCampaignService.evaluate_channel_consent(db, l_no_consent, "crm_group")
    assert c_em.granted is False and c_em.status == "UNAVAILABLE_PENDING_REVIEW"
    assert c_em.consent_timestamp is None and c_em.consent_source is None
    assert c_wa.granted is False and c_wa.status == "UNAVAILABLE_PENDING_REVIEW"
    assert c_grp.granted is True and c_grp.status == "OPERATIONAL_EXEMPT"

    # Email consent granted in TeleCRM data, WhatsApp missing -> independent!
    l_email_only = _make_lead(
        2,
        created_at=base_dt,
        data={
            "fields": {
                "email_consent": True,
                "email_consent_source": "landing_page_checkbox",
                "email_consent_timestamp": "2026-11-12T10:00:00Z",
            }
        },
    )
    db.add(l_email_only)
    db.commit()

    c_em2 = HistoricalTeleCRMCampaignService.evaluate_channel_consent(db, l_email_only, "email")
    c_wa2 = HistoricalTeleCRMCampaignService.evaluate_channel_consent(db, l_email_only, "whatsapp")
    assert c_em2.granted is True
    assert c_em2.consent_source == "landing_page_checkbox"
    assert c_wa2.granted is False
    assert c_wa2.status == "UNAVAILABLE_PENDING_REVIEW"

    # Reject inventing missing source/timestamp in record_consent
    with pytest.raises(ValueError):
        HistoricalTeleCRMCampaignService.record_consent(
            db, l_no_consent.id, "email", True, "", base_dt
        )
    with pytest.raises(ValueError):
        HistoricalTeleCRMCampaignService.record_consent(
            db, l_no_consent.id, "email", True, "web_form", None  # type: ignore[arg-type]
        )


def test_06_07_invalid_email_and_phone(db_setup):
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    bad_email = _make_lead(1, created_at=base_dt, email="invalid-email")
    ok_em, r_em = HistoricalTeleCRMCampaignService.evaluate_base_eligibility(bad_email)
    assert not ok_em and "INVALID_EMAIL" in r_em

    missing_email = _make_lead(2, created_at=base_dt, email="")
    ok_mem, r_mem = HistoricalTeleCRMCampaignService.evaluate_base_eligibility(missing_email)
    assert not ok_mem and "MISSING_EMAIL" in r_mem

    dummy_phone = _make_lead(3, created_at=base_dt, phone="1234567890")
    ok_dp, r_dp = HistoricalTeleCRMCampaignService.evaluate_base_eligibility(dummy_phone)
    assert not ok_dp and any("INVALID_PHONE" in x for x in r_dp)

    bad_prefix = _make_lead(4, created_at=base_dt, phone="911234567891")
    ok_bp, r_bp = HistoricalTeleCRMCampaignService.evaluate_base_eligibility(bad_prefix)
    assert not ok_bp and any("INVALID_PHONE" in x for x in r_bp)


# ---------------------------------------------------------------------------
# 8. Historical import handling & isolation from ordinary outbound
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_08_historical_import_flag_preserved_and_ordinary_paths_still_blocked(db_setup):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    lead = _make_lead(
        1,
        created_at=base_dt,
        historical_import=True,
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)

    # Ordinary EmailService call (without historical_campaign_id) MUST still block historical_import=True
    es = EmailService()
    es._smtp_configured = True
    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True):
        ok_ord_em = await es.send_welcome_email(
            name=lead.name, email=lead.email, lead_id=lead.id
        )
        assert ok_ord_em is False

    # Passing historical_campaign_id for a non-historical lead MUST fail closed!
    fresh_lead = _make_lead(2, created_at=base_dt, historical_import=False)
    db.add(fresh_lead)
    db.commit()
    db.refresh(fresh_lead)

    with patch.object(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", True):
        res_fresh_em = await es.send_welcome_email_detailed(
            name=fresh_lead.name,
            email=fresh_lead.email,
            lead_id=fresh_lead.id,
            historical_campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
        )
        assert res_fresh_em["success"] is False
        assert res_fresh_em["reason"] == "not_historical_import"

        wa_res = await WhatsAppClient().send_template(
            to=fresh_lead.phone,
            template_name="aa_freshlead_welcome_v1",
            template_params=["Candidate 2", "Deepak"],
            language_code="en_US",
            lead_id=fresh_lead.id,
            historical_campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
        )
        assert wa_res["success"] is False
        assert wa_res["reason"] == "not_historical_import"

    # Verify historical_import flag was never mutated
    db.refresh(lead)
    assert lead.historical_import is True


# ---------------------------------------------------------------------------
# 9. Duplicate event prevention (DB uniqueness + start idempotency)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_09_duplicate_event_prevention(db_setup):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    lead = _make_lead(
        1,
        created_at=base_dt,
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)

    with patch.object(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", True), \
         patch.object(
             HistoricalTeleCRMCampaignService,
             "verify_live_meta_template",
             AsyncMock(return_value={"approved": True, "live_status": "APPROVED"}),
         ):
        r1 = await HistoricalTeleCRMCampaignService.start_campaign(db, confirm=True)
        r2 = await HistoricalTeleCRMCampaignService.start_campaign(db, confirm=True)

    assert r1["materialized_counts"]["crm_group"]["PENDING"] == 1
    assert r2["materialized_counts"]["crm_group"]["ALREADY_EXISTS"] == 1
    assert r2["materialized_counts"]["email"]["ALREADY_EXISTS"] == 1
    assert r2["materialized_counts"]["whatsapp"]["ALREADY_EXISTS"] == 1

    # DB-level unique constraint must also reject direct duplicate inserts
    from app.services.historical_telecrm_campaign_service import CHANNEL_MESSAGE_VERSIONS
    dup = models.HistoricalCampaignEvent(
        campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
        lead_id=lead.id,
        channel="email",
        message_type="WELCOME_EMAIL",
        message_version=CHANNEL_MESSAGE_VERSIONS["email"],
        idempotency_key="different_key_same_tuple",
        status="PENDING",
    )
    db.add(dup)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# ---------------------------------------------------------------------------
# 10-13. Independent channels & Pacing (300s group, 180s email, 180s whatsapp)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_10_11_12_13_independent_channels_and_exact_pacing(db_setup):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    l1 = _make_lead(
        1,
        created_at=base_dt,
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    l2 = _make_lead(
        2,
        created_at=base_dt + timedelta(minutes=1),
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    db.add_all([l1, l2])
    db.commit()

    svc = HistoricalTeleCRMCampaignService()
    t0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    with patch.object(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False), \
         patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", False), \
         patch.object(settings, "SMTP_HOST", "smtp.example.com"), \
         patch.object(settings, "SMTP_USERNAME", "mailer@example.com"), \
         patch.object(settings, "SMTP_PASSWORD", "secret"), \
         patch.object(settings, "SMTP_FROM_EMAIL", "mailer@example.com"), \
         patch.object(
             HistoricalTeleCRMCampaignService,
             "verify_live_meta_template",
             AsyncMock(return_value={"approved": True, "live_status": "APPROVED"}),
         ), \
         patch(
             "app.services.whatsapp_service.WhatsAppService.send_to_group_safe",
             AsyncMock(return_value={"success": True, "messageId": "baileys_msg_1"}),
         ) as mock_group, \
         patch(
             "app.services.email_service.EmailService._smtp_send",
             AsyncMock(return_value="250 OK"),
         ), \
         patch(
             "app.services.whatsapp_client.WhatsAppClient._send_meta_template",
             AsyncMock(return_value={"success": True, "wamid": "wamid.hist.1", "status": "accepted"}),
         ):
        await HistoricalTeleCRMCampaignService.start_campaign(db, confirm=True)

        # Tick 1 at t0: all 3 channels send lead 1
        res1 = await svc.process_once(now_utc=t0)
        channels_sent_1 = {r["channel"]: r["status"] for r in res1["processed"]}
        assert channels_sent_1 == {"crm_group": "SENT", "email": "SENT", "whatsapp": "SENT"}
        mock_group.assert_called_once()
        assert mock_group.call_args.kwargs["message_type"] == MessageType.CRM_NOTIFICATION

        # Tick 2 at t0 + 179s: NO channel may send (customer=180s, group=300s)
        res2 = await svc.process_once(now_utc=t0 + timedelta(seconds=179))
        assert res2["processed"] == []

        # Tick 3 at t0 + 180s: email & whatsapp send lead 2, group still paced (needs 300s)
        res3 = await svc.process_once(now_utc=t0 + timedelta(seconds=180))
        channels_sent_3 = {r["channel"]: r["status"] for r in res3["processed"]}
        assert channels_sent_3 == {"email": "SENT", "whatsapp": "SENT"}

        # Tick 4 at t0 + 299s: group still blocked
        res4 = await svc.process_once(now_utc=t0 + timedelta(seconds=299))
        assert res4["processed"] == []

        # Tick 5 at t0 + 300s: group sends lead 2
        res5 = await svc.process_once(now_utc=t0 + timedelta(seconds=300))
        channels_sent_5 = {r["channel"]: r["status"] for r in res5["processed"]}
        assert channels_sent_5 == {"crm_group": "SENT"}

    # Verify independent channel failure does NOT stop other channels:
    # Make email fail permanently for lead 3 while group & whatsapp succeed.
    l3 = _make_lead(
        3,
        created_at=base_dt + timedelta(minutes=2),
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    db.add(l3)
    db.commit()

    with patch.object(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "SMTP_HOST", "smtp.example.com"), \
         patch.object(settings, "SMTP_USERNAME", "mailer@example.com"), \
         patch.object(settings, "SMTP_PASSWORD", "secret"), \
         patch.object(settings, "SMTP_FROM_EMAIL", "mailer@example.com"), \
         patch.object(
             HistoricalTeleCRMCampaignService,
             "verify_live_meta_template",
             AsyncMock(return_value={"approved": True, "live_status": "APPROVED"}),
         ), \
         patch(
             "app.services.whatsapp_service.WhatsAppService.send_to_group_safe",
             AsyncMock(return_value={"success": True, "messageId": "baileys_msg_3"}),
         ), \
         patch(
             "app.services.email_service.EmailService._smtp_send",
             AsyncMock(side_effect=PermanentSMTPError(550, "Mailbox unavailable")),
         ), \
         patch(
             "app.services.whatsapp_client.WhatsAppClient._send_meta_template",
             AsyncMock(return_value={"success": True, "wamid": "wamid.hist.3", "status": "accepted"}),
         ):
        # Reset status to RUNNING & materialize l3
        await HistoricalTeleCRMCampaignService.start_campaign(db, confirm=True)
        res_ind = await svc.process_once(now_utc=t0 + timedelta(seconds=650))
        by_ch = {r["channel"]: r["status"] for r in res_ind["processed"]}
        assert by_ch == {"crm_group": "SENT", "email": "FAILED", "whatsapp": "SENT"}


# ---------------------------------------------------------------------------
# 14 & 15. Restart recovery & concurrent worker locking
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_14_15_restart_recovery_and_concurrent_worker_lock(db_setup):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    l1 = _make_lead(1, created_at=base_dt, data={"fields": {"email_consent": True}})
    l2 = _make_lead(2, created_at=base_dt + timedelta(minutes=1), data={"fields": {"email_consent": True}})
    db.add_all([l1, l2])
    db.commit()

    now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    # Simulate two crashed PROCESSING events from prior worker instance
    ev_sent_before_crash = models.HistoricalCampaignEvent(
        campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
        lead_id=l1.id,
        channel="email",
        message_type="WELCOME_EMAIL",
        message_version="welcome_v2",
        idempotency_key=f"{DEFAULT_HISTORICAL_CAMPAIGN_ID}:{l1.id}:email:welcome_v2",
        status="PROCESSING",
        provider_message_id="<msg1@analyticsavenue.in>",
        locked_until=now - timedelta(seconds=10),
    )
    ev_uncertain_crash = models.HistoricalCampaignEvent(
        campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
        lead_id=l2.id,
        channel="email",
        message_type="WELCOME_EMAIL",
        message_version="welcome_v2",
        idempotency_key=f"{DEFAULT_HISTORICAL_CAMPAIGN_ID}:{l2.id}:email:welcome_v2",
        status="PROCESSING",
        provider_message_id=None,
        locked_until=now - timedelta(seconds=10),
    )
    db.add_all([ev_sent_before_crash, ev_uncertain_crash])
    db.commit()

    rec = HistoricalTeleCRMCampaignService.recover_stale_processing_events(
        db, DEFAULT_HISTORICAL_CAMPAIGN_ID, now_utc=now
    )
    db.refresh(ev_sent_before_crash)
    db.refresh(ev_uncertain_crash)
    assert rec == {"reconciled_sent": 1, "marked_uncertain": 1}
    assert ev_sent_before_crash.status == "SENT"
    assert ev_uncertain_crash.status == "UNCERTAIN_TIMEOUT"

    # Concurrent worker locking: held JobLock blocks second worker
    lock_key = f"historical_telecrm_campaign_singleton:{DEFAULT_HISTORICAL_CAMPAIGN_ID}"
    got_lock = await DBLockManager.acquire_job_lock(db, lock_key, ttl_seconds=60, timeout_seconds=1)
    assert got_lock is True
    try:
        with patch.object(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", True):
            svc2 = HistoricalTeleCRMCampaignService()
            res_busy = await svc2.process_once(now_utc=now)
            assert res_busy["status"] == "lock_busy"
    finally:
        DBLockManager.release_job_lock(db, lock_key)


# ---------------------------------------------------------------------------
# 16, 17, 18. SMTP retry, Meta API retry/failure, Uncertain provider timeouts
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_16_17_18_failures_retries_and_uncertain_timeouts(db_setup):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    lead = _make_lead(
        1,
        created_at=base_dt,
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    db.add(lead)
    db.commit()

    svc = HistoricalTeleCRMCampaignService()
    t0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    with patch.object(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "SMTP_HOST", "smtp.example.com"), \
         patch.object(settings, "SMTP_USERNAME", "mailer@example.com"), \
         patch.object(settings, "SMTP_PASSWORD", "secret"), \
         patch.object(settings, "SMTP_FROM_EMAIL", "mailer@example.com"), \
         patch.object(
             HistoricalTeleCRMCampaignService,
             "verify_live_meta_template",
             AsyncMock(return_value={"approved": True, "live_status": "APPROVED"}),
         ):
        await HistoricalTeleCRMCampaignService.start_campaign(
            db, confirm=True, channels=["email", "whatsapp", "crm_group"]
        )

        # Transient SMTP failure -> RETRY_PENDING, Meta 429 rate limit -> RETRY_PENDING, Baileys TIMEOUT -> UNCERTAIN_TIMEOUT
        with patch("app.services.email_service.EmailService._smtp_send", AsyncMock(side_effect=ConnectionError("temp smtp down"))), \
             patch(
                 "app.services.whatsapp_client.WhatsAppClient._send_meta_template",
                 AsyncMock(side_effect=MetaCloudAPIError(429, {"error": {"code": 131056, "message": "Rate limit"}})),
             ), \
             patch(
                 "app.services.whatsapp_service.WhatsAppService.send_to_group_safe",
                 AsyncMock(return_value={"success": False, "error": "Bridge HTTP send timeout (10.0s)"}),
             ):
            r_fail = await svc.process_once(now_utc=t0)
            by_ch = {r["channel"]: r["status"] for r in r_fail["processed"]}
            assert by_ch["email"] == "RETRY_PENDING"
            assert by_ch["whatsapp"] == "RETRY_PENDING"
            assert by_ch["crm_group"] == "UNCERTAIN_TIMEOUT"

        # Verify pacing was NOT advanced on failure/timeout
        pacing = HistoricalTeleCRMCampaignService.get_pacing_state(db, DEFAULT_HISTORICAL_CAMPAIGN_ID)
        assert pacing["email"]["total_sent"] == 0
        assert pacing["whatsapp"]["total_sent"] == 0
        assert pacing["crm_group"]["total_sent"] == 0

        # Retry email succeeds & Meta HTTP timeout -> UNCERTAIN_TIMEOUT
        with patch("app.services.email_service.EmailService._smtp_send", AsyncMock(return_value="250 OK")), \
             patch(
                 "app.services.whatsapp_client.WhatsAppClient._send_meta_template",
                 AsyncMock(side_effect=httpx.ReadTimeout("Meta read timeout")),
             ):
            r_retry = await svc.process_once(now_utc=t0 + timedelta(seconds=60))
            by_ch2 = {r["channel"]: r["status"] for r in r_retry["processed"]}
            assert by_ch2["email"] == "SENT"
            assert by_ch2["whatsapp"] == "UNCERTAIN_TIMEOUT"

    # Audit endpoint data reflects uncertain delivery records
    audit = HistoricalTeleCRMCampaignService.get_recovery_audit(db)
    assert audit["counts"]["sent_records"] == 1
    assert audit["counts"]["uncertain_delivery_records"] == 2


# ---------------------------------------------------------------------------
# 19. Template parameter validation & live Meta WABA verification
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_19_template_param_validation_and_live_meta_verification(db_setup):
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    lead = _make_lead(1, created_at=base_dt)
    params = MetaTemplateRegistry.extract_parameters_for_stage("fresh_lead_welcome", lead)
    assert len(params) == 2
    ok, _ = MetaTemplateRegistry.validate_preflight("aa_freshlead_welcome_v1", "en_US", params, stage="fresh_lead_welcome")
    assert ok is True

    bad_ok, bad_msg = MetaTemplateRegistry.validate_preflight("aa_freshlead_welcome_v1", "en_US", ["OnlyOne"], stage="fresh_lead_welcome")
    assert bad_ok is False
    assert "mismatch" in bad_msg.lower()

    # Live Meta catalog check fails closed when template status is REJECTED
    with patch.object(settings, "META_WABA_ID", "123456"), \
         patch.object(settings, "WHATSAPP_CLOUD_ACCESS_TOKEN", "dummy_tok"), \
         patch.object(
             MetaTemplateRegistry,
             "verify_with_meta_waba",
             AsyncMock(return_value={"status": "SUCCESS", "catalog": {"aa_freshlead_welcome_v1": "REJECTED"}}),
         ), \
         patch.object(
             WhatsAppClient,
             "verify_meta_template",
             AsyncMock(return_value={"template": "aa_freshlead_welcome_v1", "language": "en_US", "status": "REJECTED"}),
         ):
        v = await HistoricalTeleCRMCampaignService.verify_live_meta_template()
        assert v["approved"] is False
        assert v["live_status"] == "REJECTED"


# ---------------------------------------------------------------------------
# 20. Global outbound flags remain disabled
# ---------------------------------------------------------------------------

def test_20_global_outbound_flags_remain_disabled():
    assert settings.OUTBOUND_AUTOMATION_ENABLED is False
    assert settings.CATCHUP_CAMPAIGN_ENABLED is False
    assert settings.HISTORICAL_TELECRM_CAMPAIGN_ENABLED is False


# ---------------------------------------------------------------------------
# 21 & 22. Admin authentication & dry-run never sends messages
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_21_22_auth_protection_and_dry_run_never_sends(db_setup):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    lead = _make_lead(
        1,
        created_at=base_dt,
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    db.add(lead)
    db.commit()

    app = FastAPI()
    app.include_router(hist_api.router)

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    transport = httpx.ASGITransport(app=app)

    protected_calls = [
        ("GET", "/historical-telecrm-campaign/status"),
        ("GET", "/historical-telecrm-campaign/dry-run"),
        ("POST", "/historical-telecrm-campaign/dry-run"),
        ("GET", "/historical-telecrm-campaign/preview"),
        ("POST", "/historical-telecrm-campaign/start"),
        ("POST", "/historical-telecrm-campaign/pause"),
        ("POST", "/historical-telecrm-campaign/resume"),
        ("POST", "/historical-telecrm-campaign/cancel"),
        ("GET", "/historical-telecrm-campaign/events"),
        ("GET", "/historical-telecrm-campaign/audit"),
        ("POST", "/historical-telecrm-campaign/opt-out"),
        ("POST", "/historical-telecrm-campaign/consent"),
    ]

    with patch.object(settings, "ADMIN_SECRET", "test-strong-admin-secret-999"), \
         patch.object(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Unauthenticated -> 401 on all endpoints
            for method, path in protected_calls:
                r = await client.request(method, path, json={})
                assert r.status_code == 401, f"{method} {path} returned {r.status_code}"

            # Wrong secret -> 403 on all endpoints
            for method, path in protected_calls:
                r = await client.request(method, path, headers={"X-Admin-Secret": "wrong"}, json={})
                assert r.status_code == 403, f"{method} {path} returned {r.status_code}"

            # Valid secret -> dry-run succeeds and NEVER sends any message
            with patch("app.services.email_service.EmailService._smtp_send", AsyncMock()) as mock_smtp, \
                 patch("app.services.whatsapp_client.WhatsAppClient._send_meta_template", AsyncMock()) as mock_wa, \
                 patch("app.services.whatsapp_service.WhatsAppService.send_to_group_safe", AsyncMock()) as mock_grp, \
                 patch.object(
                     HistoricalTeleCRMCampaignService,
                     "verify_live_meta_template",
                     AsyncMock(return_value={"approved": True, "live_status": "APPROVED"}),
                 ), \
                 patch.object(
                     HistoricalTeleCRMCampaignService,
                     "check_whatsapp_bridge_status",
                     AsyncMock(return_value={"connected": True, "group_found": True, "status": "connected"}),
                 ):
                r_dry = await client.post(
                    "/historical-telecrm-campaign/dry-run",
                    headers={"Authorization": "Bearer test-strong-admin-secret-999"},
                    json={},
                )
                assert r_dry.status_code == 200
                payload = r_dry.json()
                assert payload["eligible_candidates"] == 1
                assert "previews" in payload
                assert "internal_group_notification" in payload["previews"]
                assert "welcome_email" in payload["previews"]
                assert "whatsapp_template" in payload["previews"]
                mock_smtp.assert_not_called()
                mock_wa.assert_not_called()
                mock_grp.assert_not_called()
                assert db.query(models.HistoricalCampaignEvent).count() == 0
                assert db.query(models.CommunicationEvent).count() == 0

            # Start blocked while HISTORICAL_TELECRM_CAMPAIGN_ENABLED is False -> 403
            r_start_blocked = await client.post(
                "/historical-telecrm-campaign/start",
                headers={"X-Admin-Secret": "test-strong-admin-secret-999"},
                json={"confirm": True},
            )
            assert r_start_blocked.status_code == 403

    # Fail-closed when only placeholder secrets exist
    with patch.object(settings, "ADMIN_SECRET", "change-me-admin-secret"), \
         patch.object(settings, "SECRET_KEY", "change-me-in-production"), \
         patch.dict("os.environ", {"ADMIN_SECRET": "", "SECRET_KEY": ""}, clear=False):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_fail_closed = await client.get(
                "/historical-telecrm-campaign/status",
                headers={"X-Admin-Secret": "change-me-admin-secret"},
            )
            assert r_fail_closed.status_code == 403


@pytest.mark.asyncio
async def test_23_pause_resume_cancel_consent_events_audit_and_webhook_sync(db_setup):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    lead = _make_lead(1, created_at=base_dt)
    db.add(lead)
    db.commit()
    db.refresh(lead)

    app = FastAPI()
    app.include_router(hist_api.router)

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    transport = httpx.ASGITransport(app=app)
    headers = {"X-Admin-Secret": "admin-lifecycle-secret-123"}

    with patch.object(settings, "ADMIN_SECRET", "admin-lifecycle-secret-123"), \
         patch.object(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", True), \
         patch.object(
             HistoricalTeleCRMCampaignService,
             "verify_live_meta_template",
             AsyncMock(return_value={"approved": True, "live_status": "APPROVED"}),
         ):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Record explicit consent via API
            r_con = await client.post(
                "/historical-telecrm-campaign/consent",
                headers=headers,
                json={
                    "lead_id": lead.id,
                    "channel": "whatsapp",
                    "consent_granted": True,
                    "consent_source": "telecrm_verified_form",
                    "consent_timestamp": "2026-11-12T10:05:00Z",
                    "evidence_reference": "form_submission_1001",
                },
            )
            assert r_con.status_code == 200
            assert r_con.json()["consent_granted"] is True

            # Start campaign
            r_start = await client.post(
                "/historical-telecrm-campaign/start",
                headers=headers,
                json={"confirm": True},
            )
            assert r_start.status_code == 200
            start_data = r_start.json()
            assert start_data["status"] == "RUNNING"
            assert start_data["materialized_counts"]["crm_group"]["PENDING"] == 1
            assert start_data["materialized_counts"]["whatsapp"]["PENDING"] == 1
            assert start_data["materialized_counts"]["email"]["SUPPRESSED"] == 1

            # Pause -> worker must NOT process while PAUSED
            r_pause = await client.post("/historical-telecrm-campaign/pause", headers=headers, json={})
            assert r_pause.status_code == 200
            assert r_pause.json()["status"] == "PAUSED"

            svc = HistoricalTeleCRMCampaignService()
            paused_tick = await svc.process_once()
            assert paused_tick["status"] == "PAUSED"
            assert paused_tick["processed"] == []

            # Resume -> RUNNING
            r_res = await client.post(
                "/historical-telecrm-campaign/resume",
                headers=headers,
                json={"confirm": True},
            )
            assert r_res.status_code == 200
            assert r_res.json()["status"] == "RUNNING"

            # Events & Audit & Preview endpoints
            r_ev = await client.get("/historical-telecrm-campaign/events", headers=headers)
            assert r_ev.status_code == 200
            assert r_ev.json()["total"] == 3

            r_aud = await client.get("/historical-telecrm-campaign/audit", headers=headers)
            assert r_aud.status_code == 200
            assert r_aud.json()["counts"]["pending_records"] == 2
            assert r_aud.json()["counts"]["suppressed_records"] == 1

            r_prev = await client.get("/historical-telecrm-campaign/preview", headers=headers)
            assert r_prev.status_code == 200
            assert "welcome_email" in r_prev.json()

            # Simulate WhatsApp webhook delivery sync on wamid
            wa_ev = (
                db.query(models.HistoricalCampaignEvent)
                .filter(
                    models.HistoricalCampaignEvent.lead_id == lead.id,
                    models.HistoricalCampaignEvent.channel == "whatsapp",
                )
                .first()
            )
            wa_ev.status = "SENT"
            wa_ev.provider_message_id = "wamid.sync.test.1"
            db.commit()

            from app.services.historical_telecrm_campaign_service import sync_historical_campaign_webhook_status
            sync_historical_campaign_webhook_status(
                db=db,
                wamid="wamid.sync.test.1",
                comm_event_id=None,
                status_val="delivered",
                provider_dt=datetime(2026, 11, 28, 13, 0, 0, tzinfo=timezone.utc),
            )
            db.commit()
            db.refresh(wa_ev)
            assert wa_ev.status == "DELIVERED"
            assert wa_ev.delivered_at is not None

            # Cancel -> remaining PENDING becomes SKIPPED
            r_cancel = await client.post("/historical-telecrm-campaign/cancel", headers=headers, json={})
            assert r_cancel.status_code == 200
            assert r_cancel.json()["status"] == "CANCELLED"
            assert r_cancel.json()["skipped_pending_events"] == 1


# ---------------------------------------------------------------------------
# 24-26. Strict persisted channel selection & fail-closed enforcement
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_24_crm_group_only_execution_never_claims_or_sends_email_or_whatsapp(db_setup):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    l1 = _make_lead(
        1,
        created_at=base_dt,
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    l2 = _make_lead(
        2,
        created_at=base_dt + timedelta(minutes=1),
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    db.add_all([l1, l2])
    db.commit()
    db.refresh(l1)
    db.refresh(l2)

    svc = HistoricalTeleCRMCampaignService()
    t0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    with patch.object(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "SMTP_HOST", "smtp.example.com"), \
         patch.object(settings, "SMTP_USERNAME", "mailer@example.com"), \
         patch.object(settings, "SMTP_PASSWORD", "secret"), \
         patch.object(settings, "SMTP_FROM_EMAIL", "mailer@example.com"), \
         patch(
             "app.services.whatsapp_service.WhatsAppService.send_to_group_safe",
             AsyncMock(return_value={"success": True, "messageId": "baileys_grp_only_1"}),
         ) as mock_group, \
         patch(
             "app.services.email_service.EmailService._smtp_send",
             AsyncMock(return_value="250 OK"),
         ) as mock_smtp, \
         patch(
             "app.services.whatsapp_client.WhatsAppClient._send_meta_template",
             AsyncMock(return_value={"success": True, "wamid": "wamid.unused.1", "status": "accepted"}),
         ) as mock_wa:
        start_res = await HistoricalTeleCRMCampaignService.start_campaign(
            db, confirm=True, channels=["crm_group"]
        )
        assert start_res["channels"] == ["crm_group"]
        assert list(start_res["materialized_counts"].keys()) == ["crm_group"]
        assert start_res["materialized_counts"]["crm_group"]["PENDING"] == 2

        # Inject unrequested PENDING email and whatsapp events for this campaign_id
        # to prove process_once never claims or sends them and completes on crm_group alone.
        unselected_email = models.HistoricalCampaignEvent(
            campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
            lead_id=l1.id,
            channel="email",
            message_type="WELCOME_EMAIL",
            message_version="welcome_v2",
            idempotency_key=f"{DEFAULT_HISTORICAL_CAMPAIGN_ID}:{l1.id}:email:welcome_v2",
            status="PENDING",
        )
        unselected_wa = models.HistoricalCampaignEvent(
            campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
            lead_id=l1.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            message_version="aa_freshlead_welcome_v1",
            idempotency_key=f"{DEFAULT_HISTORICAL_CAMPAIGN_ID}:{l1.id}:whatsapp:aa_freshlead_welcome_v1",
            status="PENDING",
        )
        db.add_all([unselected_email, unselected_wa])
        db.commit()

        # Tick 1: processes only l1 crm_group; campaign stays RUNNING while l2 crm_group is PENDING
        res1 = await svc.process_once(now_utc=t0)
        assert res1["status"] == "ok"
        assert [(r["channel"], r["lead_id"], r["status"]) for r in res1["processed"]] == [
            ("crm_group", l1.id, "SENT")
        ]
        assert mock_group.call_count == 1
        assert mock_group.call_args.kwargs["message_type"] == MessageType.CRM_NOTIFICATION
        mock_smtp.assert_not_called()
        mock_wa.assert_not_called()

        run_row = db.query(models.HistoricalCampaignRun).filter(
            models.HistoricalCampaignRun.campaign_id == DEFAULT_HISTORICAL_CAMPAIGN_ID
        ).first()
        db.refresh(run_row)
        assert run_row.status == "RUNNING"
        assert run_row.completed_at is None

        # Tick 2 at t0 + 300s: processes l2 crm_group -> completes based on crm_group only
        res2 = await svc.process_once(now_utc=t0 + timedelta(seconds=300))
        assert res2["status"] == "ok"
        assert [(r["channel"], r["lead_id"], r["status"]) for r in res2["processed"]] == [
            ("crm_group", l2.id, "SENT")
        ]
        assert mock_group.call_count == 2
        mock_smtp.assert_not_called()
        mock_wa.assert_not_called()

        db.refresh(unselected_email)
        db.refresh(unselected_wa)
        assert unselected_email.status == "PENDING"
        assert unselected_email.attempt_number == 0
        assert unselected_email.worker_id is None
        assert unselected_email.communication_event_id is None
        assert unselected_wa.status == "PENDING"
        assert unselected_wa.attempt_number == 0
        assert unselected_wa.worker_id is None
        assert unselected_wa.communication_event_id is None

        db.refresh(run_row)
        assert run_row.status == "COMPLETED"
        assert run_row.completed_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_snapshot",
    [
        None,
        "crm_group",
        {},
        {"channels": None},
        {"channels": []},
        {"channels": "crm_group"},
        {"channels": {"crm_group": True}},
        {"channels": [123]},
        {"channels": [""]},
        {"channels": ["sms"]},
        {"channels": ["CRM_GROUP"]},
        {"channels": ["crm_group", "sms"]},
    ],
)
async def test_25_missing_or_invalid_channel_config_fails_closed(db_setup, bad_snapshot):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    lead = _make_lead(
        1,
        created_at=base_dt,
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)

    run_row = models.HistoricalCampaignRun(
        campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
        status="RUNNING",
        window_start_utc=WINDOW_START_UTC,
        window_end_utc=WINDOW_END_EXCLUSIVE_UTC,
        started_at=base_dt,
        started_by="admin",
        config_snapshot=bad_snapshot,
    )
    db.add(run_row)

    events = [
        models.HistoricalCampaignEvent(
            campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
            lead_id=lead.id,
            channel="crm_group",
            message_type=MessageType.CRM_NOTIFICATION.value,
            message_version="v1",
            idempotency_key=f"{DEFAULT_HISTORICAL_CAMPAIGN_ID}:{lead.id}:crm_group:v1",
            status="PENDING",
        ),
        models.HistoricalCampaignEvent(
            campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
            lead_id=lead.id,
            channel="email",
            message_type="WELCOME_EMAIL",
            message_version="welcome_v2",
            idempotency_key=f"{DEFAULT_HISTORICAL_CAMPAIGN_ID}:{lead.id}:email:welcome_v2",
            status="PENDING",
        ),
        models.HistoricalCampaignEvent(
            campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            message_version="aa_freshlead_welcome_v1",
            idempotency_key=f"{DEFAULT_HISTORICAL_CAMPAIGN_ID}:{lead.id}:whatsapp:aa_freshlead_welcome_v1",
            status="PENDING",
        ),
    ]
    db.add_all(events)
    db.commit()

    svc = HistoricalTeleCRMCampaignService()
    t0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    with patch.object(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", True), \
         patch("app.services.whatsapp_service.WhatsAppService.send_to_group_safe", AsyncMock()) as mock_group, \
         patch("app.services.email_service.EmailService._smtp_send", AsyncMock()) as mock_smtp, \
         patch("app.services.whatsapp_client.WhatsAppClient._send_meta_template", AsyncMock()) as mock_wa:
        res = await svc.process_once(now_utc=t0)
        assert res["status"] == "invalid_config"
        assert res["processed"] == []
        assert res.get("error")

        # Calling a second time must also fail closed (and not return lock_busy)
        res_again = await svc.process_once(now_utc=t0 + timedelta(seconds=5))
        assert res_again["status"] == "invalid_config"
        assert res_again["processed"] == []

        mock_group.assert_not_called()
        mock_smtp.assert_not_called()
        mock_wa.assert_not_called()

    db.refresh(run_row)
    assert run_row.status == "RUNNING"
    assert run_row.completed_at is None
    for ev in events:
        db.refresh(ev)
        assert ev.status == "PENDING"
        assert ev.attempt_number == 0
        assert ev.worker_id is None


@pytest.mark.asyncio
async def test_26_selected_channels_completion_waits_for_all_selected_and_ignores_unselected(db_setup):
    db, _ = db_setup
    base_dt = datetime(2026, 11, 12, 10, 0, 0, tzinfo=timezone.utc)
    l1 = _make_lead(
        1,
        created_at=base_dt,
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    l2 = _make_lead(
        2,
        created_at=base_dt + timedelta(minutes=1),
        data={"fields": {"email_consent": True, "whatsapp_consent": True}},
    )
    db.add_all([l1, l2])
    db.commit()
    db.refresh(l1)
    db.refresh(l2)

    svc = HistoricalTeleCRMCampaignService()
    t0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    with patch.object(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", True), \
         patch.object(settings, "SMTP_HOST", "smtp.example.com"), \
         patch.object(settings, "SMTP_USERNAME", "mailer@example.com"), \
         patch.object(settings, "SMTP_PASSWORD", "secret"), \
         patch.object(settings, "SMTP_FROM_EMAIL", "mailer@example.com"), \
         patch(
             "app.services.whatsapp_service.WhatsAppService.send_to_group_safe",
             AsyncMock(return_value={"success": True, "messageId": "baileys_sub_1"}),
         ), \
         patch(
             "app.services.email_service.EmailService._smtp_send",
             AsyncMock(return_value="250 OK"),
         ), \
         patch(
             "app.services.whatsapp_client.WhatsAppClient._send_meta_template",
             AsyncMock(return_value={"success": True, "wamid": "wamid.unused", "status": "accepted"}),
         ) as mock_wa:
        await HistoricalTeleCRMCampaignService.start_campaign(
            db, confirm=True, channels=["crm_group", "email"]
        )

        # Inject an unselected PENDING whatsapp event
        wa_ev = models.HistoricalCampaignEvent(
            campaign_id=DEFAULT_HISTORICAL_CAMPAIGN_ID,
            lead_id=l1.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            message_version="aa_freshlead_welcome_v1",
            idempotency_key=f"{DEFAULT_HISTORICAL_CAMPAIGN_ID}:{l1.id}:whatsapp:aa_freshlead_welcome_v1",
            status="PENDING",
        )
        db.add(wa_ev)
        db.commit()

        # Tick 1: l1 crm_group & l1 email sent -> l2 still pending -> stays RUNNING
        r1 = await svc.process_once(now_utc=t0)
        assert {r["channel"]: r["status"] for r in r1["processed"]} == {"crm_group": "SENT", "email": "SENT"}
        run_row = db.query(models.HistoricalCampaignRun).filter(
            models.HistoricalCampaignRun.campaign_id == DEFAULT_HISTORICAL_CAMPAIGN_ID
        ).first()
        db.refresh(run_row)
        assert run_row.status == "RUNNING"

        # Tick 2 at +180s: l2 email sent, l2 crm_group still paced -> stays RUNNING (crm_group pending!)
        r2 = await svc.process_once(now_utc=t0 + timedelta(seconds=180))
        assert {r["channel"]: r["status"] for r in r2["processed"]} == {"email": "SENT"}
        db.refresh(run_row)
        assert run_row.status == "RUNNING"

        # Tick 3 at +300s: l2 crm_group sent -> all selected channels done -> COMPLETED despite PENDING whatsapp
        r3 = await svc.process_once(now_utc=t0 + timedelta(seconds=300))
        assert {r["channel"]: r["status"] for r in r3["processed"]} == {"crm_group": "SENT"}
        mock_wa.assert_not_called()

        db.refresh(wa_ev)
        assert wa_ev.status == "PENDING"
        assert wa_ev.attempt_number == 0

        db.refresh(run_row)
        assert run_row.status == "COMPLETED"
        assert run_row.completed_at is not None


