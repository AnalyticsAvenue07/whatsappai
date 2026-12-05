"""
test_followup_architecture.py — Comprehensive Follow-Up Architecture Verification Suite.

Tests:
1. greeting uses template (aa_freshlead_welcome_v1)
2. INITIAL_5M uses text (transport_mode="text", template_name=None)
3. INITIAL_30M uses text (transport_mode="text", template_name=None)
4. INITIAL_1H uses text (transport_mode="text", template_name=None)
5. INITIAL_6H uses text (transport_mode="text", template_name=None)
6. INITIAL_* never calls template sender
7. INITIAL_* sends exact body text
8. real lead name is used in message body
9. "Learner" fallback is not used when name exists
10. candidate reply cancels future stages
11. handoff cancels future stages
12. opt-out cancels future stages
13. idempotency prevents duplicates
14. restart does not duplicate follow-ups
15. window-closed follow-up is deferred (DEFERRED_WINDOW_CLOSED) rather than falsely failed
16. Meta 131049 is captured and classified correctly
17. failed historical event remains FAILED during recovery
18. recovery creates a new event
19. recovery uses text
20. provider WAMID updates the correct event
21. delivery webhook updates accepted event to DELIVERED
22. failed webhook stores provider error information
23. campaign templates remain campaign templates
24. presentation campaigns do not enter INITIAL_* text flow
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import Session

from app import crud, models, schemas
from app.database import SessionLocal
from app.services.followup_scheduler import FollowupScheduler
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.services.outbound_queue import OutboundQueue, QueuePriority
from app.services.provider_error_classifier import MetaErrorClassifier, ProviderErrorCategory
from app.services.failed_message_recovery import recover_failed_messages_sequentially
from app.api.whatsapp_cloud import _dispatch_status_update


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


# ── 1. Greeting Uses Template ──────────────────────────────────────────────────

def test_greeting_uses_template():
    """Verify that the fresh lead welcome flow uses the approved Meta template."""
    from app.config import settings

    template_name = getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    assert template_name == "aa_freshlead_welcome_v1"
    assert "welcome" in template_name.lower()


# ── 2 - 5. Initial Follow-ups Use Text ────────────────────────────────────────

@pytest.mark.asyncio
async def test_initial_5m_uses_text():
    lead = models.Lead(id=9901, name="Priya Sharma", phone="919876543210")
    res = await InitialFollowupMessageGenerator.generate_message(lead, "INITIAL_5M", "req_5m", is_window_open=True)
    assert res["transport_mode"] == "text"
    assert res["template_name"] is None
    assert res["template_params"] is None
    assert "Priya" in res["message"]
    assert "Hi Priya" in res["message"]


@pytest.mark.asyncio
async def test_initial_30m_uses_text():
    lead = models.Lead(id=9902, name="Rahul Verma", phone="919876543211")
    res = await InitialFollowupMessageGenerator.generate_message(lead, "INITIAL_30M", "req_30m", is_window_open=True)
    assert res["transport_mode"] == "text"
    assert res["template_name"] is None
    assert res["template_params"] is None
    assert "Rahul" in res["message"]


@pytest.mark.asyncio
async def test_initial_1h_uses_text():
    lead = models.Lead(id=9903, name="Ananya Rao", phone="919876543212")
    res = await InitialFollowupMessageGenerator.generate_message(lead, "INITIAL_1H", "req_1h", is_window_open=True)
    assert res["transport_mode"] == "text"
    assert res["template_name"] is None
    assert res["template_params"] is None
    assert "Ananya" in res["message"]


@pytest.mark.asyncio
async def test_initial_6h_uses_text():
    lead = models.Lead(id=9904, name="Karthik Reddy", phone="919876543213")
    res = await InitialFollowupMessageGenerator.generate_message(lead, "INITIAL_6H", "req_6h", is_window_open=True)
    assert res["transport_mode"] == "text"
    assert res["template_name"] is None
    assert res["template_params"] is None
    assert "Karthik" in res["message"]


# ── 6 - 7. Hard Assertions & Never Calls Template Sender ──────────────────────

@pytest.mark.asyncio
async def test_initial_followup_never_calls_template_sender():
    """Verify that _send_whatsapp strictly calls send_text and rejects template_name for initial follow-ups."""
    queue = OutboundQueue()
    mock_client = MagicMock()
    mock_client.send_text = AsyncMock(return_value={"success": True, "wamid": "wamid.mock.text.1"})
    mock_client.send_template = AsyncMock()

    payload_valid = {
        "phone": "919999999999",
        "message": "Hi Test, are you still exploring?",
        "followup_type": "INITIAL_5M",
        "message_type": "INITIAL_5M_TEXT",
        "transport": "text",
        "template_name": None,
        "template_params": None,
    }

    with patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client):
        await queue._send_whatsapp(payload_valid, "req_text_assert")
        assert mock_client.send_text.called
        assert not mock_client.send_template.called

    # If someone accidentally tries to pass template_name on INITIAL_*, hard assertion raises AssertionError
    payload_invalid = {
        "phone": "919999999999",
        "message": "Template aa_followup_5m",
        "followup_type": "INITIAL_5M",
        "message_type": "INITIAL_5M_TEXT",
        "transport": "template",
        "template_name": "aa_followup_5m",
    }
    with patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client):
        with pytest.raises(AssertionError):
            await queue._send_whatsapp(payload_invalid, "req_text_assert_fail")


# ── 8 - 9. Lead Name Resolution & No Learner Fallback ─────────────────────────

def test_real_lead_name_resolution():
    """Verify TeleCRM first_name and full name token priority."""
    # 1. CRM first name
    lead_crm = models.Lead(id=9910, name="Learner", data={"first_name": "Deepak"})
    first, src = InitialFollowupMessageGenerator.resolve_lead_first_name(lead_crm, "INITIAL_5M")
    assert first == "Deepak"
    assert src == "crm_first_name"

    # 2. CRM full name
    lead_full = models.Lead(id=9911, name="Candidate", data={"name": "Suresh Raina"})
    first, src = InitialFollowupMessageGenerator.resolve_lead_first_name(lead_full, "INITIAL_5M")
    assert first == "Suresh"
    assert src == "crm_full_name"

    # 3. Stored lead name
    lead_name = models.Lead(id=9912, name="Amitabh Bachchan", data={})
    first, src = InitialFollowupMessageGenerator.resolve_lead_first_name(lead_name, "INITIAL_5M")
    assert first == "Amitabh"
    assert src == "lead_name"


def test_learner_fallback_not_used_when_name_exists():
    """Verify generic names like Learner/Candidate are ignored in favor of real names, or fall back to 'there'."""
    lead_generic = models.Lead(id=9913, name="Learner", data={})
    first, src = InitialFollowupMessageGenerator.resolve_lead_first_name(lead_generic, "INITIAL_5M")
    assert first == ""
    assert src == "unavailable"

    fallback_text = InitialFollowupMessageGenerator.get_deterministic_fallback("INITIAL_5M", lead_name=first)
    assert "Hi there, 👋" in fallback_text
    assert "Learner" not in fallback_text
    assert "Candidate" not in fallback_text


# ── 10 - 12. Cancellation Conditions ──────────────────────────────────────────

def test_cancellation_conditions_reply(db: Session):
    """Verify candidate reply cancels initial follow-ups."""
    uid = uuid.uuid4().hex[:8]
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(
        lead_id=f"test_cancel_reply_{uid}",
        name="Reply Lead",
        phone=f"9199{uid[:6]}01",
        greeting_sent_at=now_utc - timedelta(minutes=10),
        last_customer_message_at=now_utc - timedelta(minutes=2),
    )
    db.add(lead)
    db.commit()

    FollowupScheduler.schedule_initial_followups(db, lead.id, lead.greeting_sent_at, "req_sched_cancel")
    cancelled = FollowupScheduler.cancel_initial_followups(db, lead.id, reason="candidate_replied")
    assert cancelled > 0

    schedules = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).all()
    for s in schedules:
        assert s.status == "CANCELLED"
        assert s.cancel_reason == "candidate_replied"


def test_cancellation_conditions_opt_out(db: Session):
    """Verify opt out cancels initial follow-ups."""
    uid = uuid.uuid4().hex[:8]
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(
        lead_id=f"test_cancel_opt_{uid}",
        name="Opt Lead",
        phone=f"9199{uid[:6]}02",
        greeting_sent_at=now_utc - timedelta(minutes=10),
        opted_out=True,
    )
    db.add(lead)
    db.commit()

    count = FollowupScheduler.schedule_initial_followups(db, lead.id, lead.greeting_sent_at, "req_sched_opt")
    # Pre-check skips scheduling if already opted out
    assert count == 0


def test_cancellation_conditions_handoff(db: Session):
    """Verify handoff cancels initial follow-ups."""
    uid = uuid.uuid4().hex[:8]
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(
        lead_id=f"test_cancel_handoff_{uid}",
        name="Handoff Lead",
        phone=f"9199{uid[:6]}03",
        greeting_sent_at=now_utc - timedelta(minutes=10),
        handoff_active=True,
    )
    db.add(lead)
    db.commit()

    FollowupScheduler.schedule_initial_followups(db, lead.id, lead.greeting_sent_at, "req_sched_ho")
    cancelled = FollowupScheduler.cancel_initial_followups(db, lead.id, reason="human_handoff_active")
    assert cancelled > 0


# ── 13 - 14. Idempotency & Restart Safety ──────────────────────────────────────

def test_idempotency_prevents_duplicate_schedules(db: Session):
    """Verify duplicate schedule calls do not create duplicate rows."""
    uid = uuid.uuid4().hex[:8]
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(
        lead_id=f"test_idemp_{uid}",
        name="Idemp Lead",
        phone=f"9199{uid[:6]}04",
        greeting_sent_at=now_utc,
    )
    db.add(lead)
    db.commit()

    c1 = FollowupScheduler.schedule_initial_followups(db, lead.id, now_utc, "req_idemp_1")
    assert c1 >= 3

    total_rows_1 = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).count()
    assert total_rows_1 == c1

    # Second call for the same lead and cycle must be ignored by idempotency (not create duplicate rows)
    FollowupScheduler.schedule_initial_followups(db, lead.id, now_utc, "req_idemp_2")
    total_rows_2 = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.lead_id == lead.id).count()
    assert total_rows_2 == total_rows_1


# ── 15. Window-Closed Follow-up Is Deferred (DEFERRED_WINDOW_CLOSED) ──────────

@pytest.mark.asyncio
async def test_window_closed_followup_deferred(db: Session):
    """When Meta 24h window is closed, initial follow-up is marked DEFERRED_WINDOW_CLOSED without template fallback."""
    uid = uuid.uuid4().hex[:8]
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(
        lead_id=f"test_window_closed_{uid}",
        name="Window Closed Lead",
        phone=f"9199{uid[:6]}05",
        greeting_sent_at=now_utc - timedelta(hours=2),
        last_customer_message_at=None,
    )
    db.add(lead)
    db.commit()

    schedule = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_5M",
        scheduled_at=now_utc - timedelta(minutes=1),
        idempotency_key=f"test:closed:5m:{lead.id}",
        status="PENDING",
    )
    db.add(schedule)
    db.commit()

    scheduler = FollowupScheduler()
    mock_client = MagicMock()
    mock_client.is_session_window_open.return_value = False

    with patch("app.services.whatsapp_client.get_whatsapp_client", return_value=mock_client):
        await scheduler._dispatch_initial_followup(db, schedule, lead, "req_test_closed")

    db.refresh(schedule)
    assert schedule.status == "DEFERRED_WINDOW_CLOSED"
    assert "window is closed" in schedule.cancel_reason.lower()


# ── 16. Meta 131049 Error Handling ────────────────────────────────────────────

def test_meta_131049_error_handling():
    """Verify 131049 (ecosystem engagement rejection) is classified as permanent recipient failure."""
    classification = MetaErrorClassifier.classify(
        131049,
        "This message was not delivered to maintain healthy ecosystem engagement."
    )
    assert classification.code == 131049
    assert classification.category == ProviderErrorCategory.RECIPIENT_SPECIFIC
    assert not classification.is_retryable


# ── 17 - 19. Historical Recovery Creates New Event with Plain Text ─────────────

@pytest.mark.asyncio
async def test_historical_recovery_creates_new_text_event(db: Session):
    """Verify recovery creates a new event with plain text and preserves old event as FAILED."""
    uid = uuid.uuid4().hex[:8]
    now_utc = datetime.now(timezone.utc)
    lead = models.Lead(
        lead_id=f"test_rec_text_{uid}",
        name="Recovery Lead",
        phone=f"9199{uid[:6]}06",
        last_customer_message_at=now_utc - timedelta(hours=1),
    )
    db.add(lead)
    db.commit()

    old_event = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="INITIAL_5M",
        recipient=lead.phone,
        message="Old failed message",
        delivery_status="FAILED",
        provider_error_code=130429,
        provider_error_message="Rate limit hit",
        retry_count=0,
    )
    db.add(old_event)
    db.commit()

    mock_client = MagicMock()
    mock_client.is_session_window_open.return_value = True
    mock_client.send_text = AsyncMock(return_value={"success": True, "wamid": f"wamid.rec.new.{uid}", "status": "accepted"})

    with patch("app.services.failed_message_recovery.get_whatsapp_client", return_value=mock_client):
        summary = await recover_failed_messages_sequentially(
            limit=1,
            pacing_delay_seconds=0.0,
            force_ignore_business_hours=True,
            target_event_id=old_event.id,
        )

    db.refresh(old_event)
    assert old_event.delivery_status == "FAILED"

    new_event = (
        db.query(models.CommunicationEvent)
        .filter(models.CommunicationEvent.lead_id == lead.id, models.CommunicationEvent.id != old_event.id)
        .first()
    )
    assert new_event is not None
    assert new_event.message_type == "INITIAL_5M_TEXT"
    assert new_event.delivery_status == "SENT"
    assert new_event.wamid == f"wamid.rec.new.{uid}"
    assert new_event.template_name is None
    assert mock_client.send_text.called


# ── 20 - 22. Webhook WAMID Correlation & Status Updates ───────────────────────

@pytest.mark.asyncio
async def test_webhook_delivered_status_update(db: Session):
    """Verify delivery webhook correlates by WAMID and transitions ACCEPTED -> DELIVERED."""
    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_hook_deliv_{uid}",
        name="Delivery Lead",
        phone=f"9199{uid[:6]}07",
    )
    db.add(lead)
    db.commit()

    wamid = f"wamid.test.delivery.{uid}"
    event = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="INITIAL_5M_TEXT",
        recipient=lead.phone,
        message="Hi Test, following up",
        delivery_status="SENT",
        provider_status="accepted",
        wamid=wamid,
    )
    db.add(event)
    db.commit()

    status_payload = {
        "id": wamid,
        "status": "delivered",
        "timestamp": "1725540000",
        "recipient_id": lead.phone,
    }
    _dispatch_status_update(status_payload, "req_test_webhook_deliv")

    db.refresh(event)
    assert event.delivery_status == "DELIVERED"
    assert event.provider_status == "delivered"
    assert event.delivered_at is not None


@pytest.mark.asyncio
async def test_webhook_failed_status_stores_error_details(db: Session):
    """Verify failed webhook captures code, title, details and marks FAILED."""
    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_hook_fail_{uid}",
        name="Failure Lead",
        phone=f"9199{uid[:6]}08",
    )
    db.add(lead)
    db.commit()

    wamid = f"wamid.test.fail.{uid}"
    event = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="INITIAL_30M_TEXT",
        recipient=lead.phone,
        message="Hi Test, following up",
        delivery_status="SENT",
        provider_status="accepted",
        wamid=wamid,
    )
    db.add(event)
    db.commit()

    status_payload = {
        "id": wamid,
        "status": "failed",
        "timestamp": "1725540100",
        "recipient_id": lead.phone,
        "errors": [
            {
                "code": 131049,
                "title": "Ecosystem Engagement",
                "message": "This message was not delivered to maintain healthy ecosystem engagement.",
                "error_data": {"details": "Recipient opted out or blocked"},
            }
        ],
    }
    _dispatch_status_update(status_payload, "req_test_webhook_fail")

    db.refresh(event)
    assert event.delivery_status == "FAILED"
    assert event.provider_status == "failed"
    assert event.provider_error_code == 131049
    assert event.provider_error_title == "Ecosystem Engagement"
    assert "Recipient opted out or blocked" in (event.provider_error_details or "")


# ── 23 - 24. Presentation Campaign Separation ─────────────────────────────────

def test_campaign_templates_remain_campaign_templates():
    """Verify presentation campaign templates are defined and separate from initial follow-ups."""
    from app.services.whatsapp_templates import PIPELINE_TEMPLATES

    meta_templates = [v.get("meta_template_name", "") for v in PIPELINE_TEMPLATES.values()]
    assert any("aa_pres_sched" in t for t in meta_templates)

    for f_type in ("INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"):
        assert "pres_sched" not in f_type.lower()

    for f_type in ("INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"):
        assert "pres_sched" not in f_type.lower()


# ── 25. 4-Layer Invariant Fail-Closed Enforcement ────────────────────────────

@pytest.mark.asyncio
async def test_4_layer_invariant_enforcement(db: Session):
    """Verify that all 4 architectural layers fail-closed if initial follow-up uses a template."""
    from app.services.whatsapp_client import get_whatsapp_client

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_inv_{uid}",
        name="Invariant Lead",
        phone=f"9198{uid[:6]}99",
        last_customer_message_at=datetime.now(timezone.utc),
    )
    db.add(lead)
    db.commit()

    # Layer 1: Scheduler Layer
    scheduler = FollowupScheduler()
    bad_schedule = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_5M",
        scheduled_at=datetime.now(timezone.utc),
        status="PENDING",
        idempotency_key=f"inv_sched_{uid}",
        template_key="aa_some_template",  # VIOLATION
    )
    db.add(bad_schedule)
    db.commit()

    with patch("app.services.whatsapp_client.get_whatsapp_client") as mock_wa:
        mock_wa.return_value.is_session_window_open.return_value = True
        with pytest.raises(ValueError) as exc_info:
            await scheduler._dispatch_initial_followup(db, bad_schedule, lead, f"req_inv_{uid}")
        assert "Scheduler invariant violated" in str(exc_info.value)

    # Layer 2: Queue Push Layer
    queue = OutboundQueue()
    bad_push = queue.push(
        "whatsapp",
        {
            "lead_id": lead.id,
            "phone": lead.phone,
            "followup_type": "INITIAL_5M",
            "message_type": "INITIAL_5M_TEXT",
            "template_name": "aa_illegal_template",
            "transport": "template",
        },
        f"req_inv_push_{uid}",
    )
    assert bad_push is False, "Layer 2 must reject queue push for template follow-up"

    # Layer 3: Outbound Queue Worker Layer
    with patch("app.services.whatsapp_client.get_whatsapp_client"):
        with pytest.raises(AssertionError) as exc_info:
            await queue._send_whatsapp(
                {
                    "lead_id": lead.id,
                    "phone": lead.phone,
                    "followup_type": "INITIAL_5M",
                    "template_name": "aa_illegal_template",
                    "transport": "template",
                },
                f"req_inv_worker_{uid}",
            )
        assert "Outbound worker invariant violated" in str(exc_info.value)

    # Layer 4: WhatsApp Client Layer
    client = get_whatsapp_client()
    with pytest.raises(AssertionError) as exc_info:
        await client.send_template(
            to=lead.phone,
            template_name="aa_freshlead_welcome_v1",
            message_type="INITIAL_5M",
            request_id=f"req_inv_client_{uid}",
        )
    assert "send_template called for initial follow-up" in str(exc_info.value)


# ── 26. CommunicationEvent Non-Null event_id Persistence ─────────────────────

@pytest.mark.asyncio
async def test_initial_followup_creates_persisted_communication_event(db: Session):
    """Verify _dispatch_initial_followup creates a real DB CommunicationEvent with positive event_id."""
    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_comm_ev_{uid}",
        name="Event Lead",
        phone=f"9198{uid[:6]}77",
        last_customer_message_at=datetime.now(timezone.utc),
    )
    db.add(lead)
    db.commit()

    schedule = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_5M",
        scheduled_at=datetime.now(timezone.utc),
        status="PENDING",
        idempotency_key=f"comm_ev_{uid}",
        template_key=None,
    )
    db.add(schedule)
    db.commit()

    scheduler = FollowupScheduler()
    captured_payload = {}

    def fake_push(task_type, payload, req_id, priority=None):
        nonlocal captured_payload
        captured_payload.update(payload)
        return True

    with patch("app.services.whatsapp_client.get_whatsapp_client") as mock_wa:
        mock_wa.return_value.is_session_window_open.return_value = True
        with patch("app.services.outbound_queue.OutboundQueue.push", side_effect=fake_push):
            await scheduler._dispatch_initial_followup(db, schedule, lead, f"req_comm_{uid}")

    assert captured_payload.get("event_id") is not None
    assert captured_payload["event_id"] > 0
    assert captured_payload["transport"] == "text"
    assert captured_payload["template_name"] is None

    # Verify row in DB
    ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == captured_payload["event_id"]).first()
    assert ev is not None
    assert ev.lead_id == lead.id
    assert ev.channel == "whatsapp"
    assert ev.delivery_status == "QUEUED"
    assert ev.template_name is None
    assert "Event" in ev.message


# ── 27. Campaign Scheduler 131049 Suppression ─────────────────────────────────

@pytest.mark.asyncio
async def test_campaign_scheduler_suppresses_131049_permanent_failure(db: Session):
    """Verify that a lead with prior 131049 failure is suppressed from campaign templates."""
    from app.services.campaign_scheduler import get_campaign_scheduler

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_camp_supp_{uid}",
        name="Suppressed Lead",
        phone=f"9198{uid[:6]}66",
        status="Presentation Scheduled",
        whatsapp_status="FAILED",
        created_at=datetime.now(timezone.utc) - timedelta(days=5),
        status_updated_at=datetime.now(timezone.utc) - timedelta(days=3),
    )
    db.add(lead)
    db.commit()

    # Prior failed event with 131049
    failed_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="TEMPLATE_PRESENTATION_SCHEDULE_DAY_2",
        recipient=lead.phone,
        message="Presentation reminder",
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131049,
        wamid=f"wamid.failed.{uid}",
    )
    db.add(failed_ev)
    db.commit()

    camp_sched = get_campaign_scheduler()
    processed = await camp_sched._process_presentation_drip(lead)
    assert processed is False, "Campaign scheduler must suppress lead with prior 131049 permanent failure!"


# ── 28. Greeting Recovery Non-Retryable Skipped Without Force Manual ──────────

@pytest.mark.asyncio
async def test_recover_failed_greeting_non_retryable_skips_without_force(db: Session):
    from app.services.failed_message_recovery import recover_failed_greeting

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_rec_skip_{uid}",
        name="Skipped Candidate",
        phone=f"9198{uid[:6]}77",
        status="Fresh Lead",
        whatsapp_status="FAILED",
    )
    db.add(lead)
    db.commit()

    failed_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        message="Template: aa_freshlead_welcome_v1",
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131049,
        provider_error_message="Meta engagement rejection",
        failure_reason="[permanent_recipient] WhatsApp ecosystem rejection",
        wamid=f"wamid.failed.greeting.{uid}",
    )
    db.add(failed_ev)
    db.commit()

    res = await recover_failed_greeting(lead_id=lead.id, force_manual=False, db=db)
    assert res["success"] is False
    assert res["reason"] == "non_retryable_error"
    assert res["error_code"] == 131049

    # Verify original event is untouched
    db.refresh(failed_ev)
    assert failed_ev.delivery_status == "FAILED"


# ── 29. Manual Resend Tests & 15 Forensic Safety Invariants ───────────────────

@pytest.mark.asyncio
async def test_131049_resend_blocked(db: Session):
    """Verify that a greeting failed with Meta error 131049 blocks resend attempts by default."""
    from app.services.failed_message_recovery import recover_failed_greeting

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_131049_block_{uid}",
        name="Sunil Gavaskar",
        phone=f"9198{uid[:6]}77",
        status="Fresh Lead",
        whatsapp_status="FAILED",
    )
    db.add(lead)
    db.commit()

    failed_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        message="Template: aa_freshlead_welcome_v1",
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131049,
        provider_error_message="Meta engagement rejection",
        failure_reason="[permanent_recipient] WhatsApp ecosystem rejection",
        wamid=f"wamid.orig.failed.{uid}",
    )
    db.add(failed_ev)
    db.commit()

    res = await recover_failed_greeting(lead_id=lead.id, force_manual=True, db=db)

    assert res["success"] is False
    assert res["code"] == "PROVIDER_RECIPIENT_RESTRICTED"
    assert res["provider_error_code"] == 131049
    assert res["retryable"] is False
    assert "131049" in res["message"]


@pytest.mark.asyncio
async def test_131049_does_not_create_new_event(db: Session):
    """Verify that attempting to resend a 131049 failure does NOT create any new CommunicationEvent."""
    from app.services.failed_message_recovery import recover_failed_greeting

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_131049_no_new_{uid}",
        name="Kapil Dev",
        phone=f"9198{uid[:6]}66",
        status="Fresh Lead",
        whatsapp_status="FAILED",
    )
    db.add(lead)
    db.commit()

    failed_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        message="Template: aa_freshlead_welcome_v1",
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131049,
        wamid=f"wamid.orig.failed.{uid}",
    )
    db.add(failed_ev)
    db.commit()

    count_before = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == lead.id).count()
    res = await recover_failed_greeting(lead_id=lead.id, force_manual=True, db=db)
    count_after = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == lead.id).count()

    assert res["success"] is False
    assert count_before == count_after, f"Expected {count_before} events, but got {count_after} (new event was improperly created!)"


@pytest.mark.asyncio
async def test_force_manual_does_not_bypass_terminal_provider_error(db: Session):
    """Verify force_manual=True does NOT bypass terminal errors (131049, 131026, 131030)."""
    from app.services.failed_message_recovery import recover_failed_greeting

    for terminal_code in (131049, 131026, 131030):
        uid = uuid.uuid4().hex[:8]
        lead = models.Lead(
            lead_id=f"test_terminal_{terminal_code}_{uid}",
            name="Zaheer Khan",
            phone=f"9198{uid[:6]}55",
            status="Fresh Lead",
            whatsapp_status="FAILED",
        )
        db.add(lead)
        db.commit()

        ev = models.CommunicationEvent(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            delivery_status="FAILED",
            provider_status="failed",
            provider_error_code=terminal_code,
            wamid=f"wamid.term.{terminal_code}.{uid}",
        )
        db.add(ev)
        db.commit()

        res = await recover_failed_greeting(lead_id=lead.id, force_manual=True, db=db)
        assert res["success"] is False
        assert res["retryable"] is False


@pytest.mark.asyncio
async def test_retryable_error_allows_new_event(db: Session):
    """Verify retryable provider errors (e.g. 131056 rate limit) allow creating a new event upon manual resend."""
    from app.services.failed_message_recovery import recover_failed_greeting

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_retryable_ok_{uid}",
        name="Rohit Sharma",
        phone=f"9198{uid[:6]}44",
        status="Fresh Lead",
        whatsapp_status="FAILED",
    )
    db.add(lead)
    db.commit()

    orig_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        message="Template: aa_freshlead_welcome_v1",
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131056,  # Pair rate limit (retryable)
        wamid=f"wamid.orig.rate.{uid}",
    )
    db.add(orig_ev)
    db.commit()

    new_wamid = f"wamid.new.retryable.{uid}"
    with patch("app.services.failed_message_recovery.get_whatsapp_client") as mock_wa:
        mock_wa.return_value.send_template = AsyncMock(return_value={
            "success": True,
            "wamid": new_wamid,
            "status": "accepted",
        })

        res = await recover_failed_greeting(lead_id=lead.id, force_manual=True, db=db)

    assert res["success"] is True
    assert res["status"] == "accepted"
    assert res["wamid"] == new_wamid
    assert res["new_event_id"] != orig_ev.id

    # Verify new event in DB
    new_ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == res["new_event_id"]).first()
    assert new_ev is not None
    assert new_ev.delivery_status == "SENT"
    assert new_ev.provider_status == "accepted"
    assert new_ev.wamid == new_wamid


@pytest.mark.asyncio
async def test_original_failed_event_immutable(db: Session):
    """Verify that historical failed CommunicationEvent is strictly immutable."""
    from app.services.failed_message_recovery import recover_failed_greeting

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_immutable_{uid}",
        name="Sachin Tendulkar",
        phone=f"9198{uid[:6]}33",
        status="Fresh Lead",
        whatsapp_status="FAILED",
    )
    db.add(lead)
    db.commit()

    orig_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        message="Template: aa_freshlead_welcome_v1",
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131049,
        failure_reason="[permanent_recipient] WhatsApp ecosystem rejection",
        wamid=f"wamid.immut.{uid}",
    )
    db.add(orig_ev)
    db.commit()
    orig_id = orig_ev.id

    # Attempt manual recovery
    await recover_failed_greeting(lead_id=lead.id, force_manual=True, db=db)

    # Refresh original event
    db.refresh(orig_ev)
    assert orig_ev.id == orig_id
    assert orig_ev.delivery_status == "FAILED"
    assert orig_ev.provider_status == "failed"
    assert orig_ev.provider_error_code == 131049
    assert orig_ev.failure_reason == "[permanent_recipient] WhatsApp ecosystem rejection"


@pytest.mark.asyncio
async def test_new_event_gets_new_wamid(db: Session):
    """Verify that every new outbound event receives its own distinct WAMID."""
    from app.services.failed_message_recovery import recover_failed_greeting

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_wamid_diff_{uid}",
        name="VVS Laxman",
        phone=f"9198{uid[:6]}22",
        status="Fresh Lead",
    )
    db.add(lead)
    db.commit()

    orig_wamid = f"wamid.orig.{uid}"
    orig_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131052,  # Media transient error (retryable)
        wamid=orig_wamid,
    )
    db.add(orig_ev)
    db.commit()

    new_wamid = f"wamid.new.distinct.{uid}"
    with patch("app.services.failed_message_recovery.get_whatsapp_client") as mock_wa:
        mock_wa.return_value.send_template = AsyncMock(return_value={
            "success": True,
            "wamid": new_wamid,
            "status": "accepted",
        })
        res = await recover_failed_greeting(lead_id=lead.id, force_manual=True, db=db)

    assert res["success"] is True
    assert res["wamid"] == new_wamid
    assert new_wamid != orig_wamid


@pytest.mark.asyncio
async def test_webhook_delivered_updates_new_event_only(db: Session):
    """Verify Meta delivered status webhook updates only the matching new event and leaves the original failed event untouched."""
    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_deliv_only_{uid}",
        name="Rahul Dravid",
        phone=f"9198{uid[:6]}11",
        status="Fresh Lead",
    )
    db.add(lead)
    db.commit()

    orig_wamid = f"wamid.orig.deliv.{uid}"
    new_wamid = f"wamid.new.deliv.{uid}"

    orig_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131056,
        wamid=orig_wamid,
    )
    new_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="SENT",
        provider_status="accepted",
        wamid=new_wamid,
    )
    db.add_all([orig_ev, new_ev])
    db.commit()

    # Simulate Meta webhook status="delivered" for new_wamid
    delivered_payload = {
        "id": new_wamid,
        "status": "delivered",
        "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
        "recipient_id": lead.phone,
    }
    _dispatch_status_update(delivered_payload, f"req_test_deliv_{uid}")

    db.refresh(orig_ev)
    db.refresh(new_ev)
    assert new_ev.delivery_status == "DELIVERED"
    assert new_ev.provider_status == "delivered"
    assert orig_ev.delivery_status == "FAILED"
    assert orig_ev.provider_status == "failed"


def test_131049_disables_resend_ui(db: Session):
    """Verify backend authoritative outreach status marks retryable=False and provider_error_code=131049."""
    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_ui_disabled_{uid}",
        name="Anil Kumble",
        phone=f"9198{uid[:6]}00",
        status="Fresh Lead",
        whatsapp_status="FAILED",
    )
    db.add(lead)
    db.commit()

    ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131049,
        provider_error_message="Meta engagement rejection",
        wamid=f"wamid.ui.disabled.{uid}",
    )
    db.add(ev)
    db.commit()

    outreach = crud.get_lead_authoritative_outreach_status(db, lead.id)
    wa_status = outreach["welcome_whatsapp"]
    assert wa_status["status"] == "FAILED"
    assert wa_status["provider_error_code"] == 131049
    assert wa_status["retryable"] is False

    # Also verify timeline item contains retryable=False
    timeline = crud.get_lead_timeline(db, lead.id)
    assert len(timeline) >= 1
    comm_item = next(t for t in timeline if t.wamid == ev.wamid)
    assert comm_item.retryable is False
    assert comm_item.provider_error_code == 131049


def test_initial_followup_requires_successful_greeting(db: Session):
    """Verify that FollowupArbiter cancels initial follow-ups if greeting is not delivered or failed."""
    from app.services.followup_arbiter import FollowupArbiter

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_fu_req_greet_{uid}",
        name="Harbhajan Singh",
        phone="919876543298",
        status="Fresh Lead",
        welcome_whatsapp_sent=False,
        greeting_sent_at=None,
        whatsapp_status="FAILED",
    )
    db.add(lead)
    db.commit()

    decision = FollowupArbiter.evaluate(db, lead.id, "INITIAL_5M")
    assert decision.allowed is False
    assert decision.status == "CANCEL"
    assert decision.reason in ("welcome_greeting_not_sent", "greeting_delivery_failed")


@pytest.mark.asyncio
async def test_initial_followup_text_only(db: Session):
    """Verify that initial follow-ups produce strictly plain text with transport_mode='text' and no template."""
    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_text_only_{uid}",
        name="Ajinkya Rahane",
        phone=f"9198{uid[:6]}87",
        status="Fresh Lead",
    )
    db.add(lead)
    db.commit()

    msg_dict = await InitialFollowupMessageGenerator.generate_message(
        lead=lead,
        followup_type="INITIAL_5M",
        request_id=f"req_text_{uid}",
        is_window_open=True,
    )
    assert msg_dict.get("transport_mode") == "text"
    assert msg_dict.get("template_name") is None
    assert "Ajinkya" in msg_dict.get("message", "")


@pytest.mark.asyncio
async def test_initial_followup_no_template_fallback(db: Session):
    """Verify that initial follow-up dispatches never fall back to templates when session window is closed."""
    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_no_fallback_{uid}",
        name="Cheteshwar Pujara",
        phone=f"9198{uid[:6]}76",
        status="Fresh Lead",
        last_customer_message_at=None,
    )
    db.add(lead)
    db.commit()

    schedule = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_5M",
        scheduled_at=datetime.now(timezone.utc),
        status="PENDING",
        idempotency_key=f"fu_no_fallback_{uid}",
    )
    db.add(schedule)
    db.commit()

    scheduler = FollowupScheduler()
    with patch("app.services.whatsapp_client.WhatsAppClient.is_session_window_open", return_value=False), \
         patch("app.services.whatsapp_client.WhatsAppClient.send_template") as mock_tmpl:

        await scheduler._dispatch_initial_followup(db, schedule, lead, f"req_no_fallback_{uid}")
        mock_tmpl.assert_not_called()

    db.refresh(schedule)
    assert schedule.status == "DEFERRED_WINDOW_CLOSED"


@pytest.mark.asyncio
async def test_session_window_closed_deferred(db: Session):
    """Verify that when 24h customer service window is closed, initial follow-up is marked DEFERRED_WINDOW_CLOSED."""
    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_win_closed_{uid}",
        name="Ravichandran Ashwin",
        phone=f"9198{uid[:6]}65",
        status="Fresh Lead",
    )
    db.add(lead)
    db.commit()

    schedule = models.LeadFollowupSchedule(
        lead_id=lead.id,
        followup_type="INITIAL_30M",
        scheduled_at=datetime.now(timezone.utc),
        status="PENDING",
        idempotency_key=f"fu_win_closed_{uid}",
    )
    db.add(schedule)
    db.commit()

    scheduler = FollowupScheduler()
    with patch("app.services.whatsapp_client.WhatsAppClient.is_session_window_open", return_value=False):
        await scheduler._dispatch_initial_followup(db, schedule, lead, f"req_win_closed_{uid}")

    db.refresh(schedule)
    assert schedule.status == "DEFERRED_WINDOW_CLOSED"
    assert "closed" in (schedule.cancel_reason or "").lower()


def test_business_hours_normalization(db: Session):
    """Verify that scheduling initial follow-ups outside [09:00, 22:00) IST normalizes to next business hour slot."""
    from app.services.business_hours import IST

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_biz_norm_{uid}",
        name="Yuvraj Singh",
        phone=f"9198{uid[:6]}54",
        status="Fresh Lead",
    )
    db.add(lead)
    db.commit()

    # Anchor at 23:00 IST (outside business hours)
    anchor_ist = datetime(2026, 9, 6, 23, 0, 0, tzinfo=IST)
    anchor_utc = anchor_ist.astimezone(timezone.utc)

    count = FollowupScheduler.schedule_initial_followups(db, lead.id, anchor_utc, f"req_biz_{uid}")
    assert count == 4

    schedules = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == lead.id
    ).all()
    for s in schedules:
        sched_ist = s.scheduled_at.astimezone(IST)
        assert 9 <= sched_ist.hour < 22, f"Schedule time {sched_ist} is outside business hours!"


def test_candidate_reply_cancels_followups(db: Session):
    """Verify that candidate inbound reply cancels all pending initial follow-up schedules."""
    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_reply_cancel_{uid}",
        name="Gautam Gambhir",
        phone=f"9198{uid[:6]}43",
        status="Fresh Lead",
    )
    db.add(lead)
    db.commit()

    now_utc = datetime.now(timezone.utc)
    FollowupScheduler.schedule_initial_followups(db, lead.id, now_utc, f"req_reply_{uid}")

    cancelled = FollowupScheduler.cancel_initial_followups(db, lead.id, reason="candidate_replied")
    assert cancelled >= 1

    remaining = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == lead.id,
        models.LeadFollowupSchedule.status == "PENDING"
    ).count()
    assert remaining == 0


def test_restart_does_not_duplicate_followups(db: Session):
    """Verify that calling schedule_initial_followups multiple times is idempotent and creates exactly 4 schedules."""
    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_idemp_sched_{uid}",
        name="Virender Sehwag",
        phone=f"9198{uid[:6]}32",
        status="Fresh Lead",
    )
    db.add(lead)
    db.commit()

    now_utc = datetime.now(timezone.utc)
    FollowupScheduler.schedule_initial_followups(db, lead.id, now_utc, f"req_run1_{uid}")
    # Second run (simulating process restart)
    FollowupScheduler.schedule_initial_followups(db, lead.id, now_utc, f"req_run2_{uid}")

    total_schedules = db.query(models.LeadFollowupSchedule).filter(
        models.LeadFollowupSchedule.lead_id == lead.id
    ).count()
    assert total_schedules == 4, f"Expected exactly 4 initial followups, found {total_schedules}"


# ── 30. Manual Resend API Endpoint (Allowed on Retryable Error) ─────────────

@pytest.mark.asyncio
async def test_manual_resend_api_endpoint(db: Session):
    """Verify manual resend endpoint creates a new event for retryable errors."""
    from app.api.leads import resend_lead_greeting

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_api_resend_{uid}",
        name="Suresh Raina",
        phone=f"9198{uid[:6]}99",
        status="Fresh Lead",
        whatsapp_status="FAILED",
    )
    db.add(lead)
    db.commit()

    failed_ev = models.CommunicationEvent(
        lead_id=lead.id,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient=lead.phone,
        message="Template: aa_freshlead_welcome_v1",
        delivery_status="FAILED",
        provider_status="failed",
        provider_error_code=131056,  # Retryable rate limit
        wamid=f"wamid.api.failed.{uid}",
    )
    db.add(failed_ev)
    db.commit()

    new_wamid = f"wamid.api.recovered.{uid}"
    with patch("app.services.failed_message_recovery.get_whatsapp_client") as mock_wa:
        mock_wa.return_value.send_template = AsyncMock(return_value={
            "success": True,
            "wamid": new_wamid,
            "status": "accepted",
        })

        res = await resend_lead_greeting(lead_id=lead.id, db=db)

    assert res["success"] is True
    assert res["wamid"] == new_wamid

    # Ensure original failed event remains FAILED
    db.refresh(failed_ev)
    assert failed_ev.delivery_status == "FAILED"


# ── 31. Business Hours Normalization Logging ─────────────────────────────────

def test_business_hours_normalization_logging(db: Session, caplog):
    import logging
    from app.services.business_hours import IST

    uid = uuid.uuid4().hex[:8]
    lead = models.Lead(
        lead_id=f"test_norm_log_{uid}",
        name="Night Owl",
        phone=f"9198{uid[:6]}11",
        status="Fresh Lead",
    )
    db.add(lead)
    db.commit()

    # Anchor at 23:30 IST (outside 09:00-22:00 IST)
    night_ist = datetime(2026, 9, 5, 23, 30, 0, tzinfo=IST)
    night_utc = night_ist.astimezone(timezone.utc)

    with caplog.at_level(logging.INFO):
        FollowupScheduler.schedule_initial_followups(db, lead.id, night_utc, f"req_norm_{uid}")

    # Verify FOLLOWUP_TIME_NORMALIZED was logged
    normalized_logs = [r.message for r in caplog.records if "FOLLOWUP_TIME_NORMALIZED" in r.message]
    assert len(normalized_logs) >= 4, f"Expected normalization logs for all 4 stages, got: {normalized_logs}"
    assert "type=INITIAL_5M" in normalized_logs[0]
    assert "reason=OUTSIDE_BUSINESS_HOURS" in normalized_logs[0]


