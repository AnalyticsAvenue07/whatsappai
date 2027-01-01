"""Fresh-lead onboarding against isolated PostgreSQL, with external APIs mocked."""

from datetime import datetime, timezone
import os
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app import models
from app.api.whatsapp_cloud import _dispatch_status_update
from app.config import settings
from app.services.followup_scheduler import FollowupScheduler
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.telecrm_service import NormalisedLead
from app.services.welcome_delivery import RECIPIENT_CONFIRMED, record_recipient_confirmation
from app.services.whatsapp_client import WhatsAppClient


@pytest.fixture
def postgres_sessions(monkeypatch):
    url = os.getenv("TEST_DATABASE_URL", "")
    if not url.startswith("postgresql"):
        pytest.skip("Set TEST_DATABASE_URL to a disposable PostgreSQL database.")
    schema = f"test_fresh_lead_{uuid4().hex}"
    admin = create_engine(url)
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_engine(url, connect_args={"options": f"-c search_path={schema}"})
        try:
            models.Base.metadata.create_all(engine)
            sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
            for module in (
                "database", "services.lead_sync_scheduler", "services.lead_communication_queue",
                "services.email_pacing_scheduler", "services.whatsapp_client",
                "services.lead_notification_scheduler",
            ):
                monkeypatch.setattr(f"app.{module}.SessionLocal", sessions)
            for name, value in {
                "OUTBOUND_AUTOMATION_ENABLED": True,
                "COMMUNICATION_QUEUE_ENABLED": True,
                "INDEPENDENT_CHANNEL_ONBOARDING": True,
                "TELECRM_ACCESS_TOKEN": "mock-telecrm",
                "WHATSAPP_TRANSPORT": "cloud_api",
                "WHATSAPP_PHONE_NUMBER_ID": "123456789012345",
                "WHATSAPP_CLOUD_ACCESS_TOKEN": "mock-meta",
                "META_GREETING_TEMPLATE_NAME": "aa_freshlead_welcome_v1",
                "META_GREETING_TEMPLATE_LANGUAGE": "en_US",
                "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS": "[]",
                "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS": "[]",
                "FOLLOWUP_5M_ENABLED": True,
                "FOLLOWUP_30M_ENABLED": True,
                "FOLLOWUP_1H_ENABLED": True,
                "FOLLOWUP_6H_ENABLED": True,
            }.items():
                monkeypatch.setattr(settings, name, value)
            yield sessions
        finally:
            engine.dispose()
    finally:
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.mark.asyncio
async def test_telecrm_action_to_meta_and_atomic_followups(postgres_sessions):
    sessions = postgres_sessions
    now = datetime.now(timezone.utc)
    supplier = LeadSyncScheduler()
    supplier._telecrm_service.fetch_lead_detail = AsyncMock(return_value=None)
    supplier._telecrm_service.fetch_lead_actions = AsyncMock(return_value=[
        {"id": "action-confirmed", "type": "note", "text": "Customer consented to WhatsApp marketing",
         "timestamp": now.isoformat()},
    ])
    incoming = NormalisedLead(
        lead_id="fresh_telecrm_test", name="Test Candidate", phone="+919840000033",
        email="candidate@example.test", status="Fresh Lead", source="TeleCRM",
        created_at=now, raw_payload={"email_opt_out": True},
    )

    # Simulate a restart after the import row was committed and before queue admission.
    with patch("app.services.onboarding_workflow.OnboardingWorkflow.start_lead_onboarding",
               side_effect=RuntimeError("simulated restart")):
        with pytest.raises(RuntimeError, match="simulated restart"):
            await supplier._process_lead(incoming)

    with patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now",
               new_callable=AsyncMock):
        restarted = LeadSyncScheduler()
        restarted._telecrm_service = supplier._telecrm_service
        await restarted._process_lead(incoming)
        # Recover delayed action evidence as the polling worker would.
        from app.services.onboarding_workflow import OnboardingWorkflow
        with sessions() as db:
            lead = db.query(models.Lead).filter_by(lead_id=incoming.lead_id).one()
            lead_id = lead.id
            await OnboardingWorkflow.reevaluate_pending_whatsapp_leads(
                db, lead_ids=[lead_id], telecrm_service=restarted._telecrm_service, fetch_telecrm_actions=True,
            )
        await restarted._process_lead(incoming)

    with sessions() as db:
        assert db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=lead_id).count() == 1
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_id).count() == 0
        task = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one()

    wamid = "wamid.test-fresh"
    status = {"id": wamid, "status": "delivered", "timestamp": str(int(now.timestamp())),
              "recipient_id": "919840000033"}
    assert _dispatch_status_update(status, "early-webhook") is False
    response = MagicMock(status_code=200)
    response.json.return_value = {"messages": [{"id": wamid, "message_status": "held_for_quality_assessment"}]}
    with patch("app.services.whatsapp_client.httpx.AsyncClient") as http, \
         patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=WhatsAppClient()):
        client = AsyncMock()
        client.post.return_value = response
        http.return_value.__aenter__.return_value = client
        assert await LeadCommunicationQueueService()._process_queue_item(task)
        assert not await LeadCommunicationQueueService()._process_queue_item(task)
        client.post.assert_awaited_once()
        payload = client.post.call_args.kwargs["json"]
        assert payload["to"] == "919840000033"
        assert payload["template"]["name"] == "aa_freshlead_welcome_v1"
        assert payload["template"]["language"]["code"] == "en_US"
        assert payload["template"]["components"][0]["parameters"][0]["text"] == incoming.name

    with patch.object(FollowupScheduler, "schedule_initial_followups", side_effect=RuntimeError("rollback")):
        assert _dispatch_status_update(status, "rollback-test") is False
    with sessions() as db:
        assert db.query(models.CommunicationEvent).filter_by(wamid=wamid).one().delivery_status == "HELD_FOR_QUALITY_ASSESSMENT"
        assert not db.query(models.LeadFollowupSchedule).count()

    assert _dispatch_status_update(status, "webhook-retry") is True
    assert _dispatch_status_update({**status, "status": "read"}, "read-webhook") is True
    assert _dispatch_status_update(status, "duplicate-webhook") is True
    with sessions() as db:
        assert db.query(models.CommunicationEvent).filter_by(wamid=wamid).one().delivery_status == "READ"
        rows = db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_id).all()
        assert len(rows) == 4
        assert {row.followup_type for row in rows} == {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}


def test_postgres_recipient_confirmation_and_later_webhook(postgres_sessions):
    sessions = postgres_sessions
    now = datetime.now(timezone.utc)
    with sessions() as db:
        lead = models.Lead(lead_id="recipient-report", phone="+919840000044", status="Fresh Lead",
                           data={"general_communication_consent": True, "consent_source": "telecrm_form",
                                 "consent_timestamp": now.isoformat()})
        db.add(lead)
        db.flush()
        from app.services.consent_service import ConsentService
        ConsentService.sync_explicit_consent_from_payload(db, lead, lead.data)
        db.add(models.CommunicationEvent(
            id=349, lead_id=lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP",
            recipient="919840000044", wamid="wamid.recipient-report",
            delivery_status="HELD_FOR_QUALITY_ASSESSMENT", provider_status="held_for_quality_assessment",
        ))
        lead_id = lead.id
        db.commit()

    params = dict(lead_id=lead_id, event_id=349, wamid="wamid.recipient-report",
                  recorded_by="test-operator", evidence_ref="test-case", observed_at=now)
    with sessions.begin() as db:
        assert record_recipient_confirmation(db, **params) == {
            "status": RECIPIENT_CONFIRMED, "followups_scheduled": 4,
        }
    with sessions.begin() as db:
        assert record_recipient_confirmation(db, **params)["followups_scheduled"] == 0
        event = db.get(models.CommunicationEvent, 349)
        assert event.provider_status == "held_for_quality_assessment"
        assert event.provider_timestamp is None and event.delivered_at is None
        assert db.query(models.AuditLog).filter_by(event_type="WHATSAPP_RECIPIENT_CONFIRMED_DELIVERY").count() == 1

    assert _dispatch_status_update({"id": params["wamid"], "status": "failed"}, "late-failure") is True
    assert _dispatch_status_update({"id": params["wamid"], "status": "delivered"}, "late-meta") is True
    with sessions() as db:
        assert db.get(models.CommunicationEvent, 349).provider_status == "delivered"
        assert db.get(models.CommunicationEvent, 349).provider_timestamp is None
        assert db.get(models.Lead, lead_id).whatsapp_status == "DELIVERED"
        assert db.query(models.LeadFollowupSchedule).count() == 4

@pytest.mark.asyncio
async def test_postgres_campaign_admission_is_channel_specific(postgres_sessions, monkeypatch):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(settings, "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS", [{
        "form_id": "approved-consent-form",
        "authorization_ref": "test-form-v1-disclosure-record",
        "scope": "marketing_whatsapp",
        "authorized_at": now.isoformat(),
        "source": "meta_lead_form_disclosure",
    }])
    scheduler = LeadSyncScheduler()
    scheduler._telecrm_service.fetch_lead_detail = AsyncMock(return_value=None)
    scheduler._telecrm_service.fetch_lead_actions = AsyncMock(return_value=[])
    with patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now",
               new_callable=AsyncMock):
        for index, (form_id, extra) in enumerate([
            ("approved-consent-form", {}),
            ("unrelated-form", {}),
            ("approved-consent-form", {"whatsapp_opted_out": True}),
        ]):
            assert await scheduler._process_lead(NormalisedLead(
                lead_id=f"campaign-lead-{index}", name="Campaign Candidate",
                email=f"candidate{index}@example.com", phone=f"+91984000005{index}",
                status="Fresh Lead", source="Facebook", created_at=now, fb_form_id=form_id,
                raw_payload={"form_id": form_id, **extra},
            ))

    with postgres_sessions() as db:
        assert db.query(models.LeadGroupNotificationQueue).count() == 3
        assert db.query(models.EmailPacingQueue).count() == 3
        jobs = db.query(models.LeadCommunicationQueue).all()
        assert [db.get(models.Lead, job.lead_id).lead_id for job in jobs] == ["campaign-lead-0"]
