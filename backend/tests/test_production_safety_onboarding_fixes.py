"""
Production Safety Regression Suite — CRM Email and WhatsApp Onboarding.

Verifies all 12 production safety requirements using synthetic leads and mocked
SMTP/Meta/Baileys providers (zero real outbound messages sent):
  1. Recovery-watermark handling never directly sends an email without centralized consent validation.
  2. No consent means no email.
  3. Email opt-out prevents sending.
  4. Global opt-out prevents sending.
  5. Disabled outbound automation prevents SMTP dispatch.
  6. Disabling outbound automation after task dequeue still prevents SMTP dispatch.
  7. A paused task can safely resume when outbound automation is enabled.
  8. Email failure blocks WhatsApp.
  9. Email consent suppression allows WhatsApp only when independent WhatsApp consent is valid and business rules permit it.
 10. Historical leads are never contacted.
 11. Duplicate email and WhatsApp messages are prevented.
 12. Replies, opt-outs and terminal CRM statuses stop follow-ups.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.config import settings
from app.database import Base
from app.services.consent_service import ConsentService
from app.services.email_conversation_handler import EmailConversationHandler
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.email_service import EmailService
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.message_handler import MessageHandler
from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage
from app.services.status_automation_engine import StatusAutomationEngine
from app.utils.lock_manager import DBLockManager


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
        "app.api.webhooks._get_fresh_db",
        "app.services.lead_notification_scheduler.SessionLocal",
        "app.services.email_pacing_scheduler.SessionLocal",
        "app.services.lead_communication_queue.SessionLocal",
        "app.services.lead_sync_scheduler.SessionLocal",
        "app.services.outbound_queue.SessionLocal",
        "app.services.email_service.SessionLocal",
        "app.services.email_conversation_handler.SessionLocal",
        "app.services.message_handler.SessionLocal",
        "app.services.followup_scheduler.SessionLocal",
        "app.services.canonical_lead_resolver.SessionLocal",
        "app.services.whatsapp_client.SessionLocal",
    ):
        try:
            monkeypatch.setattr(target, TestingSessionLocal)
        except Exception:
            pass

    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.test.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "mailer@test.local")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")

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
    name: str = "Synthetic Lead",
    phone: str = "919876543210",
    email: str = "synthetic@example.com",
    status: str = "Fresh Lead",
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


# ── 1. Recovery-watermark handling never directly sends email without consent ─

@pytest.mark.asyncio
async def test_01a_recovery_watermark_never_sends_email_without_consent(db):
    now = datetime.now(tz=timezone.utc)
    lead = _create_lead(db, ext_id="rec_no_consent", opted_out=False, created_at=now - timedelta(hours=1))
    lead.welcome_whatsapp_sent = True
    db.commit()

    # Stamp recovery watermark AFTER item creation
    crud.record_bridge_recovery(db)
    q_item = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        task_category="GREETING",
        status="PENDING",
        attempts=0,
        queue_position=1,
        created_at=now - timedelta(minutes=30),
    )
    db.add(q_item)
    db.commit()

    direct_send_mock = AsyncMock(return_value=True)
    with patch.object(EmailService, "send_welcome_email", direct_send_mock):
        ok = await LeadCommunicationQueueService()._process_queue_item(q_item, worker_id="test_rec")

    assert ok is True
    direct_send_mock.assert_not_awaited()
    db.refresh(q_item)
    db.refresh(lead)
    assert q_item.status == "SKIPPED_BRIDGE_RECOVERY"
    assert lead.welcome_email_sent is False
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 0


@pytest.mark.asyncio
async def test_01b_recovery_watermark_missing_provenance_does_not_enqueue_or_send(db):
    now = datetime.now(tz=timezone.utc)
    lead = _create_lead(db, ext_id="rec_bad_prov", created_at=now - timedelta(hours=1))
    lead.welcome_whatsapp_sent = True
    # Consent row lacking valid consent_source
    _grant_consent(db, lead.id, "email", granted=True, source="", ts=now)
    crud.record_bridge_recovery(db)

    q_item = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        task_category="GREETING",
        status="PENDING",
        attempts=0,
        queue_position=1,
        created_at=now - timedelta(minutes=30),
    )
    db.add(q_item)
    db.commit()

    direct_send_mock = AsyncMock(return_value=True)
    with patch.object(EmailService, "send_welcome_email", direct_send_mock):
        ok = await LeadCommunicationQueueService()._process_queue_item(q_item, worker_id="test_rec")

    assert ok is True
    direct_send_mock.assert_not_awaited()
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 0


@pytest.mark.asyncio
async def test_01c_recovery_watermark_routes_valid_consented_lead_only_through_scheduler(db):
    now = datetime.now(tz=timezone.utc)
    lead = _create_lead(db, ext_id="rec_valid_consent", created_at=now - timedelta(hours=1))
    lead.welcome_whatsapp_sent = True
    _grant_consent(db, lead.id, "email", granted=True, source="web_consent_portal", ts=now - timedelta(minutes=45))
    crud.record_bridge_recovery(db)

    q_item = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        task_category="GREETING",
        status="PENDING",
        attempts=0,
        queue_position=1,
        created_at=now - timedelta(minutes=30),
    )
    db.add(q_item)
    db.commit()

    direct_send_mock = AsyncMock(return_value=True)
    with patch.object(EmailService, "send_welcome_email", direct_send_mock):
        ok = await LeadCommunicationQueueService()._process_queue_item(q_item, worker_id="test_rec")

    assert ok is True
    # Must NEVER send directly from the WhatsApp recovery worker
    direct_send_mock.assert_not_awaited()
    db.refresh(lead)
    assert lead.welcome_email_sent is False

    # Instead, safely queued via EmailPacingScheduler
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    assert ep is not None
    assert ep.status == "SCHEDULED"


@pytest.mark.asyncio
async def test_01d_recovery_watermark_blocks_closed_handoff_and_duplicate_email(db):
    now = datetime.now(tz=timezone.utc)
    lead_closed = _create_lead(db, ext_id="rec_closed", status="Won", created_at=now - timedelta(hours=1))
    lead_closed.welcome_whatsapp_sent = True
    _grant_consent(db, lead_closed.id, "email", granted=True, source="telecrm_form", ts=now - timedelta(minutes=45))

    lead_dup = _create_lead(db, ext_id="rec_dup_em", created_at=now - timedelta(hours=1))
    lead_dup.welcome_whatsapp_sent = True
    _grant_consent(db, lead_dup.id, "email", granted=True, source="telecrm_form", ts=now - timedelta(minutes=45))
    db.add(
        models.CommunicationEvent(
            lead_id=lead_dup.id,
            channel="email",
            message_type="WELCOME_EMAIL",
            delivery_status="SENT",
            recipient=lead_dup.email,
        )
    )
    db.commit()

    crud.record_bridge_recovery(db)

    q_closed = models.LeadCommunicationQueue(
        lead_id=lead_closed.id,
        correlation_id=f"notif_greeting_{lead_closed.id}",
        task_category="GREETING",
        status="PENDING",
        attempts=0,
        queue_position=1,
        created_at=now - timedelta(minutes=30),
    )
    q_dup = models.LeadCommunicationQueue(
        lead_id=lead_dup.id,
        correlation_id=f"notif_greeting_{lead_dup.id}",
        task_category="GREETING",
        status="PENDING",
        attempts=0,
        queue_position=2,
        created_at=now - timedelta(minutes=30),
    )
    db.add_all([q_closed, q_dup])
    db.commit()

    direct_send_mock = AsyncMock(return_value=True)
    with patch.object(EmailService, "send_welcome_email", direct_send_mock):
        await LeadCommunicationQueueService()._process_queue_item(q_closed, worker_id="test_rec")
        await LeadCommunicationQueueService()._process_queue_item(q_dup, worker_id="test_rec")

    direct_send_mock.assert_not_awaited()
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_closed.id).count() == 0
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead_dup.id).count() == 0


# ── 2. No consent means no email ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_02_no_consent_means_no_email(db):
    lead = _create_lead(db, ext_id="no_consent_02", opted_out=False, marketing_opted_out=False)

    onb = OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_02")
    assert onb["email_scheduled"] is False
    assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 0

    sched = EmailPacingScheduler()
    assert sched.enqueue_lead(lead.id, "req_02") is None

    # Even if a row is injected manually, _process_email_task suppresses without calling SMTP
    forced = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="forced_02",
        status="SCHEDULED",
        scheduled_send_at=datetime.now(tz=timezone.utc) - timedelta(seconds=10),
    )
    db.add(forced)
    db.commit()

    smtp_mock = AsyncMock(return_value=True)
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_mock):
        await sched._process_email_task(forced, worker_id="w_02")

    smtp_mock.assert_not_awaited()
    db.refresh(forced)
    db.refresh(lead)
    assert forced.status == "SUPPRESSED"
    assert lead.welcome_email_sent is False


# ── 3. Email opt-out prevents sending ────────────────────────────────────────

@pytest.mark.asyncio
async def test_03_email_opt_out_prevents_sending(db):
    lead = _create_lead(db, ext_id="em_optout_03")
    _grant_consent(db, lead.id, "email", granted=False, source="web_consent_portal")

    sched = EmailPacingScheduler()
    assert sched.enqueue_lead(lead.id, "req_03") is None

    forced = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="forced_03",
        status="SCHEDULED",
        scheduled_send_at=datetime.now(tz=timezone.utc) - timedelta(seconds=10),
    )
    db.add(forced)
    db.commit()

    smtp_mock = AsyncMock(return_value=True)
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_mock):
        await sched._process_email_task(forced, worker_id="w_03")

    smtp_mock.assert_not_awaited()
    db.refresh(lead)
    assert lead.welcome_email_sent is False


# ── 4. Global opt-out prevents sending ───────────────────────────────────────

@pytest.mark.asyncio
async def test_04_global_opt_out_prevents_sending(db):
    lead = _create_lead(db, ext_id="global_optout_04")
    _grant_consent(db, lead.id, "email", granted=True, source="telecrm_form")
    _grant_consent(db, lead.id, "whatsapp", granted=True, source="telecrm_form")

    # Trigger global opt-out
    ConsentService.record_opt_out(db, lead.id, opt_out_type="all", reason="user_stop")
    db.refresh(lead)
    assert lead.opted_out is True

    sched = EmailPacingScheduler()
    assert sched.enqueue_lead(lead.id, "req_04") is None
    assert LeadCommunicationQueueService().enqueue_lead(lead.id, f"notif_greeting_{lead.id}") is None

    forced = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="forced_04",
        status="SCHEDULED",
        scheduled_send_at=datetime.now(tz=timezone.utc) - timedelta(seconds=10),
    )
    db.add(forced)
    db.commit()

    smtp_mock = AsyncMock(return_value=True)
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_mock):
        await sched._process_email_task(forced, worker_id="w_04")

    smtp_mock.assert_not_awaited()
    db.refresh(forced)
    assert forced.status == "SKIPPED_OPT_OUT"


# ── 5. Disabled outbound automation prevents SMTP dispatch ───────────────────

@pytest.mark.asyncio
async def test_05_disabled_outbound_automation_prevents_smtp_dispatch(db, monkeypatch):
    lead = _create_lead(db, ext_id="disabled_05")
    _grant_consent(db, lead.id, "email", granted=True, source="telecrm_form")

    sched = EmailPacingScheduler()
    enqueued = sched.enqueue_lead(lead.id, "req_05")
    assert enqueued is not None
    entry = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    entry.scheduled_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=10)
    db.commit()

    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)

    smtp_mock = AsyncMock(return_value=True)
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_mock):
        res = await sched._process_email_task(entry, worker_id="w_05")

    assert res is False
    smtp_mock.assert_not_awaited()
    db.expire_all()
    entry = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    db.refresh(lead)
    assert entry.status == "SCHEDULED"
    assert entry.attempts == 0
    assert lead.welcome_email_sent is False
    assert lead.email_status == "SCHEDULED"
    assert DBLockManager.is_locked(db, f"email_lead_lock_{lead.id}") is False


# ── 6 & 7. Disabling after dequeue prevents SMTP; re-enabling resumes safely ─

@pytest.mark.asyncio
async def test_06_and_07_disable_after_dequeue_and_safe_resume(db, monkeypatch):
    lead = _create_lead(db, ext_id="dequeue_toggle_06")
    _grant_consent(db, lead.id, "email", granted=True, source="telecrm_form")
    _grant_consent(db, lead.id, "whatsapp", granted=True, source="telecrm_form")

    sched = EmailPacingScheduler()
    enqueued = sched.enqueue_lead(lead.id, "req_06")
    assert enqueued is not None
    entry = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    entry.scheduled_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=10)
    db.commit()

    # Dequeue while enabled
    dequeued = crud.get_next_pending_email_task(db)
    assert dequeued is not None and dequeued.id == entry.id

    # Simulate disabling OUTBOUND_AUTOMATION_ENABLED right after dequeue
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
    smtp_mock_after_dq = AsyncMock(return_value=True)
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_mock_after_dq):
        res_dq_paused = await sched._process_email_task(dequeued, worker_id="w_06_dq")
    assert res_dq_paused is False
    smtp_mock_after_dq.assert_not_awaited()
    db.expire_all()
    entry = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    assert entry.status == "SCHEDULED"
    assert entry.attempts == 0

    # Also simulate disabling OUTBOUND_AUTOMATION_ENABLED mid-processing (after Step 1 sets PROCESSING & attempts+=1)
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    dequeued2 = crud.get_next_pending_email_task(db)
    assert dequeued2 is not None
    from app.services.consent_service import evaluate_lead_consent as real_eval_consent

    def _eval_and_disable(db_arg, lead_arg, ch_arg, **kwargs):
        monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
        return real_eval_consent(db_arg, lead_arg, ch_arg, **kwargs)

    smtp_mock = AsyncMock(return_value=True)
    with patch("app.services.consent_service.evaluate_lead_consent", side_effect=_eval_and_disable), \
         patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_mock):
        res_paused = await sched._process_email_task(dequeued2, worker_id="w_06")

    assert res_paused is False
    smtp_mock.assert_not_awaited()

    db.expire_all()
    entry = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    db.refresh(lead)
    # Task is NOT stuck in PROCESSING, NOT marked sent or failed, and did NOT consume attempts
    assert entry.status == "SCHEDULED"
    assert entry.attempts == 0
    assert lead.welcome_email_sent is False
    assert lead.email_status == "SCHEDULED"
    assert db.query(models.DeadLetterQueue).filter_by(lead_id=lead.id).count() == 0
    assert DBLockManager.is_locked(db, f"email_lead_lock_{lead.id}") is False

    ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, message_type="WELCOME_EMAIL").first()
    assert ev is not None
    assert ev.delivery_status == "SCHEDULED"

    # Test 7: Re-enable outbound automation -> paused task is safely picked up and completed
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    resumed_item = crud.get_next_pending_email_task(db)
    assert resumed_item is not None and resumed_item.id == entry.id

    async def _fake_send(**kwargs):
        from app.services.email_pacing_scheduler import _email_service
        _email_service._record_last_outcome(
            kwargs.get("lead_id"),
            kwargs.get("email"),
            {"success": True, "status": "sent", "message_id": "<resumed-06@analyticsavenue.in>"},
        )
        return True

    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", side_effect=_fake_send) as send_spy:
        res_ok = await sched._process_email_task(resumed_item, worker_id="w_07")

    assert res_ok is True
    send_spy.assert_awaited_once()
    db.expire_all()
    entry = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    db.refresh(lead)
    assert entry.status == "COMPLETED"
    assert entry.attempts == 1
    assert lead.welcome_email_sent is True
    assert lead.email_status == "SENT"
    assert lead.workflow_stage == WorkflowStage.WELCOME_WHATSAPP_SCHEDULED.value


# ── 8. Email failure blocks WhatsApp ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_08_email_failure_blocks_whatsapp(db):
    lead = _create_lead(db, ext_id="email_fail_08")
    _grant_consent(db, lead.id, "email", granted=True, source="telecrm_form")
    _grant_consent(db, lead.id, "whatsapp", granted=True, source="telecrm_form")

    OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_08")
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()

    sched = EmailPacingScheduler(max_attempts=1)
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", side_effect=RuntimeError("SMTP 550")):
        ok = await sched._process_email_task(ep, worker_id="w_08")

    assert ok is False
    db.refresh(ep)
    assert ep.status == "FAILED"
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0

    blocked, reason = OnboardingWorkflow._is_email_stage_blocking_whatsapp(db, lead)
    assert blocked is True
    assert "failed" in reason

    # Even if forced into WhatsApp queue, Meta is never called and item becomes BLOCKED
    q_forced = crud.enqueue_lead_communication(db, lead.id, f"notif_greeting_{lead.id}", priority=1)
    wa_mock = MagicMock()
    wa_mock.send_template = AsyncMock()
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_mock):
        wa_ok = await LeadCommunicationQueueService()._process_queue_item(q_forced, worker_id="wa_08")

    assert wa_ok is False
    wa_mock.send_template.assert_not_awaited()
    db.refresh(q_forced)
    assert q_forced.status == "BLOCKED"


# ── 9. Email suppression allows WhatsApp ONLY with valid WA consent ──────────

@pytest.mark.asyncio
async def test_09_email_suppression_allows_whatsapp_only_with_valid_wa_consent(db):
    # Case A: Email consent denied/missing, independent WA consent valid -> WA scheduled & sent
    lead_a = _create_lead(db, ext_id="supp_wa_ok_09a", phone="919811110001", email="a09@example.com")
    _grant_consent(db, lead_a.id, "email", granted=False, source="web_consent_portal")
    _grant_consent(db, lead_a.id, "whatsapp", granted=True, source="web_consent_portal")

    res_a = OnboardingWorkflow.start_lead_onboarding(db, lead_a, request_id="req_09a")
    assert res_a["email_scheduled"] is False
    assert res_a["whatsapp_scheduled"] is True

    wa_q = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_a.id).first()
    assert wa_q is not None

    wa_mock = MagicMock()
    wa_mock.send_template = AsyncMock(return_value={"success": True, "wamid": "wamid.09a", "status": "accepted"})
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_mock):
        assert await LeadCommunicationQueueService()._process_queue_item(wa_q, worker_id="wa_09a") is True
    wa_mock.send_template.assert_awaited_once()

    # Case B: Email consent denied AND WhatsApp consent missing -> neither scheduled
    lead_b = _create_lead(db, ext_id="supp_wa_no_09b", phone="919811110002", email="b09@example.com")
    _grant_consent(db, lead_b.id, "email", granted=False, source="web_consent_portal")

    res_b = OnboardingWorkflow.start_lead_onboarding(db, lead_b, request_id="req_09b")
    assert res_b["email_scheduled"] is False
    assert res_b["whatsapp_scheduled"] is False
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_b.id).count() == 0

    # Case C: Email consent denied AND marketing_opted_out=True -> WA blocked even with prior WA grant
    lead_c = _create_lead(db, ext_id="supp_wa_mkt_optout_09c", phone="919811110003", email="c09@example.com", marketing_opted_out=True)
    _grant_consent(db, lead_c.id, "whatsapp", granted=True, source="web_consent_portal")

    res_c = OnboardingWorkflow.start_lead_onboarding(db, lead_c, request_id="req_09c")
    assert res_c["email_scheduled"] is False
    assert res_c["whatsapp_scheduled"] is False


# ── 10. Historical leads are never contacted ─────────────────────────────────

@pytest.mark.asyncio
async def test_10_historical_leads_never_contacted(db):
    lead = _create_lead(db, ext_id="hist_10", historical=True)
    _grant_consent(db, lead.id, "email", granted=True, source="old_import")
    _grant_consent(db, lead.id, "whatsapp", granted=True, source="old_import")

    res = OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_10")
    assert res["status"] == "skipped_historical"
    assert EmailPacingScheduler().enqueue_lead(lead.id, "req_10") is None
    assert LeadCommunicationQueueService().enqueue_lead(lead.id, f"notif_greeting_{lead.id}") is None

    # Force rows into both queues and verify workers skip without contacting providers
    ep = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="hist_em_10",
        status="SCHEDULED",
        scheduled_send_at=datetime.now(tz=timezone.utc) - timedelta(seconds=5),
    )
    wq = models.LeadCommunicationQueue(
        lead_id=lead.id,
        correlation_id=f"notif_greeting_{lead.id}",
        task_category="GREETING",
        status="PENDING",
    )
    db.add_all([ep, wq])
    db.commit()

    smtp_mock = AsyncMock(return_value=True)
    wa_mock = MagicMock()
    wa_mock.send_template = AsyncMock()
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_mock), \
         patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_mock):
        await EmailPacingScheduler()._process_email_task(ep, worker_id="w_10")
        await LeadCommunicationQueueService()._process_queue_item(wq, worker_id="wa_10")

    smtp_mock.assert_not_awaited()
    wa_mock.send_template.assert_not_awaited()
    db.refresh(ep)
    db.refresh(wq)
    assert ep.status == "SKIPPED_HISTORICAL"
    assert wq.status == "SKIPPED_HISTORICAL"


# ── 11. Duplicate email and WhatsApp messages are prevented ──────────────────

@pytest.mark.asyncio
async def test_11_duplicate_email_and_whatsapp_prevented(db):
    lead = _create_lead(db, ext_id="dup_11")
    _grant_consent(db, lead.id, "email", granted=True, source="telecrm_form")
    _grant_consent(db, lead.id, "whatsapp", granted=True, source="telecrm_form")

    OnboardingWorkflow.start_lead_onboarding(db, lead, request_id="req_11")
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()

    smtp_mock = AsyncMock(return_value=True)
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_mock):
        assert await EmailPacingScheduler()._process_email_task(ep, worker_id="w_11") is True
        # Replay email task -> must skip without second SMTP send
        assert await EmailPacingScheduler()._process_email_task(ep, worker_id="w_11_dup") is True

    assert smtp_mock.await_count == 1

    wa_q = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).first()
    wa_mock = MagicMock()
    wa_mock.send_template = AsyncMock(return_value={"success": True, "wamid": "wamid.dup.11", "status": "accepted"})
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_mock):
        assert await LeadCommunicationQueueService()._process_queue_item(wa_q, worker_id="wa_11") is True
        # Replay WhatsApp greeting -> must skip without second Meta send
        assert await LeadCommunicationQueueService()._process_queue_item(wa_q, worker_id="wa_11_dup") is True

    assert wa_mock.send_template.await_count == 1


# ── 12. Replies, opt-outs and terminal CRM statuses stop follow-ups ──────────

@pytest.mark.asyncio
async def test_12_replies_optouts_and_terminal_statuses_stop_followups(db):
    ai_mock = MagicMock(
        reply="Thanks", response="Thanks", sentiment="positive",
        handoff_triggered=False, escalation_reason=None, should_send=False,
    )

    # A. Email reply stops follow-ups
    lead_em = _create_lead(db, ext_id="stop_em_12", email="stop_em@example.com")
    _grant_consent(db, lead_em.id, "email", granted=True, source="telecrm_form")
    db.add(models.LeadEmailFollowup(
        lead_id=lead_em.id, stage=1, template_name="aw_1",
        scheduled_at=datetime.now(tz=timezone.utc) + timedelta(days=1), status="pending",
    ))
    db.add(models.LeadFollowupSchedule(
        lead_id=lead_em.id, followup_type="INITIAL_30M",
        idempotency_key=f"fu_{lead_em.id}_30m",
        scheduled_at=datetime.now(tz=timezone.utc) + timedelta(minutes=30), status="PENDING",
    ))
    db.commit()

    with patch("app.services.ai_gateway.AIGateway.process_message", new=AsyncMock(return_value=ai_mock)), \
         patch("app.services.email_conversation_handler.EmailService.send_conversational_reply", new=AsyncMock(return_value=True)):
        await EmailConversationHandler.process_inbound_email(
            sender_email="stop_em@example.com",
            sender_name="Stop Email",
            subject="Re: Welcome",
            body="Interested",
            message_id="<msg-12-em@example.com>",
        )

    db.refresh(lead_em)
    assert lead_em.workflow_stage == WorkflowStage.COMPLETED.value
    assert db.query(models.LeadEmailFollowup).filter_by(lead_id=lead_em.id, status="pending").count() == 0
    assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_em.id, status="PENDING").count() == 0

    # B. Terminal CRM status "Lost" stops follow-ups
    lead_lost = _create_lead(db, ext_id="stop_lost_12", email="lost12@example.com")
    db.add(models.LeadFollowupSchedule(
        lead_id=lead_lost.id, followup_type="INITIAL_1H",
        idempotency_key=f"fu_{lead_lost.id}_1h",
        scheduled_at=datetime.now(tz=timezone.utc) + timedelta(hours=1), status="PENDING",
    ))
    db.commit()

    StatusAutomationEngine.process_status_change(db=db, lead_id=lead_lost.id, new_status="Lost", source="telecrm")
    db.refresh(lead_lost)
    assert lead_lost.workflow_stage == WorkflowStage.COMPLETED.value
    assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_lost.id, status="PENDING").count() == 0

    # C. WhatsApp STOP opt-out suppresses queues and stops follow-ups
    lead_stop = _create_lead(db, ext_id="stop_wa_12", phone="919822229999", email="stopwa@example.com")
    lead_stop.conversation_state = "WAITING_FOR_CANDIDATE_REPLY"
    db.add(models.LeadFollowupSchedule(
        lead_id=lead_stop.id, followup_type="INITIAL_5M",
        idempotency_key=f"fu_{lead_stop.id}_5m",
        scheduled_at=datetime.now(tz=timezone.utc) + timedelta(minutes=5), status="PENDING",
    ))
    db.add(models.LeadCommunicationQueue(
        lead_id=lead_stop.id, correlation_id=f"notif_greeting_{lead_stop.id}", status="PENDING",
    ))
    db.commit()

    with patch("app.services.ai_gateway.AIGateway.process_message", new=AsyncMock(return_value=ai_mock)), \
         patch("app.services.whatsapp_client.WhatsAppClient.send_typing_indicator", new=AsyncMock(return_value=True)), \
         patch("app.services.outbound_queue.OutboundQueue.push", return_value=True):
        await MessageHandler.process_incoming_message(
            from_number=lead_stop.phone,
            message="STOP",
            phone=lead_stop.phone,
            message_id="wamid_stop_12",
            request_id="req_stop_12",
        )

    db.refresh(lead_stop)
    assert lead_stop.opted_out is True
    assert lead_stop.marketing_opted_out is True
    assert lead_stop.workflow_stage == WorkflowStage.COMPLETED.value
    assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_stop.id, status="PENDING").count() == 0
    assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_stop.id).first().status == "SUPPRESSED"


# ── 13. Startup & Entry Recovery When Outbound Automation Is Disabled ────────

@pytest.mark.asyncio
async def test_13_startup_and_entry_recovery_when_outbound_disabled(db, monkeypatch):
    lead = _create_lead(db, ext_id="rec_off_13")
    _grant_consent(db, lead.id, "email", granted=True, source="telecrm_form")

    # Simulate crashed task left in PROCESSING before restart with OUTBOUND_AUTOMATION_ENABLED=False
    ep = models.EmailPacingQueue(
        lead_id=lead.id,
        correlation_id="req_13",
        status="PROCESSING",
        worker_id="crashed_worker",
        attempts=1,
        scheduled_send_at=datetime.now(tz=timezone.utc) - timedelta(minutes=2),
    )
    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="email",
        message_type="WELCOME_EMAIL",
        recipient=lead.email,
        delivery_status="PROCESSING",
    )
    db.add_all([ep, ev])
    db.commit()

    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)

    # A. Entry check on _process_email_task resets PROCESSING -> SCHEDULED cleanly without altering attempts
    sched = EmailPacingScheduler()
    smtp_mock = AsyncMock(return_value=True)
    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_mock):
        res = await sched._process_email_task(ep, worker_id="w_13")
    assert res is False
    smtp_mock.assert_not_awaited()

    db.expire_all()
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, message_type="WELCOME_EMAIL").first()
    assert ep.status == "SCHEDULED"
    assert ep.worker_id is None
    assert ep.attempts == 1
    assert ev.delivery_status == "SCHEDULED"

    # B. Put back in PROCESSING and verify start() recovers it even while OUTBOUND_AUTOMATION_ENABLED=False
    ep.status = "PROCESSING"
    ep.worker_id = "crashed_worker_2"
    ev.delivery_status = "PROCESSING"
    db.commit()

    with patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_mock):
        await sched.start()
        await sched.stop()
    smtp_mock.assert_not_awaited()

    db.expire_all()
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    ev = db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, message_type="WELCOME_EMAIL").first()
    assert ep.status == "SCHEDULED"
    assert ep.worker_id is None
    assert ep.attempts == 1
    assert ev.delivery_status == "SCHEDULED"


# ── 14. Lock Cleanup on Exceptions & Non-Release of Unacquired Locks ─────────

@pytest.mark.asyncio
async def test_14_lock_cleanup_on_exceptions_and_busy_lock(db):
    lead = _create_lead(db, ext_id="lock_exc_14")
    _grant_consent(db, lead.id, "email", granted=True, source="telecrm_form")

    sched = EmailPacingScheduler()
    sched.enqueue_lead(lead.id, "req_14")
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    ep.scheduled_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=10)
    db.commit()

    lock_key = f"email_lead_lock_{lead.id}"

    # A. Lock already held by another worker -> must NOT release another worker's lock
    db.add(models.JobLock(
        lock_key=lock_key,
        acquired_at=datetime.now(tz=timezone.utc),
        expires_at=datetime.now(tz=timezone.utc) + timedelta(minutes=5),
    ))
    db.commit()

    with patch("app.services.email_pacing_scheduler.DBLockManager.acquire_job_lock", new=AsyncMock(return_value=False)):
        res_busy = await sched._process_email_task(ep, worker_id="w_14_busy")
    assert res_busy is False
    assert DBLockManager.is_locked(db, lock_key) is True

    # Clean up simulated foreign lock
    DBLockManager.release_job_lock(db, lock_key)
    assert DBLockManager.is_locked(db, lock_key) is False

    # B. Unexpected exception in Step 1 after lock acquired -> lock released
    with patch("app.services.email_pacing_scheduler.crud.update_email_pacing_status", side_effect=RuntimeError("db write fail")):
        res_step1_err = await sched._process_email_task(ep, worker_id="w_14_step1")
    assert res_step1_err is False
    assert DBLockManager.is_locked(db, lock_key) is False

    # C. Unexpected exception in Step 2 after PROCESSING set -> lock released & task not stuck in PROCESSING
    with patch("app.services.consent_service.evaluate_lead_consent", side_effect=RuntimeError("consent query error")):
        res_step2_err = await sched._process_email_task(ep, worker_id="w_14_step2")
    assert res_step2_err is False
    assert DBLockManager.is_locked(db, lock_key) is False
    db.expire_all()
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    assert ep.status == "SCHEDULED"
    assert ep.worker_id is None

    # D. Unexpected exception in Step 3 CommunicationEvent setup -> lock released & task not stuck in PROCESSING
    db.query(models.CommunicationEvent).filter_by(lead_id=lead.id, message_type="WELCOME_EMAIL").delete()
    ep.scheduled_send_at = datetime.now(tz=timezone.utc) - timedelta(seconds=10)
    db.commit()
    smtp_guard = AsyncMock(side_effect=AssertionError("SMTP must not be reached when Step 3 fails"))
    with patch("app.services.email_pacing_scheduler.crud.create_communication_event", side_effect=RuntimeError("event insert fail")), \
         patch("app.services.email_pacing_scheduler._email_service.send_welcome_email", smtp_guard):
        res_step3_err = await sched._process_email_task(ep, worker_id="w_14_step3")
    assert res_step3_err is False
    smtp_guard.assert_not_awaited()
    assert DBLockManager.is_locked(db, lock_key) is False
    db.expire_all()
    ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).first()
    assert ep.status in ("SCHEDULED", "FAILED")
    assert ep.status != "PROCESSING"


# ── 15. Secondary Welcome Email Paths Enforce Consent, Closed/Handoff & Pacing

@pytest.mark.asyncio
async def test_15_all_welcome_email_paths_enforce_safety_guards(db, monkeypatch):
    from app.api.webhooks import _task_greeting_email as webhook_greeting_email
    from app.services.outbound_queue import OutboundQueue
    from app.services.telecrm_service import NormalisedLead

    # A. EmailService.send_welcome_email_detailed blocks closed/handoff leads
    lead_won = _create_lead(db, ext_id="won_15", status="Won", email="won15@example.com")
    _grant_consent(db, lead_won.id, "email", granted=True, source="telecrm_form")

    es = EmailService()
    with patch.object(es, "_smtp_send", AsyncMock(return_value="250 OK")) as smtp_spy:
        res_won = await es.send_welcome_email_detailed(name=lead_won.name, email=lead_won.email, lead_id=lead_won.id)
    assert res_won["success"] is False
    assert res_won["reason"] == "closed_or_handoff"
    smtp_spy.assert_not_awaited()

    # B. webhooks._task_greeting_email routes through EmailPacingScheduler (never sends directly)
    lead_wh = _create_lead(db, ext_id="wh_15", email="wh15@example.com")
    _grant_consent(db, lead_wh.id, "email", granted=True, source="telecrm_form")
    norm_wh = NormalisedLead(lead_id="wh_15", name=lead_wh.name, phone=lead_wh.phone, email=lead_wh.email, status="Fresh Lead", source="TeleCRM")

    with patch.object(EmailService, "send_welcome_email", AsyncMock(return_value=True)) as direct_mock:
        await webhook_greeting_email(norm_wh, lead_wh.id, "req_wh_15")
    direct_mock.assert_not_awaited()
    ep_wh = db.query(models.EmailPacingQueue).filter_by(lead_id=lead_wh.id).first()
    assert ep_wh is not None and ep_wh.status == "SCHEDULED"

    # C. OutboundQueue._send_email blocks duplicate and disabled outbound automation
    lead_oq = _create_lead(db, ext_id="oq_15", email="oq15@example.com")
    _grant_consent(db, lead_oq.id, "email", granted=True, source="telecrm_form")
    lead_oq.welcome_email_sent = True
    db.commit()

    oq = OutboundQueue()
    with patch.object(EmailService, "send_welcome_email", AsyncMock(return_value=True)) as oq_smtp:
        await oq._send_email({"lead_id": lead_oq.id, "email": lead_oq.email, "name": lead_oq.name}, "req_oq_dup")
    oq_smtp.assert_not_awaited()

    lead_oq.welcome_email_sent = False
    db.commit()
    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
    with patch.object(EmailService, "send_welcome_email", AsyncMock(return_value=True)) as oq_off_smtp:
        with pytest.raises(ValueError, match="OUTBOUND_AUTOMATION_DISABLED"):
            await oq._send_email({"lead_id": lead_oq.id, "email": lead_oq.email, "name": lead_oq.name}, "req_oq_off")
    oq_off_smtp.assert_not_awaited()
