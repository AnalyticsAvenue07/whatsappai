"""
Comprehensive verification suite for Analytics Avenue TeleCRM Lead Communication Automation:
- Consent mapping (wa_consent_* aliases, nested consent.<channel>, webhook root consent keys, zero fabrication)
- Existing lead reconciliation, dry-run PII-free reporting, and duplicate-free recovery
- Uncertain timeout handling (SMTP & Meta API timeouts -> UNCERTAIN_TIMEOUT, zero auto-resend)
- Status rules ("payment received", "dropped", "inactive", "closed - no response") & unconditional inbound reply cancellation
- Internal CRM group notifications operational while OUTBOUND_AUTOMATION_ENABLED=False
- Complete sequential new-lead workflow (CRM Testing -> 3m welcome email -> email acceptance -> aa_freshlead_welcome_v1 -> followups)
"""

from __future__ import annotations

import asyncio
import json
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
from app.services.awareness_email_scheduler import AwarenessEmailScheduler
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.followup_arbiter import FollowupArbiter
from app.services.followup_scheduler import FollowupScheduler
from app.services.historical_telecrm_campaign_service import HistoricalTeleCRMCampaignService
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_notification_scheduler import LeadNotificationScheduler
from app.services.message_handler import MessageHandler
from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage
from app.services.outbound_queue import OutboundQueue
from app.services.status_automation_engine import StatusAutomationEngine


@pytest.fixture
def isolated_db(monkeypatch):
    """Isolated in-memory SQLite DB wired into core services."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    for target in (
        "app.database.SessionLocal",
        "app.api.webhooks.SessionLocal",
        "app.services.onboarding_workflow.SessionLocal",
        "app.services.awareness_email_scheduler.SessionLocal",
        "app.services.followup_scheduler.SessionLocal",
        "app.services.status_automation_engine.SessionLocal",
        "app.services.outbound_queue.SessionLocal",
        "app.services.lead_communication_queue.SessionLocal",
        "app.services.lead_notification_scheduler.SessionLocal",
        "app.services.email_pacing_scheduler.SessionLocal",
        "app.services.message_handler.SessionLocal",
        "app.services.consent_service.SessionLocal",
    ):
        try:
            monkeypatch.setattr(target, TestingSessionLocal)
        except AttributeError:
            pass

    db = TestingSessionLocal()
    try:
        yield db, TestingSessionLocal
    finally:
        db.close()
        engine.dispose()


def _create_lead(db, *, idx: int = 1, **overrides) -> models.Lead:
    defaults = dict(
        lead_id=f"TCRM-WF-{idx}-{uuid.uuid4().hex[:6]}",
        name=f"Test Candidate {idx}",
        phone=f"+9198765432{idx:02d}",
        email=f"candidate{idx}.{uuid.uuid4().hex[:4]}@example.com",
        status="Fresh Lead",
        source="Website",
        historical_import=False,
        is_duplicate=False,
        opted_out=False,
        handoff_active=False,
        workflow_stage=WorkflowStage.CRM_RECEIVED.value,
        created_at=datetime.now(tz=timezone.utc),
    )
    defaults.update(overrides)
    lead = models.Lead(**defaults)
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


def _grant_consent(db, lead_id: int, channel: str, *, source: str = "enquiry_form", hours_ago: int = 1):
    ts = datetime.now(tz=timezone.utc) - timedelta(hours=hours_ago)
    rec = models.LeadConsentRecord(
        lead_id=lead_id,
        channel=channel,
        consent_granted=True,
        consent_source=source,
        consent_timestamp=ts,
        evidence_reference=f"proof-{channel}-{lead_id}",
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return rec


def test_consent_mapping_wa_aliases_and_nested_structure(isolated_db):
    db, _ = isolated_db
    ts_str = "2026-12-10T09:15:00+00:00"
    payload = {
        "lead_id": "TCRM-ALIAS-1",
        "name": "Alias Check",
        "phone": "+919811112233",
        "email": "alias.check@example.com",
        "whatsapp_consent": True,
        "wa_consent_source": "website_enquiry_checkbox",
        "wa_consent_timestamp": ts_str,
        "consent": {
            "email": {
                "granted": True,
                "consent_source": "website_enquiry_form",
                "consent_timestamp": ts_str,
                "evidence_reference": "form-sub-991",
            }
        },
    }
    lead = _create_lead(db, idx=10, data=payload)
    wa_res = HistoricalTeleCRMCampaignService.evaluate_channel_consent(
        db, lead, "whatsapp", require_provenance=True
    )
    em_res = HistoricalTeleCRMCampaignService.evaluate_channel_consent(
        db, lead, "email", require_provenance=True
    )
    assert wa_res.granted is True
    assert wa_res.consent_source == "website_enquiry_checkbox"
    assert em_res.granted is True
    assert em_res.consent_source == "website_enquiry_form"
    assert em_res.evidence_ref == "form-sub-991"

    ConsentService.sync_explicit_consent_from_payload(db, lead, payload)
    assert evaluate_lead_consent(db, lead, "whatsapp").allowed is True
    assert evaluate_lead_consent(db, lead, "email").allowed is True

    # Missing source/timestamp must never fabricate consent
    unverified_payload = {"email_consent": True, "whatsapp_consent": True}
    lead_no_proof = _create_lead(db, idx=11, data=unverified_payload)
    ConsentService.sync_explicit_consent_from_payload(db, lead_no_proof, unverified_payload)
    assert evaluate_lead_consent(db, lead_no_proof, "email").allowed is False
    assert evaluate_lead_consent(db, lead_no_proof, "whatsapp").allowed is False


@pytest.mark.asyncio
async def test_webhook_syncs_root_envelope_consent_without_fabrication(isolated_db, monkeypatch):
    db, TestingSessionLocal = isolated_db
    monkeypatch.setattr(settings, "TELECRM_ENABLED", True)
    monkeypatch.setattr(settings, "TELECRM_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "TELECRM_ACCESS_TOKEN", "test-webhook-token")
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)

    db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
    db.commit()

    app = FastAPI()
    app.include_router(webhooks_router)

    def _override_db():
        s = TestingSessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_db

    envelope = {
        "lead_id": "TCRM-WH-CONSENT-1",
        "event_type": "New Lead",
        "lead": {
            "id": "TCRM-WH-CONSENT-1",
            "name": "Webhook Root Lead",
            "phone": "+919822223344",
            "email": "whroot@example.com",
            "status": "Fresh Lead",
        },
        "whatsapp_consent": True,
        "wa_consent_source": "web_popup_v2",
        "wa_consent_timestamp": "2026-12-12T10:00:00+00:00",
        "email_consent": True,
        "email_consent_source": "web_popup_v2",
        "email_consent_timestamp": "2026-12-12T10:00:00+00:00",
    }

    with patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", new_callable=AsyncMock, return_value=True):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/webhooks/telecrm",
                json=envelope,
                headers={"Authorization": "Bearer test-webhook-token"},
            )
        assert resp.status_code == 200

    created = db.query(models.Lead).filter(models.Lead.lead_id == "TCRM-WH-CONSENT-1").first()
    assert created is not None
    assert created.historical_import is False
    assert evaluate_lead_consent(db, created, "email").allowed is True
    assert evaluate_lead_consent(db, created, "whatsapp").allowed is True
    notif_q = db.query(models.LeadGroupNotificationQueue).filter(models.LeadGroupNotificationQueue.lead_id == created.id).first()
    assert notif_q is not None


def test_reconcile_all_existing_leads_and_pii_free_dry_run_report(isolated_db, monkeypatch):
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", False)
    db, _ = isolated_db

    # 1. Eligible lead with accepted welcome email -> recover ONLY welcome WhatsApp (no email resend)
    lead_recover_wa = _create_lead(db, idx=1)
    _grant_consent(db, lead_recover_wa.id, "email")
    _grant_consent(db, lead_recover_wa.id, "whatsapp")
    db.add(
        models.CommunicationEvent(
            lead_id=lead_recover_wa.id,
            channel="email",
            message_type="WELCOME_EMAIL",
            delivery_status="SENT",
            sent_at=datetime.now(tz=timezone.utc),
        )
    )
    db.add(
        models.LeadGroupNotificationQueue(
            lead_id=lead_recover_wa.id,
            crm_lead_id=lead_recover_wa.lead_id,
            correlation_id=f"crm_notif_{lead_recover_wa.id}",
            payload={"group_name": "Crm Testing", "message": "ok"},
            status="SENT",
        )
    )

    # 2. Eligible lead with DELIVERED WA greeting and missing initial followups -> recover followups once
    lead_recover_fu = _create_lead(
        db,
        idx=2,
        welcome_email_sent=True,
        welcome_whatsapp_sent=True,
        greeting_delivered_at=datetime.now(tz=timezone.utc) - timedelta(minutes=10),
    )
    _grant_consent(db, lead_recover_fu.id, "email")
    _grant_consent(db, lead_recover_fu.id, "whatsapp")
    db.add(
        models.CommunicationEvent(
            lead_id=lead_recover_fu.id,
            channel="email",
            message_type="WELCOME_EMAIL",
            delivery_status="SENT",
            sent_at=datetime.now(tz=timezone.utc) - timedelta(minutes=15),
        )
    )
    db.add(
        models.CommunicationEvent(
            lead_id=lead_recover_fu.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            delivery_status="DELIVERED",
            wamid="wamid.delivered.2",
            delivered_at=datetime.now(tz=timezone.utc) - timedelta(minutes=10),
        )
    )

    # 3. Closed lead ("payment received") with stale pending WA + Awareness email followups -> must cancel both
    lead_closed = _create_lead(db, idx=3, status="Payment Received")
    _grant_consent(db, lead_closed.id, "email")
    _grant_consent(db, lead_closed.id, "whatsapp")
    db.add(
        models.LeadFollowupSchedule(
            lead_id=lead_closed.id,
            followup_type="INITIAL_5M",
            scheduled_at=datetime.now(tz=timezone.utc),
            status="PENDING",
            idempotency_key=f"test:closed:{lead_closed.id}:5m",
        )
    )
    db.add(
        models.LeadEmailFollowup(
            lead_id=lead_closed.id,
            stage=1,
            template_name="First Awareness",
            scheduled_at=datetime.now(tz=timezone.utc),
            status="pending",
        )
    )

    # 4. Lead with UNCERTAIN_TIMEOUT email must NOT resend or recover email
    lead_uncertain = _create_lead(db, idx=4)
    _grant_consent(db, lead_uncertain.id, "email")
    _grant_consent(db, lead_uncertain.id, "whatsapp")
    db.add(
        models.CommunicationEvent(
            lead_id=lead_uncertain.id,
            channel="email",
            message_type="WELCOME_EMAIL",
            delivery_status="UNCERTAIN_TIMEOUT",
        )
    )
    db.commit()

    # Read-only dry-run reconciliation must report counts and roll back mutations
    dry_summary = OnboardingWorkflow.reconcile_all_existing_leads(db, dry_run=True, recover_pending=True)
    assert dry_summary["dry_run"] is True
    assert dry_summary["total_leads_inspected"] == 4
    assert dry_summary["recovered"]["welcome_whatsapp"] == 1
    assert dry_summary["recovered"]["initial_followups"] == 1
    assert dry_summary["recovered"]["welcome_email"] == 0
    db.refresh(lead_closed)
    assert lead_closed.workflow_stage == WorkflowStage.CRM_RECEIVED.value

    # PII-free ConsentService dry-run report check
    pii_free_report = ConsentService.evaluate_existing_leads_dry_run(db)
    serialized = json.dumps(pii_free_report)
    assert "candidate1" not in serialized
    assert "+9198765432" not in serialized
    assert "Test Candidate" not in serialized
    assert pii_free_report["email"]["reasons"]["welcome_email_already_sent"] >= 2
    assert pii_free_report["email"]["reasons"]["uncertain_timeout_requires_reconciliation"] >= 1
    assert pii_free_report["whatsapp"]["reasons"]["closed_or_handoff"] >= 1

    # Apply reconciliation -> idempotent even if executed twice
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    apply_summary = OnboardingWorkflow.reconcile_all_existing_leads(db, dry_run=False, recover_pending=True)
    assert apply_summary["dry_run"] is False
    assert apply_summary["recovered"]["welcome_whatsapp"] == 1
    assert apply_summary["recovered"]["initial_followups"] == 1

    db.refresh(lead_recover_wa)
    db.refresh(lead_recover_fu)
    db.refresh(lead_closed)
    assert lead_recover_wa.workflow_stage == WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value
    assert lead_recover_fu.workflow_stage == WorkflowStage.FOLLOWUP_ACTIVE.value
    assert lead_closed.workflow_stage == WorkflowStage.COMPLETED.value

    # Verify closed lead followups were cancelled
    closed_fu = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead_closed.id).first()
    closed_ef = db.query(models.LeadEmailFollowup).filter(models.LeadEmailFollowup.lead_id == lead_closed.id).first()
    assert closed_fu.status == "CANCELLED"
    assert closed_ef.status == "cancelled"

    # Re-running apply produces zero duplicate recoveries
    second_apply = OnboardingWorkflow.reconcile_all_existing_leads(db, dry_run=False, recover_pending=True)
    assert second_apply["recovered"]["welcome_email"] == 0
    assert second_apply["recovered"]["welcome_whatsapp"] == 0
    assert second_apply["recovered"]["initial_followups"] == 0


@pytest.mark.asyncio
async def test_timeouts_marked_uncertain_without_auto_resend(isolated_db, monkeypatch):
    db, _ = isolated_db
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "test-secret")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "team@example.com")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")

    # 1. Awareness email SMTP timeout -> single attempt, marked 'uncertain_timeout', never retried
    lead_aw = _create_lead(db, idx=20, workflow_stage=WorkflowStage.FOLLOWUP_ACTIVE.value)
    _grant_consent(db, lead_aw.id, "email")
    aw_row = models.LeadEmailFollowup(
        lead_id=lead_aw.id,
        stage=0,
        template_name="First Awareness",
        scheduled_at=datetime.now(tz=timezone.utc) - timedelta(minutes=1),
        status="pending",
    )
    db.add(aw_row)
    db.commit()
    db.refresh(aw_row)

    with patch("aiosmtplib.send", new_callable=AsyncMock, side_effect=asyncio.TimeoutError("SMTP read timeout")) as mock_smtp:
        ok = await AwarenessEmailScheduler()._process_followup(aw_row)
    assert ok is False
    assert mock_smtp.call_count == 1  # No retry after uncertain timeout
    db.refresh(aw_row)
    assert aw_row.status == "uncertain_timeout"

    # 2. OutboundQueue Meta WhatsApp timeout -> marks UNCERTAIN_TIMEOUT in 1 attempt, no retry
    lead_oq = _create_lead(db, idx=21)
    sched_oq = models.LeadFollowupSchedule(
        lead_id=lead_oq.id,
        followup_type="INITIAL_5M",
        scheduled_at=datetime.now(tz=timezone.utc),
        status="PROCESSING",
        idempotency_key=f"test:oq:{lead_oq.id}:5m",
    )
    db.add(sched_oq)
    ev_oq = models.CommunicationEvent(
        lead_id=lead_oq.id,
        channel="whatsapp",
        message_type="FOLLOW_UP",
        delivery_status="QUEUED",
    )
    db.add(ev_oq)
    db.commit()
    db.refresh(sched_oq)
    db.refresh(ev_oq)

    _grant_consent(db, lead_oq.id, "whatsapp")
    oq = OutboundQueue()
    with patch.object(oq, "_send_whatsapp", new_callable=AsyncMock, side_effect=httpx.ReadTimeout("Meta API timeout")) as mock_wa, \
         patch("app.services.outbound_policy.OutboundPolicyManager.validate_and_log_outbound", return_value=(True, "ok")):
        await oq.run_task_with_retry(
            "whatsapp",
            {"lead_id": lead_oq.id, "phone": lead_oq.phone, "event_id": ev_oq.id, "schedule_id": sched_oq.id, "message": "Hi"},
            "req-to-1",
            "task-to-1",
            5,
        )
    assert mock_wa.call_count == 1
    db.refresh(sched_oq)
    db.refresh(ev_oq)
    assert sched_oq.status == "UNCERTAIN_TIMEOUT"
    assert ev_oq.delivery_status == "UNCERTAIN_TIMEOUT"

    # 3. FollowupScheduler status email timeout -> marks LeadFollowupSchedule UNCERTAIN_TIMEOUT
    from app.services.status_automation_engine import STATUS_AUTOMATION_RULES
    norm_key, real_rule = next(iter(STATUS_AUTOMATION_RULES.items()))
    lead_st = _create_lead(db, idx=22, status=real_rule.display_name)
    _grant_consent(db, lead_st.id, "email")
    st_sched = models.LeadFollowupSchedule(
        lead_id=lead_st.id,
        followup_type=f"STATUS_EMAIL_FOLLOWUP|{norm_key}|day_1",
        scheduled_at=datetime.now(tz=timezone.utc),
        status="PROCESSING",
        idempotency_key=f"test:st:{lead_st.id}:day1",
    )
    db.add(st_sched)
    se_ev = models.CommunicationEvent(
        lead_id=lead_st.id,
        channel="email",
        message_type="STATUS_EMAIL",
        delivery_status="QUEUED",
    )
    db.add(se_ev)
    db.commit()
    db.refresh(st_sched)
    db.refresh(se_ev)

    fs = FollowupScheduler()
    with patch("app.services.email_service.EmailService._send_with_retry", new_callable=AsyncMock) as mock_email_retry:
        async def _timeout_side_effect(*args, **kwargs):
            kwargs["outcome_out"].update({"status": "uncertain_timeout", "reason": "SMTP timeout", "is_timeout": True})
            return False
        mock_email_retry.side_effect = _timeout_side_effect
        await fs._dispatch_status_email_followup(db, st_sched, lead_st, "req-fs-to")
    db.refresh(st_sched)
    assert st_sched.status == "UNCERTAIN_TIMEOUT"

    # 4. StatusAutomationEngine status email timeout -> marks CommunicationEvent UNCERTAIN_TIMEOUT
    with patch("app.services.email_service.EmailService._send_with_retry", new_callable=AsyncMock) as mock_se_retry:
        async def _se_timeout(*args, **kwargs):
            kwargs["outcome_out"].update({"status": "uncertain_timeout", "reason": "SMTP read timeout", "is_timeout": True})
            return False
        mock_se_retry.side_effect = _se_timeout
        await StatusAutomationEngine._async_send_status_email(
            lead_id=lead_st.id,
            status_key=norm_key,
            rule=real_rule,
            comm_event_id=se_ev.id,
        )
    db.refresh(se_ev)
    assert se_ev.delivery_status == "UNCERTAIN_TIMEOUT"


@pytest.mark.asyncio
async def test_closed_statuses_and_unconditional_reply_stop_all_followups(isolated_db, monkeypatch):
    db, _ = isolated_db
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)

    # Closed status arbiter enforcement
    for closed_status in ("Payment Received", "Dropped", "Inactive", "Closed - No Response"):
        lead_c = _create_lead(db, idx=30, status=closed_status)
        _grant_consent(db, lead_c.id, "email")
        _grant_consent(db, lead_c.id, "whatsapp")
        dec = FollowupArbiter.evaluate(db, lead_c.id, "INITIAL_5M")
        assert dec.allowed is False
        assert dec.status == "CANCEL"

    # Unconditional inbound reply cancellation regardless of lead.conversation_state
    lead_reply = _create_lead(
        db,
        idx=31,
        awaiting_response=False,
        conversation_state="CUSTOM_NON_STANDARD_STATE",
        workflow_stage=WorkflowStage.FOLLOWUP_ACTIVE.value,
    )
    fu = models.LeadFollowupSchedule(
        lead_id=lead_reply.id,
        followup_type="INITIAL_30M",
        scheduled_at=datetime.now(tz=timezone.utc) + timedelta(minutes=20),
        status="PENDING",
        idempotency_key=f"test:reply:{lead_reply.id}:30m",
    )
    ef = models.LeadEmailFollowup(
        lead_id=lead_reply.id,
        stage=2,
        template_name="AW Follow up 2",
        scheduled_at=datetime.now(tz=timezone.utc) + timedelta(days=1),
        status="pending",
    )
    db.add(fu)
    db.add(ef)
    db.commit()

    with patch("app.services.ai_gateway.AIGateway.process_message", new_callable=AsyncMock, return_value=None), \
         patch.object(MessageHandler, "_notify_conversation_started", new_callable=AsyncMock):
        await MessageHandler.process_incoming_message(
            from_number=lead_reply.phone,
            phone=lead_reply.phone,
            message="Hi, please share the syllabus",
            message_id="wamid.inbound.test.31",
        )

    db.refresh(fu)
    db.refresh(ef)
    db.refresh(lead_reply)
    assert fu.status == "CANCELLED"
    assert ef.status == "skipped_replied"
    assert lead_reply.workflow_stage == WorkflowStage.COMPLETED.value


@pytest.mark.asyncio
async def test_internal_crm_notifications_work_while_global_outbound_disabled(isolated_db, monkeypatch):
    db, _ = isolated_db
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
    monkeypatch.setattr(settings, "CRM_NEW_LEAD_GROUP", "Crm Testing")

    lead = _create_lead(db, idx=40)
    queue_item = models.LeadGroupNotificationQueue(
        lead_id=lead.id,
        crm_lead_id=lead.lead_id,
        correlation_id=f"crm_notif_{lead.id}",
        payload={"group_name": "Crm Testing", "message": f"New Lead: {lead.lead_id}"},
        status="PENDING",
    )
    db.add(queue_item)
    db.commit()

    mock_baileys = MagicMock()
    mock_baileys.send_group_notification = AsyncMock(
        return_value=MagicMock(success=True, message_id="msg-crm-40", error_message=None)
    )

    with patch("app.services.baileys_client.get_baileys_client", return_value=mock_baileys):
        delivered = await LeadNotificationScheduler().dispatch_for_lead_now(lead.id)

    assert delivered is True
    assert mock_baileys.send_group_notification.called
    called_args = mock_baileys.send_group_notification.call_args
    assert "Crm Testing" in str(called_args)
    db.refresh(lead)
    assert lead.notification_sent is True


def test_complete_new_lead_sequential_workflow_stages(isolated_db, monkeypatch):
    db, _ = isolated_db
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", False)
    lead = _create_lead(db, idx=50)
    _grant_consent(db, lead.id, "email")
    _grant_consent(db, lead.id, "whatsapp")

    # 1. Start workflow on ingestion (3-minute welcome email scheduled)
    start_res = OnboardingWorkflow.start_lead_onboarding(db, lead)
    assert start_res["email_scheduled"] is True
    db.refresh(lead)
    assert lead.workflow_stage in (
        WorkflowStage.INTERNAL_NOTIFICATION_PENDING.value,
        WorkflowStage.WELCOME_EMAIL_SCHEDULED.value,
    )

    # WhatsApp queue is blocked until welcome email is accepted
    blocked, _ = OnboardingWorkflow._is_email_stage_blocking_whatsapp(db, lead)
    assert blocked is True

    # 2. Internal CRM notification dispatched -> reconciles to WELCOME_EMAIL_SCHEDULED
    OnboardingWorkflow.on_internal_notification_sent(db, lead)
    db.refresh(lead)
    assert lead.notification_sent is True
    assert lead.workflow_stage == WorkflowStage.WELCOME_EMAIL_SCHEDULED.value

    # 3. Email accepted -> schedules aa_freshlead_welcome_v1 in LeadCommunicationQueue
    lead.welcome_email_sent = True
    db.commit()
    OnboardingWorkflow.on_welcome_email_accepted(db, lead.id)
    db.refresh(lead)
    assert lead.welcome_email_sent is True
    assert lead.workflow_stage == WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value
    cq = db.query(models.LeadCommunicationQueue).filter(models.LeadCommunicationQueue.lead_id == lead.id).first()
    assert cq is not None
    assert cq.task_category == "GREETING"
    wa_ev = (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.lead_id == lead.id,
            models.CommunicationEvent.channel == "whatsapp",
            models.CommunicationEvent.message_type == "WELCOME_WHATSAPP",
        )
        .first()
    )
    assert wa_ev is not None
    assert wa_ev.template_name == settings.META_GREETING_TEMPLATE_NAME

    # 4. WhatsApp accepted by Meta Cloud API -> WELCOME_WHATSAPP_SENT
    OnboardingWorkflow.on_welcome_whatsapp_accepted(
        db, lead, wamid="wamid.fresh.50"
    )
    db.commit()
    db.refresh(lead)
    assert lead.workflow_stage == WorkflowStage.WELCOME_WHATSAPP_SENT.value

    # 5. Schedule initial followups on DELIVERED webhook & transition to FOLLOWUP_ACTIVE
    delivered_at = datetime.now(tz=timezone.utc)
    FollowupScheduler.schedule_initial_followups(
        db,
        lead.id,
        greeting_sent_at=delivered_at,
        request_id="test-seq-50",
    )
    OnboardingWorkflow.on_welcome_whatsapp_delivered(db, lead, wamid="wamid.fresh.50")
    db.commit()
    db.refresh(lead)
    assert lead.workflow_stage == WorkflowStage.FOLLOWUP_ACTIVE.value
    fu_types = {
        row.followup_type
        for row in db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).all()
    }
    assert {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}.issubset(fu_types)
