"""
Regression Suite — Onboarding Workflow Reconciliation & Conversation Protection.

Uses only synthetic test leads, in-memory SQLite, and mocked SMTP / Meta / Baileys
providers. Zero real messages are sent and production records/settings are untouched.

Covers all required scenarios:
  1. Existing delivered email with workflow stage CRM_RECEIVED.
  2. Lead with incoming WhatsApp replies.
  3. Lead with valid email consent but revoked WhatsApp consent.
  4. Lead with both channel consents (sequential ingestion -> internal notif -> +3m email -> WA -> follow-ups).
  5. Email failure preventing WhatsApp scheduling.
  6. Successful email acceptance allowing WhatsApp scheduling.
  7. Duplicate webhook delivery (delivered/sent/read idempotency & monotonicity).
  8. Worker restart during email processing (paused/interrupted & ambiguous SMTP timeout reconciliation).
  9. Lead closed or opted out before sending.
 10. Existing delivered messages never being resent or falsely downgraded/contradictorily advanced.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.api.whatsapp_cloud import _dispatch_status_update
from app.config import settings
from app.database import Base
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.followup_arbiter import FollowupArbiter
from app.services.followup_scheduler import FollowupScheduler
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_notification_scheduler import LeadNotificationScheduler
from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage


TEST_DATABASE_URL = "sqlite:///:memory:"
test_engine = create_engine(
    TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """Fresh SQLite schema and patched SessionLocal/settings per test."""
    Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)

    for target in (
        "app.database.SessionLocal",
        "app.api.webhooks.SessionLocal",
        "app.services.lead_notification_scheduler.SessionLocal",
        "app.services.email_pacing_scheduler.SessionLocal",
        "app.services.lead_communication_queue.SessionLocal",
        "app.services.lead_sync_scheduler.SessionLocal",
        "app.services.outbound_queue.SessionLocal",
        "app.services.email_service.SessionLocal",
        "app.services.followup_scheduler.SessionLocal",
        "app.services.followup_arbiter.SessionLocal",
        "app.services.canonical_lead_resolver.SessionLocal",
        "app.services.whatsapp_client.SessionLocal",
    ):
        try:
            monkeypatch.setattr(target, TestingSessionLocal)
        except Exception:
            pass

    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", False)
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.test.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "mailer@test.local")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "CRM_TESTING_GROUP_NAME", "Crm Testing")

    db = TestingSessionLocal()
    try:
        db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
        db.commit()
    finally:
        db.close()

    yield

    Base.metadata.drop_all(bind=test_engine)


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


def _create_lead(
    db,
    *,
    ext_id: str,
    name: str = "Test Candidate",
    phone: str = "919999888777",
    email: str = "candidate@example.com",
    status: str = "Fresh Lead",
    workflow_stage: str = WorkflowStage.CRM_RECEIVED.value,
    historical: bool = False,
    opted_out: bool = False,
    marketing_opted_out: bool = False,
    handoff_active: bool = False,
    created_at: datetime | None = None,
) -> models.Lead:
    now = created_at or datetime.now(tz=timezone.utc)
    lead = models.Lead(
        lead_id=ext_id,
        name=name,
        phone=phone,
        email=email,
        status=status,
        workflow_stage=workflow_stage,
        source="TeleCRM",
        data={"fields": {"consultant_name": "Priya Nair"}},
        historical_import=historical,
        communication_pending=not historical,
        opted_out=opted_out,
        marketing_opted_out=marketing_opted_out,
        handoff_active=handoff_active,
        created_at=now,
        first_seen_at=now,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


def _grant_consent(
    db,
    lead_id: int,
    channel: str,
    *,
    granted: bool = True,
    source: str = "telecrm_form",
    ts: datetime | None = None,
    revoked_at: datetime | None = None,
) -> models.LeadConsentRecord:
    rec = models.LeadConsentRecord(
        lead_id=lead_id,
        channel=channel,
        consent_granted=granted,
        consent_source=source,
        consent_timestamp=ts if ts is not None else datetime.now(tz=timezone.utc),
        revoked_at=revoked_at,
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return rec


# ── 1. Existing delivered email with workflow stage CRM_RECEIVED ─────────────

@pytest.mark.asyncio
async def test_01_reconcile_delivered_welcome_email_from_crm_received(db):
    now = datetime.now(tz=timezone.utc)
    lead = _create_lead(db, ext_id="rec_em_delivered", workflow_stage=WorkflowStage.CRM_RECEIVED.value)
    _grant_consent(db, lead.id, "email")
    _grant_consent(db, lead.id, "whatsapp")

    # Simulate production DB state: WELCOME_EMAIL event is DELIVERED while lead flags lagged in CRM_RECEIVED
    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="email",
        message_type="WELCOME_EMAIL",
        recipient=lead.email,
        subject="Welcome",
        message="Welcome body",
        delivery_status="DELIVERED",
        email_status="DELIVERED",
        sent_at=now - timedelta(minutes=10),
        delivered_at=now - timedelta(minutes=9),
        wamid="<msg-delivered-1@test.local>",
    )
    db.add(ev)
    db.commit()

    # Run safe reconciliation
    res = OnboardingWorkflow.reconcile_lead_workflow_state(db, lead, commit=True, request_id="req_rec_1")
    db.refresh(lead)
    db.refresh(ev)

    assert res["changed"] is True
    assert lead.welcome_email_sent is True
    assert lead.email_status == "DELIVERED"
    assert lead.workflow_stage == WorkflowStage.WELCOME_EMAIL_SENT.value
    # Never advance to WELCOME_WHATSAPP_SENT or FOLLOWUP_ACTIVE without WhatsApp evidence
    assert ev.delivery_status == "DELIVERED"
    assert lead.greeting_delivered_at is None
    assert lead.welcome_whatsapp_sent is False

    # If a stale EmailPacingQueue item existed or on_internal_notification_sent runs, never resend email
    ep_item = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="req_rec_1_stale",
        status="PROCESSING",
        scheduled_send_at=now - timedelta(minutes=1),
        attempts=1,
    )
    db.add(ep_item)
    db.commit()

    scheduler = EmailPacingScheduler()
    with patch("app.services.email_pacing_scheduler._email_service") as mock_email_svc:
        mock_email_svc.send_welcome_email = AsyncMock(return_value=True)
        await scheduler._process_email_task(ep_item)
        mock_email_svc.send_welcome_email.assert_not_called()

    db.refresh(ev)
    db.refresh(lead)
    assert ev.delivery_status == "DELIVERED"
    assert lead.email_status == "DELIVERED"


# ── 2. Lead with incoming WhatsApp replies ───────────────────────────────────

@pytest.mark.asyncio
async def test_02_incoming_whatsapp_reply_blocks_welcome_and_followups(db, monkeypatch):
    now = datetime.now(tz=timezone.utc)
    lead = _create_lead(
        db,
        ext_id="wa_reply_lead",
        created_at=now - timedelta(minutes=10),
        workflow_stage=WorkflowStage.WELCOME_EMAIL_SENT.value,
    )
    lead.welcome_email_sent = True
    lead.email_status = "DELIVERED"
    db.commit()

    _grant_consent(db, lead.id, "email")
    _grant_consent(db, lead.id, "whatsapp")

    # Lead sent an inbound reply after CRM ingestion
    conv = models.Conversation(
        lead_id=lead.id,
        direction="incoming",
        message="Hi, I want fee details please",
        timestamp=now - timedelta(minutes=2),
        whatsapp_message_id="wamid.inbound.001",
    )
    db.add(conv)
    db.commit()

    # 2a. schedule_welcome_whatsapp_for_lead refuses to schedule
    wa_res = OnboardingWorkflow.schedule_welcome_whatsapp_for_lead(
        db, lead, request_id="req_reply_1", trigger_source="welcome_email_accepted"
    )
    assert wa_res["scheduled"] is False
    assert "replied" in wa_res["reason"] or "incoming" in wa_res["reason"]
    assert db.query(models.LeadCommunicationQueue).filter(models.LeadCommunicationQueue.lead_id == lead.id).count() == 0

    # 2b. Even if a queued greeting task already existed before reply arrived, queue worker suppresses & does NOT call Meta
    q_item = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        task_category="GREETING",
        status="PROCESSING",
        attempts=1,
    )
    db.add(q_item)
    db.commit()

    queue_svc = LeadCommunicationQueueService()
    mock_wa = MagicMock()
    mock_wa.send_template = AsyncMock()
    mock_wa.send_message = AsyncMock()
    monkeypatch.setattr("app.services.lead_communication_queue.get_whatsapp_client", lambda: mock_wa)

    ok = await queue_svc._process_queue_item(q_item)
    assert ok is True
    mock_wa.send_template.assert_not_called()
    mock_wa.send_message.assert_not_called()

    db.refresh(q_item)
    db.refresh(lead)
    assert q_item.status == "COMPLETED"
    assert lead.welcome_whatsapp_sent is False

    # 2c. FollowupScheduler & FollowupArbiter prevent INITIAL_* followups
    fu_cnt = FollowupScheduler.schedule_initial_followups(db, lead.id, now, "req_reply_fu")
    assert fu_cnt == 0
    decision = FollowupArbiter.evaluate(db, lead.id, "INITIAL_5M")
    assert decision.allowed is False
    assert decision.status == "CANCEL"


# ── 3. Valid email consent but revoked WhatsApp consent ──────────────────────

@pytest.mark.asyncio
async def test_03_valid_email_consent_with_revoked_whatsapp_consent(db, monkeypatch):
    now = datetime.now(tz=timezone.utc)
    lead = _create_lead(db, ext_id="email_ok_wa_revoked", created_at=now - timedelta(minutes=5))
    _grant_consent(db, lead.id, "email")
    # Granted earlier, then revoked before onboarding execution
    _grant_consent(
        db,
        lead.id,
        "whatsapp",
        granted=True,
        ts=now - timedelta(days=1),
        revoked_at=now - timedelta(minutes=1),
    )

    with patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.enqueue_notification_in_tx", return_value=SimpleNamespace(id=1)):
        start_res = OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_revoked_wa")

    assert start_res["email_scheduled"] is True
    assert start_res["whatsapp_scheduled"] is False

    ep_item = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead.id).first()
    assert ep_item is not None

    scheduler = EmailPacingScheduler()
    mock_wa = MagicMock()
    mock_wa.send_template = AsyncMock()
    monkeypatch.setattr("app.services.lead_communication_queue.get_whatsapp_client", lambda: mock_wa)

    with patch("app.services.email_pacing_scheduler._email_service") as mock_email_svc:
        mock_email_svc.send_welcome_email = AsyncMock(return_value=True)
        mock_email_svc.get_last_outcome = MagicMock(return_value={"status": "accepted", "message_id": "<smtp-ok-3@test.local>"})
        sent_ok = await scheduler._process_email_task(ep_item)
        assert sent_ok is True
        mock_email_svc.send_welcome_email.assert_awaited_once()

    db.refresh(lead)
    assert lead.welcome_email_sent is True
    assert lead.email_status == "SENT"  # Never prematurely DELIVERED on SMTP acceptance
    assert lead.welcome_whatsapp_sent is False
    assert lead.whatsapp_status in ("OPTED_OUT", "SUPPRESSED")
    assert db.query(models.LeadCommunicationQueue).filter(models.LeadCommunicationQueue.lead_id == lead.id).count() == 0
    mock_wa.send_template.assert_not_called()


# ── 4. Both channel consents: full sequential onboarding ─────────────────────

@pytest.mark.asyncio
async def test_04_sequential_onboarding_with_both_consents(db, monkeypatch):
    now = datetime.now(tz=timezone.utc)
    lead = _create_lead(db, ext_id="both_consents", created_at=now)
    _grant_consent(db, lead.id, "email")
    _grant_consent(db, lead.id, "whatsapp")

    # Step 1-3: Ingestion schedules internal CRM notification + 3-minute welcome email (NOT WA yet)
    start_res = OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_seq_4")
    assert start_res["email_scheduled"] is True
    assert start_res["whatsapp_scheduled"] is False
    assert db.query(models.LeadCommunicationQueue).filter(models.LeadCommunicationQueue.lead_id == lead.id).count() == 0

    ep_item = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead.id).first()
    assert ep_item is not None
    delay_secs = (ep_item.scheduled_send_at - lead.created_at).total_seconds()
    assert 170 <= delay_secs <= 190

    # Step 2b: Internal CRM group notification to Crm Testing accepted
    notif_sched = LeadNotificationScheduler()
    notif_item = db.query(models.LeadGroupNotificationQueue).filter(models.LeadGroupNotificationQueue.lead_id == lead.id).first()
    assert notif_item is not None
    mock_baileys = MagicMock()
    mock_baileys.send_group_notification = AsyncMock(
        return_value=SimpleNamespace(success=True, message_id="baileys-grp-4", error_message=None)
    )
    monkeypatch.setattr("app.services.baileys_client.get_baileys_client", lambda: mock_baileys)
    notif_ok = await notif_sched._dispatch_queue_item(notif_item.id)
    assert notif_ok is True
    mock_baileys.send_group_notification.assert_awaited_once()
    assert mock_baileys.send_group_notification.call_args.kwargs.get("group_name") == "Crm Testing"

    # Step 3b: Email accepted by SMTP -> unlocks WhatsApp welcome
    scheduler = EmailPacingScheduler()
    with patch("app.services.email_pacing_scheduler._email_service") as mock_email_svc:
        mock_email_svc.send_welcome_email = AsyncMock(return_value=True)
        mock_email_svc.get_last_outcome = MagicMock(return_value={"status": "accepted", "message_id": "<smtp-4@test.local>"})
        assert await scheduler._process_email_task(ep_item) is True

    db.refresh(lead)
    assert lead.welcome_email_sent is True
    assert lead.email_status == "SENT"
    wa_item = db.query(models.LeadCommunicationQueue).filter(models.LeadCommunicationQueue.lead_id == lead.id).first()
    assert wa_item is not None
    assert lead.workflow_stage == WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value

    # Step 4: Meta Cloud API accepts MARKETING template -> WELCOME_WHATSAPP_SENT
    queue_svc = LeadCommunicationQueueService()
    mock_wa = MagicMock()
    mock_wa.send_template = AsyncMock(return_value={"status": "accepted", "wamid": "wamid.seq.004"})
    monkeypatch.setattr("app.services.lead_communication_queue.get_whatsapp_client", lambda: mock_wa)

    assert await queue_svc._process_queue_item(wa_item) is True
    db.refresh(lead)
    assert lead.welcome_whatsapp_sent is True
    assert lead.whatsapp_status == "SENT"
    assert lead.greeting_delivered_at is None
    assert lead.workflow_stage == WorkflowStage.WELCOME_WHATSAPP_SENT.value


# ── 5 & 6. Email failure blocks WA; email acceptance allows WA ───────────────

@pytest.mark.asyncio
async def test_05_email_failure_blocks_whatsapp_and_06_success_allows(db, monkeypatch):
    now = datetime.now(tz=timezone.utc)
    lead_fail = _create_lead(db, ext_id="email_fail_blocks_wa", email="bounce@example.com", created_at=now - timedelta(minutes=5))
    _grant_consent(db, lead_fail.id, "email")
    _grant_consent(db, lead_fail.id, "whatsapp")

    OnboardingWorkflow.start_lead_onboarding(db, lead_fail, request_id="req_fail_5")
    ep_item = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead_fail.id).first()

    scheduler = EmailPacingScheduler()
    with patch("app.services.email_pacing_scheduler._email_service") as mock_email_svc:
        mock_email_svc.send_welcome_email = AsyncMock(return_value=False)
        mock_email_svc.get_last_outcome = MagicMock(
            return_value={"status": "failed", "is_permanent": True, "reason": "550 5.1.1 User unknown"}
        )
        ok = await scheduler._process_email_task(ep_item)
        assert ok is False

    db.expire_all()
    db.refresh(lead_fail)
    assert lead_fail.email_status == "FAILED"
    assert db.query(models.LeadCommunicationQueue).filter(models.LeadCommunicationQueue.lead_id == lead_fail.id).count() == 0

    wa_res = OnboardingWorkflow.schedule_welcome_whatsapp_for_lead(db, lead_fail, request_id="req_fail_5_wa")
    assert wa_res["scheduled"] is False
    assert "failed" in wa_res["reason"]

    # Scenario 6: fresh lead where email succeeds -> allows WA scheduling
    lead_ok = _create_lead(db, ext_id="email_ok_allows_wa", email="good@example.com", phone="919999888666", created_at=now - timedelta(minutes=5))
    _grant_consent(db, lead_ok.id, "email")
    _grant_consent(db, lead_ok.id, "whatsapp")
    OnboardingWorkflow.start_lead_onboarding(db, lead_ok, request_id="req_ok_6")
    ep_ok = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead_ok.id).first()

    with patch("app.services.email_pacing_scheduler._email_service") as mock_email_svc:
        mock_email_svc.send_welcome_email = AsyncMock(return_value=True)
        mock_email_svc.get_last_outcome = MagicMock(return_value={"status": "accepted", "message_id": "<smtp-6@test.local>"})
        assert await scheduler._process_email_task(ep_ok) is True

    wa_q = db.query(models.LeadCommunicationQueue).filter(models.LeadCommunicationQueue.lead_id == lead_ok.id).first()
    assert wa_q is not None


# ── 7. Duplicate webhook delivery idempotency & monotonicity ────────────────

def test_07_duplicate_webhook_delivery_is_idempotent_and_monotonic(db):
    now = datetime.now(tz=timezone.utc)
    lead = _create_lead(
        db,
        ext_id="dup_webhook_lead",
        workflow_stage=WorkflowStage.WELCOME_WHATSAPP_SENT.value,
    )
    lead.welcome_email_sent = True
    lead.email_status = "DELIVERED"
    lead.welcome_whatsapp_sent = True
    lead.whatsapp_status = "SENT"
    db.commit()
    _grant_consent(db, lead.id, "whatsapp")

    wamid = "wamid.dup.007"
    wa_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        message="Welcome template",
        delivery_status="SENT",
        whatsapp_status="SENT",
        wamid=wamid,
        sent_at=now - timedelta(seconds=30),
    )
    db.add(wa_ev)
    db.commit()

    ts_delivered = str(int(now.timestamp()))
    ts_earlier = str(int((now - timedelta(seconds=10)).timestamp()))

    # First delivered webhook schedules followups once
    _dispatch_status_update({"id": wamid, "status": "delivered", "timestamp": ts_delivered, "recipient_id": lead.phone}, "wh_1")
    db.expire_all()
    db.refresh(wa_ev)
    db.refresh(lead)
    assert wa_ev.delivery_status == "DELIVERED"
    assert lead.whatsapp_status == "DELIVERED"
    assert lead.workflow_stage == WorkflowStage.FOLLOWUP_ACTIVE.value
    first_fu_count = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).count()
    assert first_fu_count > 0

    # Duplicate delivered webhook must NOT duplicate followups or call schedule_initial_followups again
    with patch("app.services.followup_scheduler.FollowupScheduler.schedule_initial_followups") as mock_sched_fu:
        _dispatch_status_update({"id": wamid, "status": "delivered", "timestamp": ts_delivered, "recipient_id": lead.phone}, "wh_2")
        mock_sched_fu.assert_not_called()

    # Stale out-of-order "sent" webhook must NOT downgrade DELIVERED -> SENT
    _dispatch_status_update({"id": wamid, "status": "sent", "timestamp": ts_earlier, "recipient_id": lead.phone}, "wh_3")
    db.expire_all()
    db.refresh(wa_ev)
    db.refresh(lead)
    assert wa_ev.delivery_status == "DELIVERED"
    assert lead.whatsapp_status == "DELIVERED"

    # Read webhook advances DELIVERED -> READ cleanly without re-scheduling initial followups
    with patch("app.services.followup_scheduler.FollowupScheduler.schedule_initial_followups") as mock_sched_fu:
        _dispatch_status_update({"id": wamid, "status": "read", "timestamp": ts_delivered, "recipient_id": lead.phone}, "wh_4")
        mock_sched_fu.assert_not_called()
    db.expire_all()
    db.refresh(wa_ev)
    db.refresh(lead)
    assert wa_ev.delivery_status == "READ"
    assert lead.whatsapp_status == "READ"


# ── 8. Worker restart during email processing & ambiguous timeout handling ───

@pytest.mark.asyncio
async def test_08_worker_restart_recovery_and_ambiguous_timeout_protection(db):
    now = datetime.now(tz=timezone.utc)

    # 8a. Worker crashed while PROCESSING BEFORE SMTP accepted -> safe recovery & single send
    lead_a = _create_lead(db, ext_id="restart_pre_smtp", email="pre_smtp@example.com", created_at=now - timedelta(minutes=10))
    _grant_consent(db, lead_a.id, "email")
    ep_a = models.EmailPacingQueue(
        lead_id=lead_a.id,
        correlation_id="req_restart_a",
        status="PROCESSING",
        worker_id="crashed-worker-1",
        scheduled_send_at=now - timedelta(minutes=5),
        attempts=1,
    )
    db.add(ep_a)
    db.commit()

    recovered_count = crud.recover_in_flight_email_tasks(db)
    assert recovered_count >= 1
    db.refresh(ep_a)
    assert ep_a.status == "SCHEDULED"
    assert ep_a.worker_id is None

    scheduler = EmailPacingScheduler()
    with patch("app.services.email_pacing_scheduler._email_service") as mock_email_svc_a:
        mock_email_svc_a.send_welcome_email = AsyncMock(return_value=True)
        mock_email_svc_a.get_last_outcome = MagicMock(
            return_value={"status": "accepted", "message_id": "<recovered-a@test.local>"}
        )
        assert await scheduler._process_email_task(ep_a) is True
        mock_email_svc_a.send_welcome_email.assert_awaited_once()
    db.refresh(ep_a)
    assert ep_a.status == "COMPLETED"

    # 8b. Worker crashed AFTER SMTP wrote SENT CommunicationEvent -> recovery must NOT resend
    lead_b = _create_lead(db, ext_id="restart_post_smtp", email="post_smtp@example.com", phone="919999888555", created_at=now - timedelta(minutes=10))
    _grant_consent(db, lead_b.id, "email")
    ev_b = models.CommunicationEvent(
        lead_id=lead_b.id,
        channel="email",
        message_type="WELCOME_EMAIL",
        recipient=lead_b.email,
        subject="Welcome",
        message="Body",
        delivery_status="SENT",
        email_status="SENT",
        sent_at=now - timedelta(minutes=2),
        wamid="<already-accepted@test.local>",
    )
    ep_b = models.EmailPacingQueue(
        lead_id=lead_b.id,
        correlation_id="req_restart_b",
        status="PROCESSING",
        worker_id="crashed-worker-2",
        scheduled_send_at=now - timedelta(minutes=5),
        attempts=1,
    )
    db.add_all([ev_b, ep_b])
    db.commit()

    crud.recover_in_flight_email_tasks(db)
    db.refresh(ep_b)
    with patch("app.services.email_pacing_scheduler._email_service") as mock_email_svc:
        mock_email_svc.send_welcome_email = AsyncMock(return_value=True)
        await scheduler._process_email_task(ep_b)
        mock_email_svc.send_welcome_email.assert_not_called()
    db.refresh(ep_b)
    assert ep_b.status == "COMPLETED"

    # 8c. Ambiguous SMTP timeout (uncertain_timeout) must NOT blind-retry or allow WhatsApp
    lead_c = _create_lead(db, ext_id="smtp_uncertain_timeout", email="timeout@example.com", phone="919999888444", created_at=now - timedelta(minutes=10))
    _grant_consent(db, lead_c.id, "email")
    _grant_consent(db, lead_c.id, "whatsapp")
    ep_c = models.EmailPacingQueue(
        lead_id=lead_c.id,
        correlation_id="req_restart_c",
        status="SCHEDULED",
        scheduled_send_at=now - timedelta(minutes=1),
        attempts=1,
    )
    db.add(ep_c)
    db.commit()

    with patch("app.services.email_pacing_scheduler._email_service") as mock_email_svc:
        mock_email_svc.send_welcome_email = AsyncMock(return_value=False)
        mock_email_svc.get_last_outcome = MagicMock(
            return_value={
                "status": "uncertain_timeout",
                "is_timeout": True,
                "is_permanent": False,
                "reason": "SMTP timeout after data write; outcome uncertain",
            }
        )
        ok_c = await scheduler._process_email_task(ep_c)
        assert ok_c is False

    db.refresh(ep_c)
    db.refresh(lead_c)
    assert ep_c.status == "UNCERTAIN_TIMEOUT"
    assert lead_c.email_status == "UNCERTAIN_TIMEOUT"
    assert crud.get_next_pending_email_task(db) is None
    # Ambiguous email timeout must keep WhatsApp blocked until reconciled
    blocked, reason = OnboardingWorkflow._is_email_stage_blocking_whatsapp(db, lead_c)
    assert blocked is True
    assert "uncertain_timeout" in reason


# ── 9. Lead closed or opted out before sending ───────────────────────────────

@pytest.mark.asyncio
async def test_09_lead_closed_or_opted_out_before_send_cancels_email_and_wa(db, monkeypatch):
    now = datetime.now(tz=timezone.utc)

    # 9a. Closed CRM status before scheduled email fires -> email suppressed, WA suppressed
    lead_closed = _create_lead(db, ext_id="closed_before_send", created_at=now - timedelta(minutes=5))
    _grant_consent(db, lead_closed.id, "email")
    _grant_consent(db, lead_closed.id, "whatsapp")
    OnboardingWorkflow.start_lead_onboarding(db, lead_closed, request_id="req_close_9")
    ep_closed = db.query(models.EmailPacingQueue).filter(models.EmailPacingQueue.lead_id == lead_closed.id).first()

    lead_closed.status = "Enrolled"
    db.commit()

    scheduler = EmailPacingScheduler()
    with patch("app.services.email_pacing_scheduler._email_service") as mock_email_svc:
        mock_email_svc.send_welcome_email = AsyncMock(return_value=True)
        await scheduler._process_email_task(ep_closed)
        mock_email_svc.send_welcome_email.assert_not_called()

    db.refresh(ep_closed)
    db.refresh(lead_closed)
    assert ep_closed.status == "SUPPRESSED"
    assert lead_closed.workflow_stage == WorkflowStage.COMPLETED.value

    # 9b. Global opt-out before queued WhatsApp welcome fires -> Meta never called
    lead_opt = _create_lead(db, ext_id="optout_before_wa", phone="919999888333", created_at=now - timedelta(minutes=5))
    _grant_consent(db, lead_opt.id, "whatsapp")
    lead_opt.welcome_email_sent = True
    db.commit()

    wa_q = models.LeadCommunicationQueue(
        lead_id=lead_opt.id,
        correlation_id=f"notif_greeting_{lead_opt.id}",
        task_category="GREETING",
        status="PROCESSING",
        attempts=1,
    )
    db.add(wa_q)
    lead_opt.opted_out = True
    db.commit()

    queue_svc = LeadCommunicationQueueService()
    mock_wa = MagicMock()
    mock_wa.send_template = AsyncMock()
    monkeypatch.setattr("app.services.lead_communication_queue.get_whatsapp_client", lambda: mock_wa)

    assert await queue_svc._process_queue_item(wa_q) is True
    mock_wa.send_template.assert_not_called()
    db.refresh(wa_q)
    db.refresh(lead_opt)
    assert wa_q.status == "COMPLETED"
    assert lead_opt.welcome_whatsapp_sent is False


# ── 10. Existing delivered messages never resent or falsely downgraded ─────────

@pytest.mark.asyncio
async def test_10_existing_delivered_messages_never_resent_or_downgraded(db, monkeypatch):
    now = datetime.now(tz=timezone.utc)
    lead = _create_lead(
        db,
        ext_id="already_delivered_both",
        workflow_stage=WorkflowStage.CRM_RECEIVED.value,
        created_at=now - timedelta(hours=1),
    )
    _grant_consent(db, lead.id, "email")
    _grant_consent(db, lead.id, "whatsapp")

    em_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="email",
        message_type="WELCOME_EMAIL",
        recipient=lead.email,
        subject="Welcome",
        message="Welcome body",
        delivery_status="DELIVERED",
        email_status="DELIVERED",
        sent_at=now - timedelta(minutes=50),
        delivered_at=now - timedelta(minutes=49),
        wamid="<delivered-em-10@test.local>",
    )
    wa_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        message="Template",
        delivery_status="DELIVERED",
        whatsapp_status="DELIVERED",
        sent_at=now - timedelta(minutes=40),
        delivered_at=now - timedelta(minutes=39),
        wamid="wamid.delivered.10",
    )
    ep_q = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="req_delivered_10",
        status="SCHEDULED",
        scheduled_send_at=now - timedelta(minutes=1),
        attempts=0,
    )
    wa_q = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        task_category="GREETING",
        status="PENDING",
        attempts=0,
    )
    db.add_all([em_ev, wa_ev, ep_q, wa_q])
    db.commit()

    # Reconcile first -> should advance to WELCOME_WHATSAPP_SENT (no active followups yet) and keep DELIVERED
    rec = OnboardingWorkflow.reconcile_lead_workflow_state(db, lead, commit=True, request_id="req_10")
    db.refresh(lead)
    assert rec["reconciled_stage"] == WorkflowStage.WELCOME_WHATSAPP_SENT.value
    assert lead.welcome_email_sent is True
    assert lead.email_status == "DELIVERED"
    assert lead.welcome_whatsapp_sent is True
    assert lead.whatsapp_status == "DELIVERED"

    # Re-running start_lead_onboarding and queue workers must NOT resend email or WhatsApp
    mock_wa = MagicMock()
    mock_wa.send_template = AsyncMock()
    monkeypatch.setattr("app.services.lead_communication_queue.get_whatsapp_client", lambda: mock_wa)

    with patch("app.services.email_pacing_scheduler._email_service") as mock_email_svc:
        mock_email_svc.send_welcome_email = AsyncMock(return_value=True)
        onb_res = OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_10_reenter")
        assert onb_res["email_scheduled"] is False
        assert onb_res["email_skip_reason"] == "already_sent_or_queued"
        assert onb_res["whatsapp_scheduled"] is False

        await EmailPacingScheduler()._process_email_task(ep_q)
        await LeadCommunicationQueueService()._process_queue_item(wa_q)

        mock_email_svc.send_welcome_email.assert_not_called()
        mock_wa.send_template.assert_not_called()

    db.refresh(em_ev)
    db.refresh(wa_ev)
    assert em_ev.delivery_status == "DELIVERED"
    assert wa_ev.delivery_status == "DELIVERED"
