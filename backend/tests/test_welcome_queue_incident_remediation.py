"""
Controlled-lead tests for the WhatsApp Welcome Template Queue Incident Remediation.

Covers:
1. Pre-dispatch consent rejection (CONSENT_REVOKED_OR_DENIED) releases the 300s
   pacing cooldown so eligible leads behind it are NOT stalled, marks the
   CommunicationEvent SUPPRESSED with suppression_reason, and clears sent_at.
2. Push-time policy suppression updates pre-existing QUEUED CommunicationEvent.
3. task_type="whatsapp_template" enforces OutboundPolicyManager and marks SUPPRESSED.
4. Opt-out overrides previously granted consent (OPTED_OUT).
5. Missing consent fails closed as SUPPRESSED (never fabricated as granted).
6. Queue audit snapshot, get_lead_timeline, and get_lead_authoritative_outreach_status
   distinguish LIVE_QUEUED vs STALE_QUEUED.
7. Eligible welcome message dispatches via aa_freshlead_welcome_v1 (en_US), persists
   wamid, prevents duplicates, and updates SENT -> DELIVERED -> READ via webhook.
8. Reconcile endpoint logic evaluates every queued task independently in dry-run and
   apply modes without marking unsent rows SENT or sending to ineligible leads.
9. Meta account quality RED throttles non-P0 customer dispatches.
10. Structured QUEUE_TRANSITION logs emitted on transitions.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models
from app.config import settings
from app.database import Base
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority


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


def _make_lead(
    db,
    *,
    lead_id: int,
    name: str,
    phone: str,
    status: str = "Fresh",
    opted_out: bool = False,
    marketing_opted_out: bool = False,
    historical_import: bool = False,
    whatsapp_consent: str = "none",  # "granted" | "revoked" | "none"
):
    lead = models.Lead(
        id=lead_id,
        lead_id=f"crm_{lead_id}",
        name=name,
        phone=phone,
        status=status,
        opted_out=opted_out,
        marketing_opted_out=marketing_opted_out,
        historical_import=historical_import,
        welcome_whatsapp_sent=False,
    )
    db.add(lead)
    db.flush()

    now = datetime.now(timezone.utc)
    if whatsapp_consent == "granted":
        db.add(
            models.LeadConsentRecord(
                lead_id=lead_id,
                channel="whatsapp",
                consent_granted=True,
                consent_source="web_consent_portal",
                consent_timestamp=now - timedelta(hours=1),
                evidence_reference=f"test_proof_{lead_id}",
                recorded_by="test_suite",
            )
        )
    elif whatsapp_consent == "revoked":
        db.add(
            models.LeadConsentRecord(
                lead_id=lead_id,
                channel="whatsapp",
                consent_granted=False,
                consent_source="web_consent_portal",
                consent_timestamp=now - timedelta(hours=2),
                revoked_at=now - timedelta(minutes=30),
                evidence_reference=f"test_revoke_{lead_id}",
                recorded_by="test_suite",
            )
        )
    db.commit()
    db.refresh(lead)
    return lead


def _make_queued_welcome_event(
    db,
    *,
    event_id: int,
    lead_id: int,
    phone: str,
    template_name: str = "aa_freshlead_welcome_v1",
    message_type: str = "WELCOME_WHATSAPP",
    template_params=None,
    wamid=None,
):
    ev = models.CommunicationEvent(
        id=event_id,
        lead_id=lead_id,
        channel="whatsapp",
        message_type=message_type,
        recipient=phone,
        message=f"Template [{template_name}]",
        delivery_status="QUEUED",
        whatsapp_status="QUEUED",
        template_name=template_name,
        template_params=template_params if template_params is not None else ["Test User", "Lokha"],
        queue_lane=QueueLane.CUSTOMER_META,
        priority=QueuePriority.WELCOME_WHATSAPP,
        wamid=wamid,
    )
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return ev


@pytest.mark.anyio
async def test_revoked_consent_releases_pacing_cooldown_and_dispatches_next_eligible(db_factory, caplog):
    """
    Reproduces the production incident (Lead 37, event 123 rejected with
    CONSENT_REVOKED_OR_DENIED followed by eligible Lead 38, event 124).

    Verifies:
    - Event 123 is marked SUPPRESSED with CONSENT_REVOKED_OR_DENIED and sent_at=None.
    - Pacing prestamp is released (does NOT enter a 300s cooldown).
    - Eligible Event 124 is selected and dispatched immediately in the same worker cycle.
    - After Event 124 IS dispatched to Meta, pacing last_send_at IS stamped.
    """
    db = db_factory()
    lead37 = _make_lead(db, lead_id=37, name="Revoked Lead", phone="919000000037", whatsapp_consent="revoked")
    ev123 = _make_queued_welcome_event(db, event_id=123, lead_id=37, phone=lead37.phone)
    lead38 = _make_lead(db, lead_id=38, name="Eligible Lead", phone="919000000038", whatsapp_consent="granted")
    ev124 = _make_queued_welcome_event(db, event_id=124, lead_id=38, phone=lead38.phone, template_params=["Eligible Lead", "Lokha"])
    db.close()

    oq = OutboundQueue()
    oq.running = True
    oq._paused = False

    payload_37 = {
        "lead_id": 37,
        "event_id": 123,
        "phone": "919000000037",
        "recipient": "919000000037",
        "message": "Template [aa_freshlead_welcome_v1]: Revoked Lead, Lokha",
        "message_type": "template",
        "original_message_type": "WELCOME_WHATSAPP",
        "message_category": "WELCOME_MESSAGE",
        "welcome_whatsapp": True,
        "template_name": "aa_freshlead_welcome_v1",
        "template_params": ["Revoked Lead", "Lokha"],
        "language_code": "en_US",
        "queue_lane": QueueLane.CUSTOMER_META,
    }
    payload_38 = {
        "lead_id": 38,
        "event_id": 124,
        "phone": "919000000038",
        "recipient": "919000000038",
        "message": "Template [aa_freshlead_welcome_v1]: Eligible Lead, Lokha",
        "message_type": "template",
        "original_message_type": "WELCOME_WHATSAPP",
        "message_category": "WELCOME_MESSAGE",
        "welcome_whatsapp": True,
        "template_name": "aa_freshlead_welcome_v1",
        "template_params": ["Eligible Lead", "Lokha"],
        "language_code": "en_US",
        "queue_lane": QueueLane.CUSTOMER_META,
    }
    oq._customer_queue.append((QueuePriority.WELCOME_WHATSAPP, 1, "whatsapp", payload_37, "req_37", "key_37"))
    oq._customer_queue.append((QueuePriority.WELCOME_WHATSAPP, 2, "whatsapp", payload_38, "req_38", "key_38"))
    oq._customer_event.set()

    mock_client = AsyncMock()
    mock_client.send_template = AsyncMock(
        return_value={"success": True, "wamid": "wamid.TEST124", "status": "accepted"}
    )

    with caplog.at_level(logging.INFO), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True), \
         patch.object(settings, "WHATSAPP_SEND_INTERVAL_SECONDS", 300), \
         patch("app.database.SessionLocal", db_factory), \
         patch("app.services.outbound_queue.SessionLocal", db_factory), \
         patch("app.services.whatsapp_client.SessionLocal", db_factory), \
         patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client):

        worker = asyncio.create_task(oq._customer_worker())
        for _ in range(40):
            if len(oq._customer_queue) == 0 and mock_client.send_template.await_count == 1:
                break
            await asyncio.sleep(0.05)
        oq.running = False
        oq._customer_event.set()
        await worker

    # Assert Meta was called EXACTLY ONCE — only for Lead 38
    assert mock_client.send_template.await_count == 1
    assert mock_client.send_template.call_args.kwargs["to"] == "919000000038"
    assert mock_client.send_template.call_args.kwargs["template_name"] == "aa_freshlead_welcome_v1"

    db_chk = db_factory()
    try:
        ev123_db = db_chk.query(models.CommunicationEvent).filter_by(id=123).first()
        ev124_db = db_chk.query(models.CommunicationEvent).filter_by(id=124).first()
        pstate = db_chk.query(models.WhatsAppPacingState).filter_by(id=1).first()

        assert ev123_db.delivery_status == "SUPPRESSED"
        assert ev123_db.whatsapp_status == "SUPPRESSED"
        assert "CONSENT_REVOKED_OR_DENIED" in (ev123_db.suppression_reason or "")
        assert "CONSENT_REVOKED_OR_DENIED" in (ev123_db.failure_reason or "")
        assert ev123_db.sent_at is None
        assert ev123_db.wamid is None

        assert ev124_db.delivery_status == "SENT"
        assert ev124_db.wamid == "wamid.TEST124"
        assert ev124_db.sent_at is not None

        assert pstate is not None and pstate.last_send_at is not None
    finally:
        db_chk.close()

    logs = [r.message for r in caplog.records]
    assert any("CUSTOMER_META_PACING_RELEASED" in m for m in logs)
    assert any("QUEUE_TRANSITION" in m and "to=SUPPRESSED" in m and "event_id=123" in m for m in logs)
    assert not any("CUSTOMER_META_WAITING_FOR_PACING" in m for m in logs)


def test_push_time_policy_rejection_updates_existing_queued_event(db_factory):
    """OutboundQueue.push() updates pre-existing QUEUED event when policy rejects."""
    db = db_factory()
    lead = _make_lead(db, lead_id=201, name="No Consent", phone="919000000201", whatsapp_consent="none")
    ev = _make_queued_welcome_event(db, event_id=2001, lead_id=201, phone=lead.phone)
    db.close()

    oq = OutboundQueue()
    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True), \
         patch("app.services.outbound_queue.SessionLocal", db_factory):
        pushed = oq.push(
            "whatsapp",
            {
                "lead_id": 201,
                "event_id": 2001,
                "phone": "919000000201",
                "message": "Template [aa_freshlead_welcome_v1]",
                "welcome_whatsapp": True,
                "template_name": "aa_freshlead_welcome_v1",
                "template_params": ["No Consent", "Lokha"],
            },
            request_id="req_push_201",
            priority=QueuePriority.WELCOME_WHATSAPP,
        )

    assert pushed is False
    db_chk = db_factory()
    try:
        ev_db = db_chk.query(models.CommunicationEvent).filter_by(id=2001).first()
        assert ev_db.delivery_status == "SUPPRESSED"
        assert ev_db.suppression_reason
        assert ev_db.sent_at is None
    finally:
        db_chk.close()


@pytest.mark.anyio
async def test_whatsapp_template_task_type_policy_suppression_persists_reason(db_factory):
    """task_type='whatsapp_template' is validated by OutboundPolicyManager too."""
    db = db_factory()
    lead = _make_lead(db, lead_id=301, name="Opted Out", phone="919000000301", opted_out=True, whatsapp_consent="granted")
    _make_queued_welcome_event(db, event_id=3001, lead_id=301, phone=lead.phone)
    db.close()

    oq = OutboundQueue()
    payload = {
        "lead_id": 301,
        "event_id": 3001,
        "phone": "919000000301",
        "message": "Template [aa_freshlead_welcome_v1]",
        "message_type": "template",
        "welcome_whatsapp": True,
        "template_name": "aa_freshlead_welcome_v1",
        "template_params": ["Opted Out", "Lokha"],
    }
    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True), \
         patch("app.services.outbound_queue.SessionLocal", db_factory):
        await oq.run_task_with_retry("whatsapp_template", payload, "req_tmpl_301", "key_tmpl_301", QueuePriority.WELCOME_WHATSAPP)

    db_chk = db_factory()
    try:
        ev_db = db_chk.query(models.CommunicationEvent).filter_by(id=3001).first()
        assert ev_db.delivery_status == "OPTED_OUT"
        assert "OPTED_OUT" in (ev_db.suppression_reason or "").upper()
        assert ev_db.sent_at is None
    finally:
        db_chk.close()


def test_reconcile_queued_events_independent_eligibility_and_stale_vs_live(db_factory):
    """
    Reconcile checks every queued event independently:
    - Live eligible in memory -> eligible_live (left untouched)
    - Stale eligible not in memory -> eligible_stale_requeue (dry-run reports it; never marks SENT)
    - Revoked consent -> SUPPRESSED with CONSENT_REVOKED_OR_DENIED
    - Missing consent -> SUPPRESSED with CONSENT_EVIDENCE_UNAVAILABLE_PENDING_REVIEW
    - Opted out (even with consent grant) -> OPTED_OUT
    - Already has wamid -> reconciled to SENT (no resend!)
    - Invalid phone -> SUPPRESSED with INVALID_PHONE
    """
    db = db_factory()
    # 1. Live eligible
    l1 = _make_lead(db, lead_id=401, name="Live Ok", phone="919000000401", whatsapp_consent="granted")
    _make_queued_welcome_event(db, event_id=4001, lead_id=401, phone=l1.phone, template_params=["Live Ok", "Lokha"])
    # 2. Stale eligible
    l2 = _make_lead(db, lead_id=402, name="Stale Ok", phone="919000000402", whatsapp_consent="granted")
    _make_queued_welcome_event(db, event_id=4002, lead_id=402, phone=l2.phone, template_params=["Stale Ok", "Lokha"])
    # 3. Revoked consent
    l3 = _make_lead(db, lead_id=403, name="Revoked", phone="919000000403", whatsapp_consent="revoked")
    _make_queued_welcome_event(db, event_id=4003, lead_id=403, phone=l3.phone)
    # 4. Missing consent
    l4 = _make_lead(db, lead_id=404, name="Missing Consent", phone="919000000404", whatsapp_consent="none")
    _make_queued_welcome_event(db, event_id=4004, lead_id=404, phone=l4.phone)
    # 5. Opted out overriding consent grant
    l5 = _make_lead(db, lead_id=405, name="Opted Out", phone="919000000405", opted_out=True, whatsapp_consent="granted")
    _make_queued_welcome_event(db, event_id=4005, lead_id=405, phone=l5.phone)
    # 6. Existing wamid
    l6 = _make_lead(db, lead_id=406, name="Has Wamid", phone="919000000406", whatsapp_consent="granted")
    _make_queued_welcome_event(db, event_id=4006, lead_id=406, phone=l6.phone, wamid="wamid.ALREADY_SENT")
    # 7. Invalid phone
    l7 = _make_lead(db, lead_id=407, name="Bad Phone", phone="123", whatsapp_consent="granted")
    _make_queued_welcome_event(db, event_id=4007, lead_id=407, phone="123")

    oq = OutboundQueue()
    # Only event 4001 is genuinely in the in-memory queue
    oq._customer_queue.append((QueuePriority.WELCOME_WHATSAPP, 1, "whatsapp", {"event_id": 4001, "lead_id": 401}, "r1", "k1"))

    # Verify timeline & outreach status distinguish LIVE_QUEUED vs STALE_QUEUED
    with patch("app.services.outbound_queue.get_outbound_queue", return_value=oq):
        tl_live = crud.get_lead_timeline(db, 401)
        tl_stale = crud.get_lead_timeline(db, 402)
        os_live = crud.get_lead_authoritative_outreach_status(db, 401)
        os_stale = crud.get_lead_authoritative_outreach_status(db, 402)

    assert tl_live[0].queue_state == "LIVE_QUEUED"
    assert os_live["welcome_whatsapp"]["queue_state"] == "LIVE_QUEUED"
    assert tl_stale[0].queue_state == "STALE_QUEUED"
    assert os_stale["welcome_whatsapp"]["queue_state"] == "STALE_QUEUED"

    # Dry-run audit (no DB mutations)
    dry = oq.reconcile_queued_events(db, dry_run=True, requeue_eligible=False)
    assert dry["total_inspected"] == 7
    assert dry["live_queued"] == 1
    assert dry["stale_queued"] == 6
    assert dry["eligible"] == 2
    assert dry["wamid_reconciled_sent"] == 1
    assert dry["opted_out"] == 1
    assert dry["suppressed"] == 2
    assert dry["failed_validation"] == 1
    assert db.query(models.CommunicationEvent).filter_by(id=4003).first().delivery_status == "QUEUED"

    # Apply reconciliation (no requeue yet -> only suppresses ineligible & reconciles wamid)
    applied = oq.reconcile_queued_events(db, dry_run=False, requeue_eligible=False)
    assert applied["total_inspected"] == 7
    assert db.query(models.CommunicationEvent).filter_by(id=4001).first().delivery_status == "QUEUED"
    assert db.query(models.CommunicationEvent).filter_by(id=4002).first().delivery_status == "QUEUED"
    assert db.query(models.CommunicationEvent).filter_by(id=4003).first().delivery_status == "SUPPRESSED"
    assert db.query(models.CommunicationEvent).filter_by(id=4004).first().delivery_status == "SUPPRESSED"
    assert db.query(models.CommunicationEvent).filter_by(id=4005).first().delivery_status == "OPTED_OUT"
    assert db.query(models.CommunicationEvent).filter_by(id=4006).first().delivery_status == "SENT"
    assert db.query(models.CommunicationEvent).filter_by(id=4007).first().delivery_status == "SUPPRESSED"

    db.close()


def test_webhook_status_updates_sent_delivered_read_and_claim_blocks_suppressed(db_factory):
    """Verify claim rejects SUPPRESSED and webhook progresses SENT -> DELIVERED -> READ."""
    from app.api.whatsapp_cloud import _dispatch_status_update

    db = db_factory()
    lead = _make_lead(db, lead_id=501, name="Webhook Lead", phone="919000000501", whatsapp_consent="granted")
    ev_supp = _make_queued_welcome_event(db, event_id=5001, lead_id=501, phone=lead.phone)
    ev_supp.delivery_status = "SUPPRESSED"
    ev_supp.suppression_reason = "CONSENT_REVOKED_OR_DENIED"
    ev_sent = _make_queued_welcome_event(db, event_id=5002, lead_id=501, phone=lead.phone, wamid="wamid.HOOK5002")
    ev_sent.delivery_status = "SENT"
    db.commit()

    claimed, _, reason = crud.claim_communication_event_for_send(db, 5001, "worker_test")
    assert claimed is False
    assert reason == "terminal_suppressed"
    db.close()

    with patch("app.database.SessionLocal", db_factory):
        _dispatch_status_update({"id": "wamid.HOOK5002", "status": "delivered", "recipient_id": "919000000501"}, "wh_deliv")
        _dispatch_status_update({"id": "wamid.HOOK5002", "status": "read", "recipient_id": "919000000501"}, "wh_read")

    db_chk = db_factory()
    try:
        ev = db_chk.query(models.CommunicationEvent).filter_by(id=5002).first()
        assert ev.delivery_status == "READ"
        assert ev.delivered_at is not None
        assert ev.read_at is not None
    finally:
        db_chk.close()


@pytest.mark.anyio
async def test_meta_quality_red_throttles_non_p0_worker(db_factory, caplog):
    """MetaAccountState.quality_rating == 'RED' throttles non-P0 sends."""
    db = db_factory()
    _make_lead(db, lead_id=601, name="Throttle Lead", phone="919000000601", whatsapp_consent="granted")
    _make_queued_welcome_event(db, event_id=6001, lead_id=601, phone="919000000601")
    db.add(models.MetaAccountState(id=1, quality_rating="RED"))
    db.commit()
    db.close()

    oq = OutboundQueue()
    oq.running = True
    oq._customer_queue.append(
        (QueuePriority.WELCOME_WHATSAPP, 1, "whatsapp", {"lead_id": 601, "event_id": 6001, "phone": "919000000601", "message_type": "template", "welcome_whatsapp": True, "template_name": "aa_freshlead_welcome_v1"}, "req_red", "key_red")
    )

    with caplog.at_level(logging.WARNING), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True), \
         patch("app.services.outbound_queue.SessionLocal", db_factory), \
         patch.object(oq, "_bounded_run", new_callable=AsyncMock) as mock_run:
        worker = asyncio.create_task(oq._customer_worker())
        await asyncio.sleep(0.15)
        oq.running = False
        oq._customer_event.set()
        await worker

    assert mock_run.await_count == 0
    assert len(oq._customer_queue) == 1
    assert any("CUSTOMER_META_QUALITY_THROTTLED" in r.message for r in caplog.records)


@pytest.mark.anyio
async def test_consent_suppressed_from_send_whatsapp_never_becomes_dead_letter(db_factory):
    """CONSENT_SUPPRESSED raised by _send_whatsapp preserves SUPPRESSED (not DEAD_LETTER)."""
    db = db_factory()
    _make_lead(db, lead_id=701, name="Revoked Late", phone="919000000701", whatsapp_consent="granted")
    _make_queued_welcome_event(db, event_id=7001, lead_id=701, phone="919000000701")
    db.close()

    oq = OutboundQueue()
    payload = {
        "lead_id": 701,
        "event_id": 7001,
        "phone": "919000000701",
        "message": "Template [aa_freshlead_welcome_v1]",
        "message_type": "template",
        "welcome_whatsapp": True,
        "template_name": "aa_freshlead_welcome_v1",
        "template_params": ["Revoked Late", "Lokha"],
    }

    async def _fake_send_revoked(*args, **kwargs):
        oq._update_event_status(7001, "SUPPRESSED", error_msg="Consent suppressed: consent_revoked_or_denied", suppression_reason="consent_revoked_or_denied")
        raise ValueError("CONSENT_SUPPRESSED:consent_revoked_or_denied")

    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True), \
         patch("app.services.outbound_queue.SessionLocal", db_factory), \
         patch.object(oq, "_send_whatsapp", side_effect=_fake_send_revoked):
        await oq.run_task_with_retry("whatsapp", payload, "req_701", "key_701", QueuePriority.WELCOME_WHATSAPP)

    db_chk = db_factory()
    try:
        ev = db_chk.query(models.CommunicationEvent).filter_by(id=7001).first()
        assert ev.delivery_status == "SUPPRESSED"
        assert ev.suppression_reason == "consent_revoked_or_denied"
        assert ev.sent_at is None
    finally:
        db_chk.close()


def test_catchup_recovery_does_not_mark_sent_from_stale_sent_at_without_wamid(db_factory):
    """Stale sent_at without wamid must NOT cause catchup recovery to mark an event SENT."""
    from app.services.catchup_campaign_service import CatchupCampaignService

    db = db_factory()
    lead = _make_lead(db, lead_id=801, name="Stale SentAt", phone="919000000801", whatsapp_consent="granted")
    ev = _make_queued_welcome_event(db, event_id=8001, lead_id=801, phone=lead.phone, template_params=["Stale SentAt", "Lokha"])
    ev.message_version = "catchup_test_cid"
    ev.sent_at = datetime.now(timezone.utc) - timedelta(hours=1)
    ev.wamid = None
    db.commit()

    oq = OutboundQueue()
    with patch.object(settings, "CATCHUP_CAMPAIGN_ENABLED", True), \
         patch("app.services.outbound_queue.SessionLocal", db_factory):
        res = CatchupCampaignService.recover_queued_events(db, oq, campaign_id="test_cid", limit=10)

    ev_after = db.query(models.CommunicationEvent).filter_by(id=8001).first()
    assert ev_after.delivery_status != "SENT"
    assert res["recovered_wa"] == 1
    db.close()

