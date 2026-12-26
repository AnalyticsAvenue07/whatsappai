"""
Focused regression tests for:
  1. Manual lead duplicate prevention by normalized phone / email.
  2. Independent email vs WhatsApp follow-up state (WA-only stops never block email follow-ups).
  3. Facebook Lead Ads extraction across nested fields, top-level fallback, and field_data.
  4. Accurate delivery status separation (QUEUED != SENT != DELIVERED).
  5. Production safety switch invariant (OUTBOUND_AUTOMATION_ENABLED=true).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.api import leads as leads_api
from app.config import settings
from app.database import Base, get_db
from app.services.awareness_eligibility import awareness_ineligibility_reason
from app.services.consent_service import ConsentService
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.outbound_queue import OutboundQueue
from app.services.telecrm_service import TeleCRMSyncService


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
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True)
    monkeypatch.setattr(settings, "TELECRM_POLLING_ENABLED", True)
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "cloud_api")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.mock.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-password")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@analyticsavenue.in")

    oq = OutboundQueue()
    monkeypatch.setattr("app.services.outbound_queue.get_outbound_queue", lambda: oq)

    app = FastAPI()
    app.include_router(leads_api.router, prefix="/api")

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", new_callable=AsyncMock, return_value=True), \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock):
        yield app, TestingSession


@pytest.mark.asyncio
async def test_manual_lead_deduplicates_by_phone_and_email(env):
    app, TestingSession = env
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        r1 = await client.post("/api/leads/", json={
            "lead_id": "manual_phone_1",
            "name": "Ravi Kumar",
            "phone": "+91 98765 43210",
            "email": "ravi@example.com",
            "source": "MANUAL",
        })
        assert r1.status_code == 200
        first_id = r1.json()["id"]

        # Same phone formatted differently, brand-new external lead_id
        r2 = await client.post("/api/leads/", json={
            "lead_id": "manual_phone_2",
            "name": "Ravi Kumar Duplicate",
            "phone": "9876543210",
            "email": "ravi.alt@example.com",
            "source": "MANUAL",
        })
        assert r2.status_code == 200
        assert r2.json()["id"] == first_id

        # Email-only duplicate check (no phone supplied)
        r3 = await client.post("/api/leads/", json={
            "lead_id": "manual_email_1",
            "name": "Priya Nair",
            "email": "PRIYA@example.com",
            "source": "MANUAL",
        })
        assert r3.status_code == 200
        priya_id = r3.json()["id"]

        r4 = await client.post("/api/leads/", json={
            "lead_id": "manual_email_2",
            "name": "Priya Nair Dup",
            "email": "priya@example.com",
            "source": "MANUAL",
        })
        assert r4.status_code == 200
        assert r4.json()["id"] == priya_id

    db = TestingSession()
    try:
        assert db.query(models.Lead).count() == 2
    finally:
        db.close()


def test_whatsapp_only_stop_does_not_block_email_awareness_followups(env):
    _, TestingSession = env
    db = TestingSession()
    try:
        ts = datetime.now(tz=timezone.utc)
        for idx, stop_reason in enumerate([
            "PROVIDER_131049",
            "PROVIDER_131026",
            "greeting_delivery_failed",
            "whatsapp_opted_out",
            "invalid_phone_number",
        ], start=1):
            lead = crud.create_lead(db, schemas.LeadCreate(
                lead_id=f"indep_fu_{idx}",
                name=f"Indep Lead {idx}",
                phone=f"91980000100{idx}",
                email=f"indep{idx}@example.com",
                source="Facebook Lead Ads",
            ))
            ConsentService.record_consent(db, lead.id, "email", True, "facebook_lead_form:f1", ts, evidence_reference=f"ev_{idx}")
            lead.initial_followup_sequence_stopped = True
            lead.sequence_stop_reason = stop_reason
            db.commit()
            assert awareness_ineligibility_reason(lead, db=db) is None, f"WA-only stop '{stop_reason}' wrongly blocked email follow-up"

        # True cross-channel stops MUST still block email awareness follow-ups
        for idx, stop_reason in enumerate(["candidate_replied", "candidate_opted_out", "handoff_active"], start=10):
            lead = crud.create_lead(db, schemas.LeadCreate(
                lead_id=f"stop_fu_{idx}",
                name=f"Stop Lead {idx}",
                phone=f"9198000010{idx}",
                email=f"stop{idx}@example.com",
                source="Facebook Lead Ads",
            ))
            ConsentService.record_consent(db, lead.id, "email", True, "facebook_lead_form:f1", ts, evidence_reference=f"ev_{idx}")
            lead.initial_followup_sequence_stopped = True
            lead.sequence_stop_reason = stop_reason
            db.commit()
            assert awareness_ineligibility_reason(lead, db=db) == "initial_followup_sequence_stopped"
    finally:
        db.close()


def test_facebook_lead_extraction_fallback_across_top_level_fields_and_field_data():
    now = datetime.now(tz=timezone.utc)
    raw = {
        "id": "fb_mixed_001",
        "status": "Fresh Lead",
        "email": "MIXED@Example.COM",
        "fields": {
            "source": "Facebook Ads",
            "fb_form_id": "form_mixed_01",
            "created_on": int(now.timestamp() * 1000),
            "field_data": [
                {"name": "full_name", "values": ["Vikram Seth"]},
                {"name": "phone_number", "values": ["+91 98401 23456"]},
            ],
        },
    }
    norm = TeleCRMSyncService()._normalise_lead(raw)
    assert norm is not None
    assert norm.name == "Vikram Seth"
    assert norm.phone == "+91 98401 23456"
    assert norm.email == "mixed@example.com"
    assert norm.source_normalized == "FACEBOOK"


@pytest.mark.asyncio
async def test_queued_messages_never_marked_delivered_before_confirmation(env):
    _, TestingSession = env
    db = TestingSession()
    ts = datetime.now(tz=timezone.utc)
    lead = crud.create_lead(db, schemas.LeadCreate(
        lead_id="status_sep_01",
        name="Sneha Iyer",
        phone="919876500099",
        email="sneha@example.com",
        source="Facebook Lead Ads",
    ))
    ConsentService.record_consent(db, lead.id, "email", True, "facebook_lead_form:f9", ts, evidence_reference="ev_em_9")
    ConsentService.record_consent(db, lead.id, "whatsapp", True, "facebook_lead_form:f9", ts, evidence_reference="ev_wa_9")

    ep = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="corr_em_sep_01",
        status="SCHEDULED",
        scheduled_send_at=ts - timedelta(seconds=5),
    )
    cq = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id="notif_greeting_sep_01",
        status="PENDING",
        priority=1,
        task_category="GREETING",
        transport="cloud_api",
    )
    db.add_all([ep, cq])
    db.commit()
    db.refresh(ep)
    db.refresh(cq)
    db.close()

    # Email SMTP accepted -> SENT (NOT DELIVERED)
    email_sched = EmailPacingScheduler()
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", new_callable=AsyncMock, return_value=True), \
         patch("app.services.email_pacing_scheduler._email_service.get_last_outcome", return_value={"message_id": "<msg-sep-01>", "status": "accepted"}):
        assert await email_sched._process_email_task(ep, worker_id="w_em") is True

    # Meta WhatsApp accepted -> SENT (NOT DELIVERED)
    wa_mock = MagicMock()
    wa_mock.send_template = AsyncMock(return_value={"status": "accepted", "wamid": "wamid.sep.001"})
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_mock):
        assert await LeadCommunicationQueueService()._process_queue_item(cq, worker_id="w_wa") is True

    db = TestingSession()
    try:
        refreshed = crud.get_lead(db, lead.id)
        assert refreshed.email_status == "SENT"
        assert refreshed.whatsapp_status == "SENT"
        assert refreshed.greeting_delivered_at is None
        em_ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, channel="email", message_type="WELCOME_EMAIL").one()
        wa_ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP").one()
        assert em_ev.delivery_status == "SENT"
        assert em_ev.provider_status == "accepted"
        assert em_ev.delivered_at is None
        assert wa_ev.delivery_status == "SENT"
        assert wa_ev.provider_status == "accepted"
        assert wa_ev.wamid == "wamid.sep.001"
        assert wa_ev.delivered_at is None
    finally:
        db.close()


def test_outbound_automation_enabled_remains_true_in_env_files():
    repo_root = Path(__file__).resolve().parents[2]
    for env_path in (repo_root / ".env", repo_root / "backend" / ".env"):
        if env_path.exists():
            content = env_path.read_text(encoding="utf-8", errors="ignore")
            assert "OUTBOUND_AUTOMATION_ENABLED=true" in content, f"{env_path} must keep OUTBOUND_AUTOMATION_ENABLED=true"
