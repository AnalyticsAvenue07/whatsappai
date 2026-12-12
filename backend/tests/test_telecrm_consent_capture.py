"""
Automated Verification Suite: TeleCRM Explicit Consent Capture & Enforcement.

Covers:
1. Explicit WhatsApp consent via TeleCRM polling & webhook intake.
2. Explicit email consent via TeleCRM polling & webhook intake.
3. Independent channel consent (WhatsApp vs Email).
4. Missing consent (no inference from phone, email, status, or source).
5. Invalid or ambiguous / conflicting consent values.
6. Explicit denial persistence and suppression.
7. Consent revocation, stale-poll protection, and subsequent valid updates with AuditLog history.
8. Missing source, timestamp, or evidence (zero fabrication of provenance or evidence_reference).
9. Duplicate TeleCRM polling idempotency (no duplicate consent records or audit churn).
10. Historical lead import protection (historical_import=True untouched, no auto-grant or onboarding).
11. Zero outbound queue creation without valid consent across polling and webhook intake.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models
from app.api.webhooks import router as webhooks_router
from app.config import settings
from app.database import Base, get_db
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.followup_arbiter import FollowupArbiter
from app.services.followup_scheduler import FollowupScheduler
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.outbound_queue import OutboundQueue
from app.services.telecrm_service import TeleCRMSyncService


@pytest.fixture
def isolated_db(monkeypatch):
    """Isolated in-memory SQLite DB wired into all intake, consent, and queue services."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    for target in (
        "app.database.SessionLocal",
        "app.services.lead_sync_scheduler.SessionLocal",
        "app.services.lead_communication_queue.SessionLocal",
        "app.services.email_pacing_scheduler.SessionLocal",
        "app.services.outbound_queue.SessionLocal",
        "app.services.followup_scheduler.SessionLocal",
        "app.services.whatsapp_client.SessionLocal",
        "app.services.email_service.SessionLocal",
        "app.services.lead_notification_scheduler.SessionLocal",
        "app.services.historical_telecrm_campaign_service.SessionLocal",
        "app.api.webhooks.SessionLocal",
    ):
        monkeypatch.setattr(target, TestingSessionLocal, raising=False)

    monkeypatch.setattr("app.api.webhooks._get_fresh_db", TestingSessionLocal)

    session = TestingSessionLocal()
    try:
        yield session, TestingSessionLocal
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def outbound_on_mocked(monkeypatch):
    """Enable OUTBOUND_AUTOMATION_ENABLED in test scope with isolated in-memory OutboundQueue."""
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    oq = OutboundQueue()
    monkeypatch.setattr("app.services.outbound_queue.get_outbound_queue", lambda: oq)
    return oq


def _telecrm_raw_lead(
    *,
    lead_id: str | None = None,
    name: str = "Kavya Nair",
    phone: str | None = None,
    email: str | None = None,
    status: str = "Fresh Lead",
    source: str = "Website",
    created_dt: datetime | None = None,
    extra_fields: dict | None = None,
    root_extra: dict | None = None,
) -> dict:
    lid = lead_id or f"tcrm_{uuid.uuid4().hex[:10]}"
    ph = phone if phone is not None else f"9198{uuid.uuid4().int % 100000000:08d}"
    em = email if email is not None else f"{lid}@example.com"
    cdt = created_dt or datetime.now(tz=timezone.utc)
    fields = {
        "name": name,
        "phone": ph,
        "email": em,
        "source": source,
        "created_on": int(cdt.timestamp() * 1000),
        "modified_on": int(cdt.timestamp() * 1000),
    }
    if extra_fields:
        fields.update(extra_fields)
    payload = {
        "id": lid,
        "status": status,
        "fields": fields,
    }
    if root_extra:
        payload.update(root_extra)
    return payload


# ── 1. Explicit WhatsApp Consent via TeleCRM Intake ──────────────────────────

@pytest.mark.asyncio
async def test_01_telecrm_explicit_whatsapp_consent_persisted_and_enables_whatsapp_only(isolated_db, outbound_on_mocked):
    db, _ = isolated_db
    oq = outbound_on_mocked
    ts = datetime.now(tz=timezone.utc) - timedelta(minutes=1)
    raw = _telecrm_raw_lead(
        extra_fields={
            "whatsapp_consent": True,
            "whatsapp_consent_source": "telecrm_landing_checkbox",
            "whatsapp_consent_timestamp": ts.isoformat(),
            "whatsapp_consent_evidence_ref": "tcrm_form_sub_101",
        }
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    assert norm is not None

    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif, \
         patch("app.services.email_pacing_scheduler.get_email_pacing_scheduler") as mock_ep:
        mock_notif.return_value.enqueue_notification_in_tx = MagicMock()
        is_new = await sched._process_lead(norm, is_historical_mode=False)

    assert is_new is True
    db_lead = crud.get_lead_by_external_id(db, norm.lead_id)
    assert db_lead is not None

    rec_wa = db.query(models.LeadConsentRecord).filter_by(lead_id=db_lead.id, channel="whatsapp").first()
    rec_em = db.query(models.LeadConsentRecord).filter_by(lead_id=db_lead.id, channel="email").first()
    assert rec_wa is not None
    assert rec_wa.consent_granted is True
    assert rec_wa.consent_source == "telecrm_landing_checkbox"
    assert rec_wa.evidence_reference == "tcrm_form_sub_101"
    assert rec_em is None

    assert evaluate_lead_consent(db, db_lead, "whatsapp").allowed is True
    assert evaluate_lead_consent(db, db_lead, "email").allowed is False
    assert oq.get_candidate_queue_depth() == 1
    mock_ep.return_value.enqueue_lead.assert_not_called()


# ── 2. Explicit Email Consent via TeleCRM Intake ─────────────────────────────

@pytest.mark.asyncio
async def test_02_telecrm_explicit_email_consent_persisted_and_enables_email_only(isolated_db, outbound_on_mocked):
    db, _ = isolated_db
    oq = outbound_on_mocked
    ts = datetime.now(tz=timezone.utc) - timedelta(minutes=1)
    raw = _telecrm_raw_lead(
        extra_fields={
            "email_consent": "yes",
            "email_consent_source": "webinar_registration_form",
            "email_consent_timestamp": ts.isoformat(),
            "email_consent_evidence_ref": "webinar_ev_202",
        }
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    assert norm is not None

    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif, \
         patch("app.services.email_pacing_scheduler.get_email_pacing_scheduler") as mock_ep:
        mock_notif.return_value.enqueue_notification_in_tx = MagicMock()
        await sched._process_lead(norm, is_historical_mode=False)

    db_lead = crud.get_lead_by_external_id(db, norm.lead_id)
    rec_em = db.query(models.LeadConsentRecord).filter_by(lead_id=db_lead.id, channel="email").first()
    rec_wa = db.query(models.LeadConsentRecord).filter_by(lead_id=db_lead.id, channel="whatsapp").first()
    assert rec_em is not None
    assert rec_em.consent_granted is True
    assert rec_em.consent_source == "webinar_registration_form"
    assert rec_em.evidence_reference == "webinar_ev_202"
    assert rec_wa is None

    assert evaluate_lead_consent(db, db_lead, "email").allowed is True
    assert evaluate_lead_consent(db, db_lead, "whatsapp").allowed is False
    assert oq.get_candidate_queue_depth() == 0
    mock_ep.return_value.enqueue_lead.assert_called_once_with(db_lead.id, pytest.approx(mock_ep.return_value.enqueue_lead.call_args[0][1]))


# ── 3. Independent Channel Consent via Nested Structure & Webhook ────────────

@pytest.mark.asyncio
async def test_03_independent_channel_consent_via_webhook(isolated_db, monkeypatch):
    db, _ = isolated_db
    monkeypatch.setattr(settings, "TELECRM_ENABLED", True)
    monkeypatch.setattr(settings, "TELECRM_ACCESS_TOKEN", "test_secret_token")
    monkeypatch.setattr(settings, "TELECRM_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)

    sync_state = models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE")
    db.add(sync_state)
    db.commit()

    ts = datetime.now(tz=timezone.utc).isoformat()
    webhook_body = {
        "eventName": "lead_created",
        "lead": _telecrm_raw_lead(
            root_extra={
                "consent": {
                    "whatsapp": {
                        "granted": True,
                        "source": "meta_click_to_wa",
                        "timestamp": ts,
                        "evidence_reference": "meta_lead_99",
                    },
                    "email": {
                        "granted": False,
                        "source": "meta_click_to_wa",
                        "timestamp": ts,
                        "evidence_reference": "meta_lead_99_em",
                    },
                }
            }
        ),
    }

    app = FastAPI()
    app.include_router(webhooks_router)
    app.dependency_overrides[get_db] = lambda: db

    with patch("app.services.lead_communication_queue.get_lead_comm_queue_service") as mock_lq, \
         patch("app.services.email_pacing_scheduler.get_email_pacing_scheduler") as mock_ep:
        mock_lq.return_value.enqueue_lead = MagicMock()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            resp = await client.post(
                "/webhooks/telecrm",
                json=webhook_body,
                headers={"Authorization": "Bearer test_secret_token"},
            )

    assert resp.status_code == 200
    assert resp.json()["action"] == "created"
    db_lead = crud.get_lead_by_external_id(db, webhook_body["lead"]["id"])
    assert evaluate_lead_consent(db, db_lead, "whatsapp").allowed is True
    assert evaluate_lead_consent(db, db_lead, "email").allowed is False
    mock_ep.return_value.enqueue_lead.assert_not_called()
    mock_lq.return_value.enqueue_lead.assert_called_once()


# ── 4 & 11. Missing Consent & Zero Outbound Queue Creation ───────────────────

@pytest.mark.asyncio
async def test_04_missing_consent_creates_zero_candidate_queues_and_keeps_crm_group_active(isolated_db, outbound_on_mocked):
    db, _ = isolated_db
    oq = outbound_on_mocked
    raw = _telecrm_raw_lead(status="Fresh Lead", source="Website", extra_fields={})
    norm = TeleCRMSyncService()._normalise_lead(raw)
    assert norm is not None

    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif:
        mock_notif.return_value.enqueue_notification_in_tx = MagicMock()
        await sched._process_lead(norm, is_historical_mode=False)

    db_lead = crud.get_lead_by_external_id(db, norm.lead_id)
    assert db_lead is not None
    # Internal CRM group notification still operates independently
    mock_notif.return_value.enqueue_notification_in_tx.assert_called_once()

    # Zero consent rows & zero candidate outbound queues / events / followups
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=db_lead.id).count() == 0
    assert oq.get_candidate_queue_depth() == 0
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=db_lead.id).count() == 0
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=db_lead.id).count() == 0
    assert db.query(models.LeadEmailFollowup).filter_by(lead_id=db_lead.id).count() == 0
    assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=db_lead.id).count() == 0
    cand_events = (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.lead_id == db_lead.id,
            models.CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "WELCOME_EMAIL"]),
        )
        .count()
    )
    assert cand_events == 0


# ── 5. Invalid or Ambiguous / Conflicting Consent ────────────────────────────

def test_05_invalid_and_conflicting_consent_fail_closed(isolated_db):
    db, _ = isolated_db
    ts = datetime.now(tz=timezone.utc).isoformat()

    # Ambiguous string ("maybe")
    lead_amb = models.Lead(
        lead_id=f"amb_{uuid.uuid4().hex[:6]}",
        name="Ambiguous",
        phone="919876543211",
        email="amb@example.com",
        status="Fresh Lead",
        data={
            "fields": {
                "whatsapp_consent": "maybe",
                "whatsapp_consent_source": "telecrm",
                "whatsapp_consent_timestamp": ts,
            }
        },
    )
    db.add(lead_amb)
    db.commit()
    ConsentService.sync_explicit_consent_from_payload(db, lead_amb, lead_amb.data)
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead_amb.id).count() == 0
    assert evaluate_lead_consent(db, lead_amb, "whatsapp").allowed is False

    # Conflicting signals (whatsapp_consent=True AND whatsapp_opt_in=False)
    lead_conf = models.Lead(
        lead_id=f"conf_{uuid.uuid4().hex[:6]}",
        name="Conflicting",
        phone="919876543212",
        email="conf@example.com",
        status="Fresh Lead",
        data={
            "fields": {
                "whatsapp_consent": True,
                "whatsapp_opt_in": False,
                "whatsapp_consent_source": "telecrm",
                "whatsapp_consent_timestamp": ts,
            }
        },
    )
    db.add(lead_conf)
    db.commit()
    ConsentService.sync_explicit_consent_from_payload(db, lead_conf, lead_conf.data)
    assert evaluate_lead_consent(db, lead_conf, "whatsapp").allowed is False


# ── 6. Explicit Denial Persistence & Suppression ─────────────────────────────

@pytest.mark.asyncio
async def test_06_explicit_denial_persists_denied_record_and_blocks_dispatch(isolated_db, outbound_on_mocked):
    db, _ = isolated_db
    ts = datetime.now(tz=timezone.utc) - timedelta(minutes=2)
    raw = _telecrm_raw_lead(
        extra_fields={
            "whatsapp_consent": "denied",
            "whatsapp_consent_source": "telecrm_agent_call",
            "whatsapp_consent_timestamp": ts.isoformat(),
            "whatsapp_consent_evidence_ref": "call_log_55",
        }
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif:
        mock_notif.return_value.enqueue_notification_in_tx = MagicMock()
        await sched._process_lead(norm, is_historical_mode=False)

    db_lead = crud.get_lead_by_external_id(db, norm.lead_id)
    rec = db.query(models.LeadConsentRecord).filter_by(lead_id=db_lead.id, channel="whatsapp").first()
    assert rec is not None
    assert rec.consent_granted is False
    assert rec.revoked_at is not None
    assert rec.evidence_reference == "call_log_55"
    assert evaluate_lead_consent(db, db_lead, "whatsapp").allowed is False
    assert FollowupArbiter.evaluate(db, db_lead.id, "INITIAL_30M").allowed is False


# ── 7. Revocation, Stale Replay Guard, and Subsequent Valid Update ───────────

@pytest.mark.asyncio
async def test_07_revocation_stale_replay_protection_and_audit_history(isolated_db, outbound_on_mocked):
    db, _ = isolated_db
    t0 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=1)
    t2 = t0 + timedelta(hours=2)
    lid = f"tcrm_upd_{uuid.uuid4().hex[:8]}"
    phone = f"9198{uuid.uuid4().int % 100000000:08d}"

    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif:
        mock_notif.return_value.enqueue_notification_in_tx = MagicMock()

        # T0: Initial grant via TeleCRM poll
        raw_t0 = _telecrm_raw_lead(
            lead_id=lid,
            phone=phone,
            created_dt=t0,
            extra_fields={
                "whatsapp_consent": True,
                "whatsapp_consent_source": "web_form",
                "whatsapp_consent_timestamp": t0.isoformat(),
                "whatsapp_consent_evidence_ref": "ev_t0",
            },
        )
        await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_t0), is_historical_mode=False)
        db_lead = crud.get_lead_by_external_id(db, lid)
        assert evaluate_lead_consent(db, db_lead, "whatsapp").allowed is True

        # Queue a follow-up that should get cancelled when revocation arrives
        sched_row = models.LeadFollowupSchedule(
            lead_id=db_lead.id,
            followup_type="INITIAL_30M",
            status="PENDING",
            scheduled_at=t1 + timedelta(minutes=30),
            idempotency_key=f"fu_{lid}_30m",
        )
        db.add(sched_row)
        db.commit()

        # T1: Explicit revocation arrives via TeleCRM poll update
        raw_t1 = _telecrm_raw_lead(
            lead_id=lid,
            phone=phone,
            created_dt=t0,
            extra_fields={
                "whatsapp_consent": False,
                "whatsapp_consent_source": "telecrm_agent_update",
                "whatsapp_consent_timestamp": t1.isoformat(),
                "whatsapp_consent_evidence_ref": "ev_t1_revoke",
            },
        )
        await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_t1), is_historical_mode=False)
        db.refresh(db_lead)
        db.refresh(sched_row)
        assert evaluate_lead_consent(db, db_lead, "whatsapp").allowed is False
        assert sched_row.status == "CANCELLED"

        # Replay stale T0 grant -> MUST NOT turn T1 revocation back into a grant!
        ConsentService.sync_explicit_consent_from_payload(db, db_lead, raw_t0)
        assert evaluate_lead_consent(db, db_lead, "whatsapp").allowed is False

        # T2: Genuine newer explicit re-opt-in (T2 > T1) updates record & preserves history in AuditLog
        raw_t2 = _telecrm_raw_lead(
            lead_id=lid,
            phone=phone,
            created_dt=t0,
            extra_fields={
                "whatsapp_consent": True,
                "whatsapp_consent_source": "reoptin_portal",
                "whatsapp_consent_timestamp": t2.isoformat(),
                "whatsapp_consent_evidence_ref": "ev_t2_reoptin",
            },
        )
        await sched._process_lead(TeleCRMSyncService()._normalise_lead(raw_t2), is_historical_mode=False)
        assert evaluate_lead_consent(db, db_lead, "whatsapp").allowed is True
        rec = db.query(models.LeadConsentRecord).filter_by(lead_id=db_lead.id, channel="whatsapp").first()
        assert rec.evidence_reference == "ev_t2_reoptin"

        audit_types = [
            a.event_type
            for a in db.query(models.AuditLog).filter_by(lead_id=db_lead.id).order_by(models.AuditLog.id.asc()).all()
        ]
        assert audit_types == ["CONSENT_GRANTED", "CONSENT_REVOKED", "CONSENT_UPDATED"]


# ── 8. Missing Source, Timestamp, or Evidence (Zero Fabrication) ─────────────

def test_08_missing_source_or_timestamp_rejected_and_evidence_never_fabricated(isolated_db):
    db, _ = isolated_db
    ts = datetime.now(tz=timezone.utc).isoformat()

    # Missing source -> no record persisted, fails closed
    l_no_src = models.Lead(
        lead_id=f"nosrc_{uuid.uuid4().hex[:6]}",
        phone="919876543213",
        status="Fresh Lead",
        data={"fields": {"whatsapp_consent": True, "whatsapp_consent_timestamp": ts}},
    )
    db.add(l_no_src)
    db.commit()
    ConsentService.sync_explicit_consent_from_payload(db, l_no_src, l_no_src.data)
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=l_no_src.id).count() == 0
    assert evaluate_lead_consent(db, l_no_src, "whatsapp").allowed is False

    # Missing timestamp -> no record persisted, fails closed
    l_no_ts = models.Lead(
        lead_id=f"nots_{uuid.uuid4().hex[:6]}",
        phone="919876543214",
        status="Fresh Lead",
        data={"fields": {"whatsapp_consent": True, "whatsapp_consent_source": "web_form"}},
    )
    db.add(l_no_ts)
    db.commit()
    ConsentService.sync_explicit_consent_from_payload(db, l_no_ts, l_no_ts.data)
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=l_no_ts.id).count() == 0
    assert evaluate_lead_consent(db, l_no_ts, "whatsapp").allowed is False

    # Valid source + timestamp WITHOUT evidence_ref -> evidence_reference MUST remain None (never fabricated!)
    l_no_ev = models.Lead(
        lead_id=f"noev_{uuid.uuid4().hex[:6]}",
        phone="919876543215",
        status="Fresh Lead",
        data={
            "fields": {
                "whatsapp_consent": True,
                "whatsapp_consent_source": "web_form",
                "whatsapp_consent_timestamp": ts,
            }
        },
    )
    db.add(l_no_ev)
    db.commit()
    ConsentService.sync_explicit_consent_from_payload(db, l_no_ev, l_no_ev.data)
    rec = db.query(models.LeadConsentRecord).filter_by(lead_id=l_no_ev.id, channel="whatsapp").first()
    assert rec is not None
    assert rec.evidence_reference is None


# ── 9. Duplicate TeleCRM Polling Idempotency ─────────────────────────────────

@pytest.mark.asyncio
async def test_09_duplicate_polling_is_idempotent_without_duplicate_records_or_audits(isolated_db, outbound_on_mocked):
    db, _ = isolated_db
    oq = outbound_on_mocked
    ts = datetime.now(tz=timezone.utc) - timedelta(minutes=1)
    raw = _telecrm_raw_lead(
        extra_fields={
            "whatsapp_consent": True,
            "whatsapp_consent_source": "telecrm_form",
            "whatsapp_consent_timestamp": ts.isoformat(),
            "whatsapp_consent_evidence_ref": "ev_idemp_1",
        }
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    sched = LeadSyncScheduler()
    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif:
        mock_notif.return_value.enqueue_notification_in_tx = MagicMock()
        await sched._process_lead(norm, is_historical_mode=False)
        await sched._process_lead(norm, is_historical_mode=False)
        await sched._process_lead(norm, is_historical_mode=False)

    db_lead = crud.get_lead_by_external_id(db, norm.lead_id)
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=db_lead.id, channel="whatsapp").count() == 1
    assert db.query(models.AuditLog).filter_by(lead_id=db_lead.id).count() == 1
    assert oq.get_candidate_queue_depth() == 1


# ── 10. Historical Lead Import Protection ────────────────────────────────────

@pytest.mark.asyncio
async def test_10_historical_lead_import_never_auto_consented_or_onboarded(isolated_db, outbound_on_mocked):
    db, _ = isolated_db
    oq = outbound_on_mocked
    past_dt = datetime(2025, 6, 1, 10, 0, 0, tzinfo=timezone.utc)
    raw = _telecrm_raw_lead(
        status="Interested",
        created_dt=past_dt,
        extra_fields={
            "whatsapp_consent": True,
            "whatsapp_consent_source": "legacy_form",
            "whatsapp_consent_timestamp": past_dt.isoformat(),
            "email_consent": True,
            "email_consent_source": "legacy_form",
            "email_consent_timestamp": past_dt.isoformat(),
        },
    )
    norm = TeleCRMSyncService()._normalise_lead(raw)
    sched = LeadSyncScheduler()

    with patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif, \
         patch("app.services.email_pacing_scheduler.get_email_pacing_scheduler") as mock_ep:
        mock_notif.return_value.enqueue_notification_in_tx = MagicMock()
        await sched._process_lead(norm, is_historical_mode=False)
        # Re-poll same historical lead as existing record
        await sched._process_lead(norm, is_historical_mode=False)

    db_lead = crud.get_lead_by_external_id(db, norm.lead_id)
    assert db_lead.historical_import is True
    assert db_lead.communication_pending is False
    # Normal intake MUST NOT auto-create consent records or onboarding queues on historical leads
    assert db.query(models.LeadConsentRecord).filter_by(lead_id=db_lead.id).count() == 0
    assert oq.get_candidate_queue_depth() == 0
    mock_ep.return_value.enqueue_lead.assert_not_called()


# ── 11b. TeleCRM Webhook Without Consent Must Not Create Outbound Queues ─────

@pytest.mark.asyncio
async def test_11_webhook_without_consent_creates_zero_outbound_queues(isolated_db, monkeypatch):
    db, _ = isolated_db
    monkeypatch.setattr(settings, "TELECRM_ENABLED", True)
    monkeypatch.setattr(settings, "TELECRM_ACCESS_TOKEN", "test_secret_token")
    monkeypatch.setattr(settings, "TELECRM_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)

    db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
    db.commit()

    webhook_body = {
        "eventName": "lead_created",
        "lead": _telecrm_raw_lead(status="Fresh Lead", extra_fields={}),
    }

    app = FastAPI()
    app.include_router(webhooks_router)
    app.dependency_overrides[get_db] = lambda: db

    with patch("app.services.lead_communication_queue.get_lead_comm_queue_service") as mock_lq, \
         patch("app.services.email_pacing_scheduler.get_email_pacing_scheduler") as mock_ep, \
         patch("app.api.webhooks._task_crm_notification", new=AsyncMock()) as mock_crm:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            resp = await client.post(
                "/webhooks/telecrm",
                json=webhook_body,
                headers={"Authorization": "Bearer test_secret_token"},
            )

    assert resp.status_code == 200
    db_lead = crud.get_lead_by_external_id(db, webhook_body["lead"]["id"])
    assert db_lead is not None
    mock_lq.return_value.enqueue_lead.assert_not_called()
    mock_ep.return_value.enqueue_lead.assert_not_called()
    mock_crm.assert_awaited_once()
