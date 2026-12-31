"""
Targeted regression tests for pre-authorized WhatsApp test contacts,
automatic fresh-lead 3-channel onboarding, opt-out/revocation preservation,
and immediate queue worker wakeup.

All external providers (Baileys, SMTP, Meta Cloud API) are mocked.
Zero real messages are sent.
"""

from __future__ import annotations

import asyncio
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
from app.services.consent_service import ConsentService, evaluate_lead_consent
from app.services.email_pacing_scheduler import EmailPacingScheduler
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.onboarding_workflow import OnboardingWorkflow
from app.services.outbound_queue import OutboundQueue
from app.services.telecrm_service import TeleCRMSyncService

TEST_PHONE_E164 = "+919876543210"
OTHER_PHONE_E164 = "+919876543299"
AUTH_REF = "admin-test-auth-2026-12-31-001"
AUTH_SCOPE = "marketing_whatsapp"
AUTH_BY = "deepak_admin"
AUTH_TS = (datetime.now(tz=timezone.utc) - timedelta(hours=2)).replace(microsecond=0).isoformat()


def _valid_preauth_entry(**overrides):
    entry = {
        "phone": TEST_PHONE_E164,
        "authorization_ref": AUTH_REF,
        "scope": AUTH_SCOPE,
        "authorized_at": AUTH_TS,
        "authorized_by": AUTH_BY,
        "permission_text": "Admin explicitly authorized this test phone for WhatsApp onboarding template verification.",
    }
    entry.update(overrides)
    return entry


def _raw_telecrm_lead(
    lead_id: str,
    *,
    name: str = "Test Candidate",
    phone: str = TEST_PHONE_E164,
    email: str = "test.candidate@example.com",
    extra_fields: dict | None = None,
):
    fields = {
        "name": name,
        "phone": phone,
        "email": email,
        "source": "TeleCRM",
        "created_on": int(datetime.now(tz=timezone.utc).timestamp() * 1000),
    }
    if extra_fields:
        fields.update(extra_fields)
    return {"id": lead_id, "status": "Fresh Lead", "fields": fields}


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
    monkeypatch.setattr(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True)
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "cloud_api")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(settings, "EMAIL_DISPATCH_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.mock.local")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@analyticsavenue.in")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "mock-secret")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@analyticsavenue.in")
    monkeypatch.setattr(
        settings,
        "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS",
        json.dumps([_valid_preauth_entry()]),
    )

    oq = OutboundQueue()
    monkeypatch.setattr("app.services.outbound_queue.get_outbound_queue", lambda: oq)
    monkeypatch.setattr("app.services.greeting_service.get_outbound_queue", lambda: oq)

    email_sched = EmailPacingScheduler(interval_minutes=0, interval_seconds=0, max_attempts=3)
    comm_q = LeadCommunicationQueueService()
    monkeypatch.setattr("app.services.email_pacing_scheduler.get_email_pacing_scheduler", lambda: email_sched)
    monkeypatch.setattr("app.services.lead_communication_queue.get_lead_comm_queue_service", lambda: comm_q)

    db = TestingSession()
    db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
    db.commit()
    db.close()

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TestingSession), \
         patch("app.services.greeting_service.SessionLocal", TestingSession), \
         patch("app.api.whatsapp_cloud.SessionLocal", TestingSession, create=True), \
         patch("app.services.lead_notification_scheduler.LeadNotificationScheduler.dispatch_for_lead_now", new_callable=AsyncMock, return_value=True) as mock_crm, \
         patch("app.websocket_manager.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.send_lead_update", new_callable=AsyncMock), \
         patch("app.websocket_manager.manager.broadcast_json", new_callable=AsyncMock, create=True):
        yield TestingSession, email_sched, comm_q, oq, mock_crm


# 1. Config parsing & strict provenance validation
def test_config_rejects_invalid_and_incomplete_entries(monkeypatch):
    future_ts = (datetime.now(tz=timezone.utc) + timedelta(days=1)).isoformat()
    cases = [
        "not-valid-json",
        json.dumps([TEST_PHONE_E164]),  # bare phone string without ref/ts/scope
        json.dumps([_valid_preauth_entry(authorization_ref="auto")]),
        json.dumps([_valid_preauth_entry(authorization_ref="")]),
        json.dumps([_valid_preauth_entry(scope="marketing_email")]),
        json.dumps([_valid_preauth_entry(scope="")]),
        json.dumps([_valid_preauth_entry(authorized_at="invalid-date")]),
        json.dumps([_valid_preauth_entry(authorized_at=future_ts)]),
        json.dumps([_valid_preauth_entry(phone="12345")]),
        json.dumps([
            _valid_preauth_entry(authorization_ref="ref-a"),
            _valid_preauth_entry(authorization_ref="ref-b"),
        ]),  # conflicting duplicates
    ]
    for raw_cfg in cases:
        monkeypatch.setattr(settings, "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS", raw_cfg)
        assert ConsentService.get_preauthorized_whatsapp_test_contacts() == []

    # Valid duplicate entries match cleanly
    monkeypatch.setattr(
        settings,
        "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS",
        json.dumps([_valid_preauth_entry(), _valid_preauth_entry(phone="9876543210")]),
    )
    entries = ConsentService.get_preauthorized_whatsapp_test_contacts()
    assert len(entries) == 1
    assert entries[0]["phone_e164"] == TEST_PHONE_E164


# 2. Exact E.164 normalization matching
@pytest.mark.parametrize(
    "phone_variant",
    [
        "+919876543210",
        "+91 98765 43210",
        "919876543210",
        "9876543210",
        "09876543210",
        "00919876543210",
        "whatsapp:+91-98765-43210",
    ],
)
def test_e164_exact_normalization_match(env, phone_variant):
    matched = ConsentService.match_preauthorized_whatsapp_test_contact(phone_variant)
    assert matched is not None
    assert matched["phone_e164"] == TEST_PHONE_E164
    assert matched["authorization_ref"] == AUTH_REF
    assert matched["scope"] == AUTH_SCOPE


# 3. Unrelated contact remains AWAITING_PERMISSION
@pytest.mark.asyncio
async def test_unrelated_contact_is_not_authorized(env):
    TestingSession, _, _, _, mock_crm = env
    norm = TeleCRMSyncService()._normalise_lead(
        _raw_telecrm_lead("tc_unrelated_01", phone=OTHER_PHONE_E164, email="other@example.com")
    )
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    assert mock_crm.called
    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_unrelated_01")
        assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id).count() == 0
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).count() == 0
        wf = OnboardingWorkflow.get_workflow_status(db, lead.id)
        assert wf["channels"]["welcome_whatsapp"]["display_status"] == "AWAITING_PERMISSION"
        assert wf["channels"]["welcome_whatsapp"]["suppression_reason"] == "consent_evidence_unavailable_pending_review"
        # Enquiry-response email still operates independently
        assert db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).count() == 1
    finally:
        db.close()


# 4. Full fresh TeleCRM lead triggers all 3 channels + follow-ups after Meta delivery
@pytest.mark.asyncio
async def test_preauthorized_fresh_lead_triggers_all_three_channels_and_followups(env):
    TestingSession, email_sched, comm_q, _, mock_crm = env

    # Create fresh TeleCRM lead using non-E.164 formatting to verify normalization
    norm = TeleCRMSyncService()._normalise_lead(
        _raw_telecrm_lead("tc_preauth_e2e", name="Deepak Test", phone="09876543210", email="deepak.test@example.com")
    )
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    # Channel 1: CRM group notification via Baileys
    assert mock_crm.call_count == 1

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_preauth_e2e")
        assert lead is not None

        # Genuine WhatsApp authorization stored (email marketing consent NOT granted)
        wa_rec = db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id, channel="whatsapp").one()
        assert wa_rec.consent_granted is True
        assert wa_rec.evidence_reference == AUTH_REF
        assert wa_rec.permission_scope == AUTH_SCOPE
        assert wa_rec.recorded_by == AUTH_BY
        assert wa_rec.consent_source == "admin_preauthorized_test_contact"
        rec_ts = wa_rec.consent_timestamp
        if rec_ts.tzinfo is None:
            rec_ts = rec_ts.replace(tzinfo=timezone.utc)
        assert rec_ts == datetime.fromisoformat(AUTH_TS)
        assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead.id, channel="email").count() == 0
        assert evaluate_lead_consent(db, lead, "email", message_purpose="MARKETING").allowed is False

        audit = db.query(models.AuditLog).filter_by(
            lead_id=lead.id, event_type="PREAUTHORIZED_TEST_CONTACT_MATCHED"
        ).one()
        assert audit.details["authorization_ref"] == AUTH_REF
        assert audit.details["scope"] == AUTH_SCOPE
        assert audit.details["authorized_at"] == AUTH_TS

        # Channel 2 & 3 durable jobs created immediately with zero delay
        ep = db.query(models.EmailPacingQueue).filter_by(lead_id=lead.id).one()
        assert ep.status == "SCHEDULED"
        cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead.id).one()
        assert cq.status == "PENDING"
        assert cq.priority == 1
        assert cq.task_category == "GREETING"
        assert cq.transport == "cloud_api"

        wa_ev = db.query(models.CommunicationEvent).filter_by(
            lead_id=lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP"
        ).one()
        assert wa_ev.delivery_status == "QUEUED"
        assert wa_ev.template_name == "aa_freshlead_welcome_v1"
        lead_db_id = lead.id
    finally:
        db.close()

    # Channel 2: Gmail SMTP welcome email dispatch
    fake_smtp = MagicMock()
    fake_smtp.send_welcome_email = AsyncMock(return_value=True)
    fake_smtp.get_last_outcome = MagicMock(
        return_value={
            "status": "sent",
            "message_id": "<smtp-msg-001@mock>",
            "is_permanent": False,
            "is_timeout": False,
        }
    )
    with patch("app.services.email_pacing_scheduler._email_service", fake_smtp):
        em_ok = await email_sched._process_email_task(ep)
    assert em_ok is True
    fake_smtp.send_welcome_email.assert_awaited_once()

    # Channel 3: Meta Cloud API aa_freshlead_welcome_v1 dispatch
    fake_wa = MagicMock()
    fake_wa.send_template = AsyncMock(return_value={
        "wamid": "wamid.HBgMOTE5ODc2NTQzMjEw",
        "status": "accepted",
        "raw": {"messages": [{"id": "wamid.HBgMOTE5ODc2NTQzMjEw"}]},
    })
    with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=fake_wa):
        wa_ok = await comm_q._process_queue_item(cq)
    assert wa_ok is True
    fake_wa.send_template.assert_awaited_once()
    call_kwargs = fake_wa.send_template.await_args.kwargs
    assert call_kwargs["template_name"] == "aa_freshlead_welcome_v1"
    assert call_kwargs["to"] == "919876543210"

    # Follow-ups NOT scheduled before confirmed delivery webhook
    db = TestingSession()
    try:
        assert db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_db_id).count() == 0
    finally:
        db.close()

    # Meta delivery webhook arrives -> marks DELIVERED & schedules initial follow-ups
    _dispatch_status_update(
        {
            "id": "wamid.HBgMOTE5ODc2NTQzMjEw",
            "status": "delivered",
            "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
            "recipient_id": "919876543210",
        },
        "req_delivered_test",
    )

    db = TestingSession()
    try:
        lead = crud.get_lead(db, lead_db_id)
        assert lead.welcome_email_sent is True
        assert lead.welcome_whatsapp_sent is True
        assert lead.whatsapp_status == "DELIVERED"
        assert lead.greeting_delivered_at is not None
        fu_types = {
            f.followup_type
            for f in db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead_db_id).all()
        }
        assert fu_types == {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}
    finally:
        db.close()


# 5. Previously stuck AWAITING_PERMISSION lead auto-resolves on next TeleCRM poll & stays idempotent
@pytest.mark.asyncio
async def test_existing_stuck_test_lead_auto_resolves_and_is_idempotent(env, monkeypatch):
    TestingSession, _, _, _, _ = env

    # First ingest WITHOUT pre-auth config -> stuck at AWAITING_PERMISSION
    monkeypatch.setattr(settings, "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS", "[]")
    raw = _raw_telecrm_lead("tc_stuck_01", phone=TEST_PHONE_E164)
    norm = TeleCRMSyncService()._normalise_lead(raw)
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    db = TestingSession()
    try:
        lead = crud.get_lead_by_external_id(db, "tc_stuck_01")
        lead_id = lead.id
        assert db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).count() == 0
        # Add legacy suppressed COMPLETED queue row
        db.add(models.LeadCommunicationQueue(
            lead_id=lead_id,
            correlation_id=f"notif_greeting_{lead_id}",
            status="COMPLETED",
            last_error="suppressed:consent_evidence_unavailable_pending_review",
            priority=1,
            task_category="GREETING",
            transport="cloud_api",
        ))
        db.commit()
    finally:
        db.close()

    # Now admin registers pre-authorized test contact and TeleCRM polls again twice
    monkeypatch.setattr(
        settings,
        "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS",
        json.dumps([_valid_preauth_entry()]),
    )
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)
    await LeadSyncScheduler()._process_lead(norm, is_historical_mode=False)

    db = TestingSession()
    try:
        assert db.query(models.LeadConsentRecord).filter_by(lead_id=lead_id, channel="whatsapp").count() == 1
        assert db.query(models.AuditLog).filter_by(
            lead_id=lead_id, event_type="PREAUTHORIZED_TEST_CONTACT_MATCHED"
        ).count() == 1
        cq = db.query(models.LeadCommunicationQueue).filter_by(lead_id=lead_id).one()
        assert cq.status == "PENDING"
        assert cq.transport == "cloud_api"
        assert db.query(models.CommunicationEvent).filter_by(
            lead_id=lead_id, channel="whatsapp", message_type="WELCOME_WHATSAPP"
        ).count() == 1
    finally:
        db.close()


# 6. Opt-outs, revocations, explicit payload denials, and historical imports are preserved
@pytest.mark.asyncio
async def test_opt_outs_revocations_denials_and_historical_preserved(env):
    TestingSession, _, _, _, _ = env
    db = TestingSession()
    try:
        # Case A: Same-lead opted_out / whatsapp_opted_out
        lead_a = models.Lead(
            lead_id="tc_optout_a",
            name="Opted Out",
            phone="919876543210",
            status="Fresh Lead",
            opted_out=True,
            historical_import=False,
        )
        # Case B: Same-lead revoked LeadConsentRecord
        lead_b = models.Lead(
            lead_id="tc_revoked_b",
            name="Revoked",
            phone="919876543210",
            status="Fresh Lead",
            historical_import=False,
        )
        # Case C: Historical import
        lead_c = models.Lead(
            lead_id="tc_hist_c",
            name="Historical",
            phone="919876543210",
            status="Fresh Lead",
            historical_import=True,
        )
        # Case D: Explicit denial in TeleCRM payload
        lead_d = models.Lead(
            lead_id="tc_denied_d",
            name="Denied",
            phone="919876543210",
            status="Fresh Lead",
            historical_import=False,
            data={"fields": {"whatsapp_opt_in": False}},
        )
        db.add_all([lead_a, lead_b, lead_c, lead_d])
        db.commit()

        db.add(models.LeadConsentRecord(
            lead_id=lead_b.id,
            channel="whatsapp",
            consent_granted=False,
            consent_source="web_consent_portal",
            consent_timestamp=datetime.now(tz=timezone.utc) - timedelta(hours=3),
            revoked_at=datetime.now(tz=timezone.utc) - timedelta(minutes=30),
        ))
        db.commit()

        # Verify each one is blocked (note lead_a also creates sibling opt-out protection)
        assert ConsentService.sync_preauthorized_whatsapp_test_contact(db, lead_a) is None
        assert ConsentService.sync_preauthorized_whatsapp_test_contact(db, lead_b) is None
        assert ConsentService.sync_preauthorized_whatsapp_test_contact(db, lead_c) is None
        assert ConsentService.sync_preauthorized_whatsapp_test_contact(db, lead_d) is None

        # Even a brand new fresh lead with the same phone is blocked while sibling lead_a is opted_out
        lead_e = models.Lead(
            lead_id="tc_fresh_e",
            name="Fresh Sibling",
            phone="9876543210",
            status="Fresh Lead",
            historical_import=False,
        )
        db.add(lead_e)
        db.commit()
        assert ConsentService.sync_preauthorized_whatsapp_test_contact(db, lead_e) is None

        # Once sibling opt-out is cleared, sibling revocation after authorized_at STILL blocks lead_e
        lead_a.opted_out = False
        db.commit()
        assert ConsentService.sync_preauthorized_whatsapp_test_contact(db, lead_e) is None
        assert evaluate_lead_consent(db, lead_e, "whatsapp").allowed is False
    finally:
        db.close()


# 7. Immediate wakeup when workers are sleeping on a time-gated future item
@pytest.mark.asyncio
async def test_comm_queue_worker_wakes_immediately_from_time_gated_sleep(env):
    TestingSession, _, comm_q, _, _ = env
    db = TestingSession()
    try:
        lead_future = models.Lead(
            lead_id="tc_future_wake",
            name="Future",
            phone="919876543288",
            status="Fresh Lead",
            historical_import=False,
        )
        lead_now = models.Lead(
            lead_id="tc_now_wake",
            name="Immediate",
            phone=TEST_PHONE_E164,
            status="Fresh Lead",
            historical_import=False,
        )
        db.add_all([lead_future, lead_now])
        db.commit()
        future_at = datetime.now(tz=timezone.utc) + timedelta(seconds=30)
        db.add(models.LeadCommunicationQueue(
            lead_id=lead_future.id,
            correlation_id=f"notif_greeting_{lead_future.id}",
            status="PENDING",
            priority=2,
            next_eligible_send_at=future_at,
            task_category="GREETING",
            transport="cloud_api",
        ))
        db.commit()
        assert ConsentService.sync_preauthorized_whatsapp_test_contact(db, lead_now) is not None
        now_id = lead_now.id
    finally:
        db.close()

    woke_event = asyncio.Event()

    async def fake_process(item, worker_id="worker_01"):
        db_p = TestingSession()
        try:
            crud.update_communication_queue_status(db_p, item.id, status="COMPLETED")
        finally:
            db_p.close()
        if item.lead_id == now_id:
            woke_event.set()
        return True

    with patch.object(comm_q, "_process_queue_item", side_effect=fake_process), \
         patch("app.services.outbound_pacer.OutboundPacer.check_rate_limits", return_value=(True, None, None)):
        task = asyncio.create_task(comm_q._worker_loop())
        comm_q._worker_task = task
        try:
            await asyncio.sleep(0.15)  # worker is now sleeping in QUEUE_TIME_GATED
            t0 = asyncio.get_running_loop().time()
            comm_q.enqueue_lead(
                now_id,
                f"notif_greeting_{now_id}",
                next_eligible_send_at=datetime.now(tz=timezone.utc),
                priority=1,
            )
            await asyncio.wait_for(woke_event.wait(), timeout=2.0)
            elapsed = asyncio.get_running_loop().time() - t0
            assert elapsed < 1.5
        finally:
            comm_q._stop_event.set()
            comm_q._wake_event.set()
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except asyncio.TimeoutError:
                task.cancel()
            except Exception:
                pass
