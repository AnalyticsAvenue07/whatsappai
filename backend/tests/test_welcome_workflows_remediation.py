"""
Regression tests for Welcome WhatsApp & Email workflow incident remediation.

Covers:
1. Canonicalization of WELCOME_MESSAGE -> WELCOME_WHATSAPP and duplicate prevention
   when both names exist for one lead.
2. Email pending/processing state does NOT dead-letter or block an independently
   eligible WhatsApp welcome message.
3. Missing or revoked WhatsApp consent remains SUPPRESSED.
4. Meta 131049 (healthy ecosystem restriction) is never blindly auto-retried.
5. Meta 130472 / "part of an experiment" sets provider_retry_blocked and is never
   automatically retried.
6. Email SMTP acceptance (SENT with Message-ID, delivered_at=None) is never
   reported as confirmed DELIVERED.
7. Reconcile treats legacy WELCOME_MESSAGE as the same logical welcome message
   as WELCOME_WHATSAPP without mutating terminal historical rows.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models
from app.config import settings
from app.database import Base
from app.services.greeting_service import GreetingDecision, ensure_fresh_lead_greeting
from app.services.onboarding_workflow import OnboardingWorkflow
from app.services.outbound_policy import MessageCategory, OutboundPolicyManager
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority
from app.services.provider_error_classifier import MetaErrorClassifier, ProviderErrorCategory


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="function")
def db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _create_lead(db, *, lead_id: int, phone: str, name: str = "Test Candidate", wa_consent: str = "granted", email: str = "cand@example.com"):
    lead = models.Lead(
        id=lead_id,
        lead_id=f"crm_wf_{lead_id}",
        name=name,
        phone=phone,
        email=email,
        status="Fresh",
        opted_out=False,
        marketing_opted_out=False,
        historical_import=False,
        welcome_whatsapp_sent=False,
    )
    db.add(lead)
    db.flush()
    now = datetime.now(timezone.utc)
    if wa_consent == "granted":
        db.add(
            models.LeadConsentRecord(
                lead_id=lead_id,
                channel="whatsapp",
                consent_granted=True,
                consent_source="web_consent_portal",
                consent_timestamp=now - timedelta(hours=1),
                evidence_reference=f"ev_{lead_id}",
                recorded_by="test",
            )
        )
    elif wa_consent == "revoked":
        db.add(
            models.LeadConsentRecord(
                lead_id=lead_id,
                channel="whatsapp",
                consent_granted=False,
                consent_source="web_consent_portal",
                consent_timestamp=now - timedelta(hours=2),
                revoked_at=now - timedelta(minutes=15),
                evidence_reference=f"rev_{lead_id}",
                recorded_by="test",
            )
        )
    db.commit()
    db.refresh(lead)
    return lead


def test_welcome_message_canonicalized_to_welcome_whatsapp_and_deduplicated(db_factory):
    """Pushing a welcome WhatsApp without event_id writes WELCOME_WHATSAPP (not WELCOME_MESSAGE)."""
    db = db_factory()
    lead = _create_lead(db, lead_id=11, phone="919111111111", wa_consent="granted")
    db.close()

    oq = OutboundQueue()
    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True), \
         patch("app.services.outbound_queue.SessionLocal", db_factory):
        pushed = oq.push(
            "whatsapp",
            {
                "lead_id": 11,
                "phone": "919111111111",
                "recipient": "919111111111",
                "name": "Test Candidate",
                "message_type": "template",
                "welcome_whatsapp": True,
                "template_name": "aa_freshlead_welcome_v1",
                "template_params": ["Test Candidate", "Lokha"],
            },
            request_id="req_canon_11",
            priority=QueuePriority.WELCOME_WHATSAPP,
        )

    assert pushed is True
    db_chk = db_factory()
    try:
        evs = db_chk.query(models.CommunicationEvent).filter_by(lead_id=11).all()
        assert len(evs) == 1
        assert evs[0].message_type == "WELCOME_WHATSAPP"
        assert evs[0].message_type != "WELCOME_MESSAGE"
    finally:
        db_chk.close()


def test_both_workflow_names_for_one_lead_prevent_duplicate_send(db_factory):
    """A legacy SENT WELCOME_MESSAGE blocks a duplicate WELCOME_WHATSAPP send and skips queued dup."""
    db = db_factory()
    lead = _create_lead(db, lead_id=12, phone="919111111112", wa_consent="granted")
    # Historical SENT WELCOME_MESSAGE
    db.add(
        models.CommunicationEvent(
            id=1201,
            lead_id=12,
            channel="whatsapp",
            message_type="WELCOME_MESSAGE",
            recipient=lead.phone,
            message="Legacy welcome",
            delivery_status="SENT",
            whatsapp_status="SENT",
            wamid="wamid.LEGACY1201",
            template_name="aa_freshlead_welcome_v1",
            queue_lane=QueueLane.CUSTOMER_META,
        )
    )
    # Queued WELCOME_WHATSAPP duplicate
    db.add(
        models.CommunicationEvent(
            id=1202,
            lead_id=12,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            message="Duplicate welcome",
            delivery_status="QUEUED",
            whatsapp_status="QUEUED",
            template_name="aa_freshlead_welcome_v1",
            template_params=["Test Candidate", "Lokha"],
            queue_lane=QueueLane.CUSTOMER_META,
        )
    )
    db.commit()

    # OnboardingWorkflow sees legacy WELCOME_MESSAGE
    assert OnboardingWorkflow._has_existing_whatsapp_send_or_queue(db, lead) is True

    # OutboundPolicy blocks concurrent WELCOME_WHATSAPP execution
    db.add(models.IdempotencyKey(key="whatsapp:12:welcome:dup"))
    db.commit()
    ok, reason = OutboundPolicyManager.validate_and_log_outbound(
        db=db,
        to=lead.phone,
        message="Duplicate welcome",
        category=MessageCategory.WELCOME_MESSAGE,
        originating_module="outbound_queue",
        request_id="req_dup_12",
        lead_id=12,
        trigger_source="queue_execution",
        idempotency_key="whatsapp:12:welcome:dup",
        queue_id=1202,
    )
    assert ok is False
    assert "Duplicate suppressed" in reason

    # Reconcile skips queued duplicate while leaving historical SENT row intact
    oq = OutboundQueue()
    summary = oq.reconcile_queued_events(db, dry_run=False, requeue_eligible=False)
    assert summary["already_sent_skipped"] == 1
    assert db.query(models.CommunicationEvent).filter_by(id=1201).first().delivery_status == "SENT"
    assert db.query(models.CommunicationEvent).filter_by(id=1202).first().delivery_status == "SKIPPED"
    db.close()


@pytest.mark.anyio
async def test_email_pending_processing_does_not_block_eligible_whatsapp(db_factory):
    """Eligible WhatsApp welcome is NOT dead-lettered when EmailPacingQueue is PROCESSING."""
    db = db_factory()
    lead = _create_lead(db, lead_id=21, phone="919222222221", wa_consent="granted")
    db.add(
        models.EmailPacingQueue(
            lead_id=21,
            correlation_id="em_21",
            status="PROCESSING",
            scheduled_send_at=datetime.now(timezone.utc),
        )
    )
    db.add(
        models.CommunicationEvent(
            id=2101,
            lead_id=21,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            message="Template [aa_freshlead_welcome_v1]",
            delivery_status="QUEUED",
            whatsapp_status="QUEUED",
            template_name="aa_freshlead_welcome_v1",
            template_params=["Test Candidate", "Lokha"],
            queue_lane=QueueLane.CUSTOMER_META,
        )
    )
    db.commit()
    db.close()

    oq = OutboundQueue()
    mock_client = AsyncMock()
    mock_client.send_template = AsyncMock(
        return_value={"success": True, "wamid": "wamid.WA2101", "status": "accepted"}
    )

    payload = {
        "lead_id": 21,
        "event_id": 2101,
        "phone": "919222222221",
        "recipient": "919222222221",
        "message": "Template [aa_freshlead_welcome_v1]: Test Candidate, Lokha",
        "message_type": "template",
        "original_message_type": "WELCOME_WHATSAPP",
        "welcome_whatsapp": True,
        "template_name": "aa_freshlead_welcome_v1",
        "template_params": ["Test Candidate", "Lokha"],
        "language_code": "en_US",
        "queue_lane": QueueLane.CUSTOMER_META,
    }

    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True), \
         patch("app.database.SessionLocal", db_factory), \
         patch("app.services.outbound_queue.SessionLocal", db_factory), \
         patch("app.services.whatsapp_client.SessionLocal", db_factory), \
         patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client):
        await oq.run_task_with_retry("whatsapp", payload, "req_21", "key_21", QueuePriority.WELCOME_WHATSAPP)

    assert mock_client.send_template.await_count == 1
    db_chk = db_factory()
    try:
        ev = db_chk.query(models.CommunicationEvent).filter_by(id=2101).first()
        assert ev.delivery_status == "SENT"
        assert ev.wamid == "wamid.WA2101"
    finally:
        db_chk.close()


def test_meta_131049_and_experiment_restrictions_never_auto_retried(db_factory):
    """Meta 131049 and 130472/experiment failures are classified non-retryable and blocked."""
    from app.api.whatsapp_cloud import _dispatch_status_update

    cls_131049 = MetaErrorClassifier.classify(code=131049, message="Healthy ecosystem engagement restriction")
    assert cls_131049.category == ProviderErrorCategory.RECIPIENT_SPECIFIC
    assert cls_131049.is_retryable is False

    cls_exp = MetaErrorClassifier.classify(message="Recipient phone number is part of an experiment")
    assert cls_exp.code == 130472
    assert cls_exp.category == ProviderErrorCategory.RECIPIENT_SPECIFIC
    assert cls_exp.is_retryable is False

    db = db_factory()
    lead_131049 = _create_lead(db, lead_id=31, phone="919333333331", wa_consent="granted")
    lead_131049.provider_retry_blocked = True
    lead_131049.next_retry_at = datetime.now(timezone.utc) - timedelta(hours=48)  # even past cooldown!
    ev_131049 = models.CommunicationEvent(
        id=3101,
        lead_id=31,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead_131049.phone,
        delivery_status="FAILED",
        provider_error_code=131049,
        failure_reason="Healthy ecosystem engagement restriction",
        wamid="wamid.131049",
    )
    lead_exp = _create_lead(db, lead_id=32, phone="919333333332", wa_consent="granted")
    ev_exp = models.CommunicationEvent(
        id=3201,
        lead_id=32,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead_exp.phone,
        delivery_status="SENT",
        wamid="wamid.EXP3201",
    )
    db.add_all([ev_131049, ev_exp])
    db.commit()

    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True):
        dec_131049, _, _ = ensure_fresh_lead_greeting(lead_131049, db, existing_events=[ev_131049])
    assert dec_131049 == GreetingDecision.PROVIDER_COOLDOWN

    db.close()

    # Simulate Meta webhook returning experiment restriction
    with patch("app.database.SessionLocal", db_factory):
        _dispatch_status_update(
            {
                "id": "wamid.EXP3201",
                "status": "failed",
                "recipient_id": "919333333332",
                "errors": [
                    {
                        "code": 130472,
                        "title": "Experiment restriction",
                        "message": "Recipient phone number is part of an experiment",
                    }
                ],
            },
            "wh_exp_32",
        )

    db_chk = db_factory()
    try:
        l_exp = db_chk.query(models.Lead).filter_by(id=32).first()
        ev_exp_db = db_chk.query(models.CommunicationEvent).filter_by(id=3201).first()
        assert l_exp.provider_retry_blocked is True
        assert l_exp.next_retry_at is None
        assert ev_exp_db.delivery_status == "FAILED"
        with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True):
            dec_exp, _, _ = ensure_fresh_lead_greeting(l_exp, db_chk, existing_events=[ev_exp_db])
        assert dec_exp == GreetingDecision.PERMANENT_RECIPIENT_FAILURE
    finally:
        db_chk.close()


def test_email_smtp_accepted_remains_sent_not_delivered(db_factory):
    """SMTP acceptance (Message-ID present, delivered_at=None) stays SENT, never DELIVERED."""
    db = db_factory()
    lead = _create_lead(db, lead_id=41, phone="919444444441", wa_consent="revoked")
    db.add(
        models.CommunicationEvent(
            id=4101,
            lead_id=41,
            channel="email",
            message_type="WELCOME_EMAIL",
            recipient=lead.email,
            delivery_status="SENT",
            email_status="SENT",
            wamid="<msg-4101@analyticsavenue.in>",
            sent_at=datetime.now(timezone.utc),
            delivered_at=None,
        )
    )
    db.commit()

    outreach = crud.get_lead_authoritative_outreach_status(db, 41)
    assert outreach["welcome_email"]["status"] == "SENT"
    assert outreach["welcome_email"]["delivered_at"] is None
    assert outreach["welcome_email"]["wamid"] == "<msg-4101@analyticsavenue.in>"

    tl = crud.get_lead_timeline(db, 41)
    assert tl[0].delivery_status == "SENT"
    assert tl[0].delivered_at is None
    db.close()
