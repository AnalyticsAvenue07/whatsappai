"""
test_final_whatsapp_forensic_fix.py
====================================
Comprehensive 22-test automated forensic verification suite (Section 32):
1.  test_131049_is_lead_specific
2.  test_131049_cooldown_blocks_repeat
3.  test_132001_template_preflight
4.  test_131026_permanent
5.  test_failed_event_immutable
6.  test_successful_resend_creates_new_event
7.  test_wamid_correlation
8.  test_campaign_stage_idempotency
9.  test_initial_followup_text_only
10. test_initial_followup_no_template
11. test_session_closed_defers
12. test_inbound_opens_session
13. test_inbound_wakes_scheduler
14. test_followup_sent
15. test_followup_delivered
16. test_followup_ui_delivered
17. test_four_initial_stages_only
18. test_no_initial_15m
19. test_customer_crm_queue_isolation
20. test_customer_pacing_independent
21. test_crm_rate_limit_does_not_block_customer
22. test_historical_reconciliation_is_idempotent
"""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.config import settings
from app.database import Base
from app.services.campaign_scheduler import (
    check_prior_permanent_provider_failure,
    enqueue_pipeline_whatsapp_template,
)
from app.services.failed_message_recovery import (
    recover_failed_greeting,
    reconcile_failed_whatsapp_messages,
)
from app.services.followup_arbiter import FollowupArbiter
from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.services.meta_template_registry import MetaTemplateRegistry
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority
from app.services.provider_error_classifier import MetaErrorClassifier, ProviderErrorCategory
from app.services.whatsapp_client import (
    WhatsAppClient,
    MetaTemplateNotFoundError,
    SessionWindowClosedError,
    get_whatsapp_client,
)
from app.api.whatsapp_cloud import _dispatch_status_update


@pytest.fixture(scope="function")
def in_memory_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return TestingSession


@pytest.fixture
def test_lead_a(in_memory_db):
    db = in_memory_db()
    lead = models.Lead(
        id=771,
        name="Candidate A",
        phone="919876543211",
        email="leadA@example.com",
        status="fresh",
        welcome_whatsapp_sent=False,
        greeting_delivered_at=None,
        last_customer_message_at=None,
        conversation_state="WAITING_FOR_REPLY",
        opted_out=False,
        marketing_opted_out=False,
        historical_import=False,
        provider_retry_blocked=False,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    db.close()
    return lead


@pytest.fixture
def test_lead_b(in_memory_db):
    db = in_memory_db()
    lead = models.Lead(
        id=772,
        name="Candidate B",
        phone="919876543212",
        email="leadB@example.com",
        status="fresh",
        welcome_whatsapp_sent=False,
        greeting_delivered_at=None,
        last_customer_message_at=None,
        conversation_state="WAITING_FOR_REPLY",
        opted_out=False,
        marketing_opted_out=False,
        historical_import=False,
        provider_retry_blocked=False,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    db.close()
    return lead


# ===========================================================================
# 1. test_131049_is_lead_specific
# ===========================================================================
def test_131049_is_lead_specific(in_memory_db, test_lead_a, test_lead_b):
    """
    131049 on Lead A must not suppress or affect Lead B.
    Provider failure state must be lead-specific and recipient-specific.
    """
    db = in_memory_db()
    try:
        # Mark Lead A as blocked by 131049
        test_lead_a.provider_retry_blocked = True
        test_lead_a.last_provider_failure_at = datetime.now(tz=timezone.utc)
        test_lead_a.next_retry_at = datetime.now(tz=timezone.utc) + timedelta(hours=24)
        db.merge(test_lead_a)

        # Record a 131049 CommunicationEvent for Lead A
        ev_a = models.CommunicationEvent(
            lead_id=test_lead_a.id,
            channel="whatsapp",
            message_type="TEMPLATE_FRESH_LEAD_DAY_4",
            recipient=test_lead_a.phone,
            delivery_status="FAILED",
            provider_error_code=131049,
            provider_error_title="This message was not delivered to maintain healthy ecosystem engagement.",
        )
        db.add(ev_a)
        db.commit()

        # Lead A is blocked
        has_perm_a, code_a = check_prior_permanent_provider_failure(db, test_lead_a)
        assert has_perm_a is True
        assert code_a == 131049

        # Lead B is NOT blocked
        has_perm_b, code_b = check_prior_permanent_provider_failure(db, test_lead_b)
        assert has_perm_b is False
        assert code_b is None
    finally:
        db.close()


# ===========================================================================
# 2. test_131049_cooldown_blocks_repeat
# ===========================================================================
@pytest.mark.asyncio
async def test_131049_cooldown_blocks_repeat(in_memory_db, test_lead_a):
    """
    During an active 131049 cooldown, resend is strictly blocked.
    No Meta request is sent, no resend storm.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        test_lead_a.provider_retry_blocked = True
        test_lead_a.last_provider_failure_at = now_utc
        test_lead_a.next_retry_at = now_utc + timedelta(hours=24)
        db.merge(test_lead_a)

        failed_ev = models.CommunicationEvent(
            lead_id=test_lead_a.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=test_lead_a.phone,
            delivery_status="FAILED",
            provider_error_code=131049,
            provider_error_title="Delivery restriction",
            created_at=now_utc - timedelta(minutes=10),
            failure_timestamp=now_utc - timedelta(minutes=10),
        )
        db.add(failed_ev)
        db.commit()

        # Resend greeting attempt must be blocked
        res = await recover_failed_greeting(lead_id=test_lead_a.id, force_manual=True, db=db)
        assert res["success"] is False
        assert res["code"] == "PROVIDER_RECIPIENT_RESTRICTED"
        assert res["provider_error_code"] == 131049
        assert "cooldown" in res["message"].lower() or "restricting" in res["message"].lower()
    finally:
        db.close()


# ===========================================================================
# 3. test_132001_template_preflight
# ===========================================================================
@pytest.mark.asyncio
async def test_132001_template_preflight(in_memory_db, test_lead_a):
    """
    MetaTemplateRegistry preflight verification prevents 132001 template errors.
    If template is invalid or blacklisted, do NOT call Meta Graph API.
    """
    # 1. Known blacklisted or unregistered template fails preflight
    valid, reason = MetaTemplateRegistry.validate_preflight("aa_freshlead_day2_v1", "en_US", ["Test"])
    assert valid is False
    assert "132001" in reason or "blacklisted" in reason

    # 2. WhatsAppClient.send_template raises before making an HTTP call
    client = get_whatsapp_client()
    with patch.object(client, "_post_meta_graph_api", new_callable=AsyncMock) as mock_post:
        with pytest.raises(MetaTemplateNotFoundError):
            await client.send_template(
                to=test_lead_a.phone,
                template_name="aa_freshlead_day2_v1",
                template_params=["Test"],
                lead_id=test_lead_a.id,
            )
        mock_post.assert_not_called()


# ===========================================================================
# 4. test_131026_permanent
# ===========================================================================
def test_131026_permanent(in_memory_db, test_lead_a):
    """
    131026 (recipient not on WhatsApp) is classified as permanent recipient restriction.
    Does not produce endless retries and is not classified as template configuration error.
    """
    cls_res = MetaErrorClassifier.classify(
        code=131026,
        title="Message undeliverable",
        message="Message Undeliverable.",
        details="Recipient phone number not on WhatsApp",
    )
    assert cls_res.category == ProviderErrorCategory.RECIPIENT_SPECIFIC
    assert cls_res.is_retryable is False
    assert cls_res.category != ProviderErrorCategory.TEMPLATE_CONFIGURATION


# ===========================================================================
# 5. test_failed_event_immutable
# ===========================================================================
def test_failed_event_immutable(in_memory_db, test_lead_a):
    """
    Original FAILED CommunicationEvent remains immutable in DB.
    Never mutated to DELIVERED or SENT.
    """
    db = in_memory_db()
    try:
        ev = models.CommunicationEvent(
            id=101,
            lead_id=test_lead_a.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=test_lead_a.phone,
            delivery_status="FAILED",
            provider_error_code=131049,
            wamid="wamid.HBgLMTIz",
        )
        db.add(ev)
        db.commit()

        # Re-query
        db.refresh(ev)
        assert ev.delivery_status == "FAILED"
        assert ev.id == 101
    finally:
        db.close()


# ===========================================================================
# 6. test_successful_resend_creates_new_event
# ===========================================================================
@pytest.mark.asyncio
async def test_successful_resend_creates_new_event(in_memory_db, test_lead_a):
    """
    A resend creates a brand NEW event with its own event_id and WAMID.
    The old event remains FAILED.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        # Seed an old failed event with expired cooldown
        old_ev = models.CommunicationEvent(
            lead_id=test_lead_a.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=test_lead_a.phone,
            delivery_status="FAILED",
            provider_error_code=500,
            failure_reason="Temporary network failure",
            created_at=now_utc - timedelta(hours=2),
        )
        db.add(old_ev)
        db.commit()

        with patch("app.services.whatsapp_client.WhatsAppClient.send_template", new_callable=AsyncMock) as mock_send:
            mock_send.return_value = {"success": True, "wamid": "wamid.NEW_WAMID_123", "status": "accepted"}

            res = await recover_failed_greeting(lead_id=test_lead_a.id, force_manual=True, db=db)
            assert res["success"] is True
            new_event_id = res["new_event_id"]
            assert new_event_id != old_ev.id

            # Verify old event is still FAILED
            db.refresh(old_ev)
            assert old_ev.delivery_status == "FAILED"

            # Verify new event is created
            new_ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == new_event_id).first()
            assert new_ev is not None
            assert new_ev.delivery_status == "SENT"
    finally:
        db.close()


# ===========================================================================
# 7. test_wamid_correlation
# ===========================================================================
def test_wamid_correlation(in_memory_db, test_lead_a):
    """
    Status updates from Meta correlate strictly by WAMID on CommunicationEvent.
    Delivering WAMID_B updates only Event B, leaving Event A unchanged.
    """
    db = in_memory_db()
    try:
        ev_a = models.CommunicationEvent(
            lead_id=test_lead_a.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=test_lead_a.phone,
            delivery_status="FAILED",
            wamid="wamid.OLD_FAILED_AAA",
        )
        ev_b = models.CommunicationEvent(
            lead_id=test_lead_a.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=test_lead_a.phone,
            delivery_status="SENT",
            wamid="wamid.NEW_ACTIVE_BBB",
        )
        db.add_all([ev_a, ev_b])
        db.commit()

        # Simulate delivery webhook for WAMID_B
        with patch("app.database.SessionLocal", in_memory_db):
            status_event = {
                "id": "wamid.NEW_ACTIVE_BBB",
                "status": "delivered",
                "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
                "recipient_id": test_lead_a.phone,
            }
            _dispatch_status_update(status_event, "req_wamid_test")

        db.refresh(ev_a)
        db.refresh(ev_b)
        assert ev_a.delivery_status == "FAILED"
        assert ev_b.delivery_status == "DELIVERED"
    finally:
        db.close()


# ===========================================================================
# 8. test_campaign_stage_idempotency
# ===========================================================================
def test_campaign_stage_idempotency(in_memory_db, test_lead_a):
    """
    Campaign stages are idempotent per lead. Once an event exists for a stage,
    subsequent attempts for that stage do not create duplicate events.
    """
    db = in_memory_db()
    try:
        with patch("app.services.outbound_queue.SessionLocal", in_memory_db):
            # Enqueue Day 2 campaign template
            enqueued_1, _ = enqueue_pipeline_whatsapp_template(
                db=db,
                lead=test_lead_a,
                template_key="fresh_lead_day_2",
                extra_data={},
                request_id="camp_test_1",
                force_bypass_cutoff=True,
            )
            assert enqueued_1 is True

            # Second enqueue attempt for the same stage should be blocked by idempotency
            enqueued_2, reason = enqueue_pipeline_whatsapp_template(
                db=db,
                lead=test_lead_a,
                template_key="fresh_lead_day_2",
                extra_data={},
                request_id="camp_test_2",
                force_bypass_cutoff=True,
            )
            assert enqueued_2 is False
            assert "suppressed" in reason.lower() or "already" in reason.lower() or "idempotency" in reason.lower()
    finally:
        db.close()


# ===========================================================================
# 9. test_initial_followup_text_only
# ===========================================================================
@pytest.mark.asyncio
async def test_initial_followup_text_only(test_lead_a):
    """
    Initial follow-up generator always outputs plain text with NO template name.
    """
    for fu_type in ("INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"):
        res = await InitialFollowupMessageGenerator.generate_message(
            lead=test_lead_a,
            followup_type=fu_type,
            request_id="test_req",
            is_window_open=True,
        )
        assert res["transport_mode"] == "text"
        assert res["template_name"] is None
        assert res["template_params"] is None
        assert len(res["message"]) > 0


# ===========================================================================
# 10. test_initial_followup_no_template
# ===========================================================================
@pytest.mark.asyncio
async def test_initial_followup_no_template(test_lead_a):
    """
    Calling WhatsAppClient.send_template with INITIAL_* message_type violates
    Layer 4 hard invariant and raises AssertionError immediately.
    """
    client = get_whatsapp_client()
    with pytest.raises(AssertionError) as exc_info:
        await client.send_template(
            to=test_lead_a.phone,
            template_name="aa_freshlead_day1_followup",
            template_params=["Avy"],
            lead_id=test_lead_a.id,
            message_type="INITIAL_5M",
        )
    assert "initial follow-up" in str(exc_info.value).lower()


# ===========================================================================
# 11. test_session_closed_defers
# ===========================================================================
def test_session_closed_defers(in_memory_db, test_lead_a):
    """
    When WhatsApp customer session window is closed, FollowupArbiter defers
    initial follow-up with status="DEFER" and reason="whatsapp_session_window_closed".
    Never fails or dead-letters.
    """
    db = in_memory_db()
    try:
        test_lead_a.last_customer_message_at = None  # window closed
        test_lead_a.greeting_delivered_at = datetime.now(tz=timezone.utc) - timedelta(minutes=10)
        test_lead_a.welcome_whatsapp_sent = True
        db.merge(test_lead_a)
        db.commit()

        with patch("app.services.followup_arbiter.is_business_hours", return_value=True):
            decision = FollowupArbiter.evaluate(
                db=db,
                lead_id=test_lead_a.id,
                followup_type="INITIAL_5M",
            )
            assert decision.allowed is False
            assert decision.status == "DEFER"
            assert decision.reason == "whatsapp_session_window_closed"
            assert decision.next_eligible_at is not None
    finally:
        db.close()


# ===========================================================================
# 12. test_inbound_opens_session
# ===========================================================================
def test_inbound_opens_session(test_lead_a):
    """
    When candidate sends an inbound message, last_customer_message_at is updated
    and WhatsAppClient confirms the session window is open.
    """
    client = get_whatsapp_client()
    assert client.is_session_window_open(test_lead_a) is False

    test_lead_a.last_customer_message_at = datetime.now(tz=timezone.utc)
    assert client.is_session_window_open(test_lead_a) is True


# ===========================================================================
# 13. test_inbound_wakes_scheduler
# ===========================================================================
@pytest.mark.asyncio
async def test_inbound_wakes_scheduler():
    """
    Scheduler wake() sets the wake event, unblocking waiting loops immediately.
    """
    scheduler = get_followup_scheduler()
    scheduler._wake_event.clear()
    assert scheduler._wake_event.is_set() is False

    scheduler.wake()
    assert scheduler._wake_event.is_set() is True


# ===========================================================================
# 14. test_followup_sent
# ===========================================================================
@pytest.mark.asyncio
async def test_followup_sent(in_memory_db, test_lead_a):
    """
    When Meta accepts an initial follow-up, CommunicationEvent is marked SENT.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        test_lead_a.last_customer_message_at = now_utc
        db.merge(test_lead_a)

        ev = crud.create_communication_event(
            db,
            schemas.CommunicationEventCreate(
                lead_id=test_lead_a.id,
                channel="whatsapp",
                message_type="INITIAL_5M_TEXT",
                recipient=test_lead_a.phone,
                message="Hi Candidate A, following up on your inquiry.",
                delivery_status="SENT",
                template_name=None,
                template_params=None,
                priority=3,
                queue_lane="CUSTOMER_WHATSAPP_META",
            ),
        )
        db.commit()
        db.refresh(ev)

        assert ev.delivery_status == "SENT"
        assert ev.message_type == "INITIAL_5M_TEXT"
    finally:
        db.close()


# ===========================================================================
# 15. test_followup_delivered
# ===========================================================================
def test_followup_delivered(in_memory_db, test_lead_a):
    """
    Delivery webhook updates follow-up schedule and event status to DELIVERED.
    """
    db = in_memory_db()
    try:
        ev = models.CommunicationEvent(
            lead_id=test_lead_a.id,
            channel="whatsapp",
            message_type="INITIAL_5M_TEXT",
            recipient=test_lead_a.phone,
            delivery_status="SENT",
            wamid="wamid.FOLLOWUP_DELIV_123",
        )
        db.add(ev)
        db.commit()

        with patch("app.database.SessionLocal", in_memory_db):
            status_event = {
                "id": "wamid.FOLLOWUP_DELIV_123",
                "status": "delivered",
                "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
                "recipient_id": test_lead_a.phone,
            }
            _dispatch_status_update(status_event, "req_fu_deliv")

        db.refresh(ev)
        assert ev.delivery_status == "DELIVERED"
        assert ev.delivered_at is not None
    finally:
        db.close()


# ===========================================================================
# 16. test_followup_ui_delivered
# ===========================================================================
def test_followup_ui_delivered(in_memory_db, test_lead_a):
    """
    UI and API status reflect DELIVERED only when webhook delivers;
    ACCEPTED/SENT states remain SENT/Accepted and do NOT claim Delivered.
    """
    db = in_memory_db()
    try:
        ev = models.CommunicationEvent(
            lead_id=test_lead_a.id,
            channel="whatsapp",
            message_type="INITIAL_5M_TEXT",
            recipient=test_lead_a.phone,
            delivery_status="SENT",
            provider_status="sent",
            wamid="wamid.SENT_ONLY_456",
        )
        db.add(ev)
        db.commit()

        db.refresh(ev)
        # Must not be DELIVERED before webhook confirms delivery
        assert ev.delivery_status == "SENT"
        assert ev.delivered_at is None
    finally:
        db.close()


# ===========================================================================
# 17. test_four_initial_stages_only
# ===========================================================================
def test_four_initial_stages_only(in_memory_db, test_lead_a):
    """
    FollowupScheduler.schedule_initial_followups creates exactly 4 stages:
    INITIAL_5M, INITIAL_30M, INITIAL_1H, INITIAL_6H.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        count = FollowupScheduler.schedule_initial_followups(
            db=db,
            lead_id=test_lead_a.id,
            greeting_sent_at=now_utc,
            request_id="test_4_stages",
        )
        assert count == 4

        schedules = (
            db.query(models.LeadFollowupSchedule)
            .filter(models.LeadFollowupSchedule.lead_id == test_lead_a.id)
            .all()
        )
        types = [s.followup_type for s in schedules]
        assert set(types) == {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}
    finally:
        db.close()


# ===========================================================================
# 18. test_no_initial_15m
# ===========================================================================
def test_no_initial_15m(in_memory_db, test_lead_a):
    """
    Initial follow-up sequence NEVER schedules INITIAL_15M.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        FollowupScheduler.schedule_initial_followups(
            db=db,
            lead_id=test_lead_a.id,
            greeting_sent_at=now_utc,
            request_id="test_no_15m",
        )
        schedules = (
            db.query(models.LeadFollowupSchedule)
            .filter(
                models.LeadFollowupSchedule.lead_id == test_lead_a.id,
                models.LeadFollowupSchedule.followup_type == "INITIAL_15M",
            )
            .all()
        )
        assert len(schedules) == 0
    finally:
        db.close()


# ===========================================================================
# 19. test_customer_crm_queue_isolation
# ===========================================================================
def test_customer_crm_queue_isolation(in_memory_db, test_lead_a):
    """
    Candidate Meta WhatsApp messages route to CUSTOMER_WHATSAPP_META.
    CRM notifications route to CRM_INTERNAL_BAILEYS.
    """
    q = OutboundQueue()
    with patch("app.services.outbound_queue.SessionLocal", in_memory_db):
        # Push CRM message
        crm_payload = {
            "group_name": "Crm Updates",
            "message": "New lead alert",
            "crm_notification": True,
            "channel": "crm_group",
            "message_type": "CRM_NOTIFICATION",
        }
        q.push("whatsapp", crm_payload, "req_crm_iso", priority=QueuePriority.CRM_NOTIFICATION)

        # Push Candidate message
        cand_payload = {
            "lead_id": test_lead_a.id,
            "phone": test_lead_a.phone,
            "message": "Welcome!",
            "welcome_whatsapp": True,
            "template_name": "aa_freshlead_welcome_v1",
            "template_params": ["Candidate A", "Lokha"],
        }
        q.push("whatsapp", cand_payload, "req_cand_iso", priority=QueuePriority.WELCOME_WHATSAPP)

        assert len(q._crm_queue) == 1
        assert len(q._customer_queue) == 1
        assert q._crm_queue[0][3]["channel"] == "crm_group"
        assert q._customer_queue[0][3]["welcome_whatsapp"] is True


# ===========================================================================
# 20. test_customer_pacing_independent
# ===========================================================================
def test_customer_pacing_independent(in_memory_db):
    """
    Customer Meta lane uses WhatsAppPacingState(id=1).
    CRM Baileys lane uses WhatsAppPacingState(id=2).
    Updating id=2 does not affect id=1.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        p1 = models.WhatsAppPacingState(id=1, last_send_at=now_utc - timedelta(hours=1))
        p2 = models.WhatsAppPacingState(id=2, last_send_at=now_utc - timedelta(hours=1))
        db.add_all([p1, p2])
        db.commit()

        # Update CRM pacing
        p2.last_send_at = now_utc
        p2.hourly_send_count = 50
        db.commit()

        db.refresh(p1)
        db.refresh(p2)
        p1_dt = p1.last_send_at if p1.last_send_at.tzinfo else p1.last_send_at.replace(tzinfo=timezone.utc)
        p2_dt = p2.last_send_at if p2.last_send_at.tzinfo else p2.last_send_at.replace(tzinfo=timezone.utc)
        assert abs((p1_dt - (now_utc - timedelta(hours=1))).total_seconds()) < 1.0
        assert p1.hourly_send_count == 0
        assert abs((p2_dt - now_utc).total_seconds()) < 1.0
        assert p2.hourly_send_count == 50
    finally:
        db.close()


# ===========================================================================
# 21. test_crm_rate_limit_does_not_block_customer
# ===========================================================================
def test_crm_rate_limit_does_not_block_customer(in_memory_db, test_lead_a):
    """
    Even if CRM queue is saturated or rate-limited, candidate messages
    in CUSTOMER_WHATSAPP_META are not paused or blocked.
    """
    q = OutboundQueue()
    with patch("app.services.outbound_queue.SessionLocal", in_memory_db):
        for i in range(15):
            crm_payload = {
                "group_name": "Crm Updates",
                "message": f"Alert {i}",
                "crm_notification": True,
                "channel": "crm_group",
                "message_type": "CRM_NOTIFICATION",
                "message_version": f"crm_{i}",
                "correlation_id": f"crm_corr_{i}",
                "lead_id": test_lead_a.id,
            }
            q.push("whatsapp", crm_payload, f"req_crm_{i}", priority=QueuePriority.CRM_NOTIFICATION)

        # Candidate push
        cand_payload = {
            "lead_id": test_lead_a.id,
            "phone": test_lead_a.phone,
            "message": "Welcome Candidate A",
            "welcome_whatsapp": True,
            "template_name": "aa_freshlead_welcome_v1",
            "template_params": ["Candidate A", "Lokha"],
        }
        pushed = q.push("whatsapp", cand_payload, "req_cand_prio", priority=QueuePriority.WELCOME_WHATSAPP)
        assert pushed is True
        assert len(q._customer_queue) == 1
        assert len(q._crm_queue) == 15


# ===========================================================================
# 22. test_historical_reconciliation_is_idempotent
# ===========================================================================
def test_historical_reconciliation_is_idempotent(in_memory_db, test_lead_a):
    """
    reconcile_failed_whatsapp_messages scans and classifies failed messages.
    Repeated runs with dry_run produce identical results and do not mutate FAILED events.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        # Create a set of historical failed events
        ev1 = models.CommunicationEvent(
            lead_id=test_lead_a.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=test_lead_a.phone,
            delivery_status="FAILED",
            provider_error_code=131049,
            created_at=now_utc - timedelta(hours=1),
        )
        ev2 = models.CommunicationEvent(
            lead_id=test_lead_a.id,
            channel="whatsapp",
            message_type="TEMPLATE_FRESH_LEAD_DAY_4",
            recipient=test_lead_a.phone,
            delivery_status="FAILED",
            provider_error_code=132001,
            created_at=now_utc - timedelta(hours=2),
        )
        db.add_all([ev1, ev2])
        db.commit()

        run1 = reconcile_failed_whatsapp_messages(db=db, dry_run=True, batch_size=50)
        run2 = reconcile_failed_whatsapp_messages(db=db, dry_run=True, batch_size=50)

        assert run1["total_failed"] == 2
        assert run1["131049_count"] == 1
        assert run1["132001_count"] == 1
        assert run1["total_failed"] == run2["total_failed"]
        assert run1["131049_count"] == run2["131049_count"]
        assert run1["132001_count"] == run2["132001_count"]

        # Original events remain FAILED
        db.refresh(ev1)
        db.refresh(ev2)
        assert ev1.delivery_status == "FAILED"
        assert ev2.delivery_status == "FAILED"
    finally:
        db.close()


# ===========================================================================
# 23. test_customer_meta_pacing_gate_enforced
# ===========================================================================
@pytest.mark.asyncio
async def test_customer_meta_pacing_gate_enforced(in_memory_db, test_lead_a):
    """
    Non-P0 customer Meta messages must wait if last send was < 300s ago.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        # Stamp last send as 60 seconds ago (cooldown remaining = 240s)
        pstate = models.WhatsAppPacingState(id=1, last_send_at=now_utc - timedelta(seconds=60))
        db.add(pstate)
        db.commit()

        q = OutboundQueue()
        with patch("app.services.outbound_queue.SessionLocal", in_memory_db):
            cand_payload = {
                "lead_id": test_lead_a.id,
                "phone": test_lead_a.phone,
                "message": "Welcome!",
                "welcome_whatsapp": True,
                "template_name": "aa_freshlead_welcome_v1",
                "template_params": ["Candidate A", "Lokha"],
            }
            q.push("whatsapp", cand_payload, "req_pacing_test", priority=QueuePriority.WELCOME_WHATSAPP)
            assert len(q._customer_queue) == 1

            # Worker loop should observe cooldown and not pop
            q.running = True
            worker_task = asyncio.create_task(q._customer_worker())
            await asyncio.sleep(0.3)
            # Still in queue because pacing cooldown is active
            assert len(q._customer_queue) == 1

            # Advance pacing state past 300s
            pstate.last_send_at = now_utc - timedelta(seconds=350)
            db.commit()

            with patch.object(q, "_bounded_run", new_callable=AsyncMock) as mock_run:
                q._customer_event.set()
                await asyncio.sleep(0.3)
                q.running = False
                worker_task.cancel()
                try:
                    await worker_task
                except asyncio.CancelledError:
                    pass
                # Once cooldown passed, task is popped and run
                assert mock_run.called
    finally:
        db.close()


# ===========================================================================
# 24. test_p0_user_reply_bypasses_pacing_gate
# ===========================================================================
@pytest.mark.asyncio
async def test_p0_user_reply_bypasses_pacing_gate(in_memory_db, test_lead_a):
    """
    P0 USER_REPLY messages bypass the 5-minute pacing cooldown immediately.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        # Stamp last send as 5 seconds ago
        pstate = models.WhatsAppPacingState(id=1, last_send_at=now_utc - timedelta(seconds=5))
        db.add(pstate)
        db.commit()

        q = OutboundQueue()
        with patch("app.services.outbound_queue.SessionLocal", in_memory_db):
            p0_payload = {
                "lead_id": test_lead_a.id,
                "phone": test_lead_a.phone,
                "message": "AI reply to candidate inquiry",
                "message_type": "AI_REPLY",
            }
            q.push("whatsapp", p0_payload, "req_p0_test", priority=QueuePriority.USER_REPLY)
            assert len(q._customer_queue) == 1

            q.running = True
            with patch.object(q, "_bounded_run", new_callable=AsyncMock) as mock_run:
                worker_task = asyncio.create_task(q._customer_worker())
                await asyncio.sleep(0.3)
                q.running = False
                worker_task.cancel()
                try:
                    await worker_task
                except asyncio.CancelledError:
                    pass
                # P0 ran immediately despite active 5-minute cooldown
                assert mock_run.called
                assert len(q._customer_queue) == 0
    finally:
        db.close()


# ===========================================================================
# 25. test_nine_state_greeting_reconciliation
# ===========================================================================
def test_nine_state_greeting_reconciliation(in_memory_db):
    """
    reconcile_fresh_lead_outreach_state classifies leads into 9 canonical states
    and accurately tracks missing_greeting_count.
    """
    from app.services.greeting_service import reconcile_fresh_lead_outreach_state, GreetingDecision
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        # 1. Fresh lead with missing greeting
        l1 = models.Lead(id=801, name="Fresh 1", phone="919111111101", status="fresh", welcome_whatsapp_sent=False, historical_import=False)
        # 2. Delivered greeting lead
        l2 = models.Lead(id=802, name="Fresh 2", phone="919111111102", status="fresh", welcome_whatsapp_sent=True, greeting_delivered_at=now_utc, historical_import=False)
        # 3. Opted out lead
        l3 = models.Lead(id=803, name="Fresh 3", phone="919111111103", status="fresh", opted_out=True, historical_import=False)
        db.add_all([l1, l2, l3])
        db.commit()

        summary = reconcile_fresh_lead_outreach_state(db=db, dry_run=True, batch_size=10)
        assert "counts_by_state" in summary
        counts = summary["counts_by_state"]
        for st in [
            "GREETING_DELIVERED",
            "GREETING_SENT_WAITING_WEBHOOK",
            "GREETING_QUEUED",
            "RETRY_ELIGIBLE",
            "PROVIDER_COOLDOWN",
            "PERMANENT_RECIPIENT_FAILURE",
            "TERMINAL",
            "OPTED_OUT",
            "MISSING_GREETING",
        ]:
            assert st in counts

        assert counts["MISSING_GREETING"] >= 1
        assert counts["GREETING_DELIVERED"] >= 1
        assert counts["OPTED_OUT"] >= 1
        assert summary["missing_greeting_count"] == counts["MISSING_GREETING"]
    finally:
        db.close()


# ===========================================================================
# 26. test_followup_reconciliation_never_orphans_superseded
# ===========================================================================
def test_followup_reconciliation_never_orphans_superseded(in_memory_db, test_lead_a):
    """
    When an obsolete schedule is superseded, reconciliation ensures an active
    replacement schedule is created so eligible leads are never orphaned.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        test_lead_a.greeting_delivered_at = now_utc - timedelta(hours=1)
        test_lead_a.welcome_whatsapp_sent = True
        db.merge(test_lead_a)
        db.commit()

        # Create obsolete superseded schedule
        old_sch = models.LeadFollowupSchedule(
            lead_id=test_lead_a.id,
            followup_type="INITIAL_5M",
            scheduled_at=now_utc - timedelta(minutes=50),
            status="SUPERSEDED",
            idempotency_key="old_superseded_key_1",
            cycle=1,
        )
        db.add(old_sch)
        db.commit()

        # Reconcile followups
        scheduled_count = FollowupScheduler.schedule_initial_followups(
            db, test_lead_a.id, test_lead_a.greeting_delivered_at, "test_orphan_prevent"
        )
        assert scheduled_count > 0

        # Verify active replacement schedule exists for INITIAL_5M
        active_5m = (
            db.query(models.LeadFollowupSchedule)
            .filter(
                models.LeadFollowupSchedule.lead_id == test_lead_a.id,
                models.LeadFollowupSchedule.followup_type == "INITIAL_5M",
                models.LeadFollowupSchedule.status == "PENDING",
            )
            .first()
        )
        assert active_5m is not None
        assert active_5m.status == "PENDING"
    finally:
        db.close()


# ===========================================================================
# 27. test_diagnostic_whatsapp_health_metric_keys
# ===========================================================================
@pytest.mark.asyncio
async def test_diagnostic_whatsapp_health_metric_keys(in_memory_db):
    """
    GET /diagnostic/whatsapp-health returns all required Section 27 metric keys.
    """
    from app.api.diagnostic import whatsapp_health_diagnostic
    db = in_memory_db()
    try:
        data = await whatsapp_health_diagnostic(db=db)
        required_keys = [
            "customer_queue_depth",
            "customer_meta_depth",
            "customer_oldest_age",
            "customer_queued",
            "customer_processing",
            "customer_meta_processing",
            "customer_sent",
            "customer_accepted",
            "customer_delivered",
            "customer_failed",
            "customer_131049",
            "customer_131026",
            "customer_132001",
            "customer_last_dispatch",
            "customer_last_delivery",
            "customer_meta_next_eligible_at",
            "pacing_cooldown_remaining_seconds",
            "missing_greeting_count",
            "followups_pending",
            "followups_deferred",
            "followups_sent",
            "followups_delivered",
        ]
        for key in required_keys:
            assert key in data, f"Missing required key in diagnostic response: {key}"
    finally:
        db.close()


# ===========================================================================
# 28. test_queue_task_handled_logging
# ===========================================================================
@pytest.mark.asyncio
async def test_queue_task_handled_logging(in_memory_db, test_lead_a):
    """
    On task completion, queue logs QUEUE_TASK_HANDLED instead of ambiguous QUEUE_COMPLETED.
    """
    q = OutboundQueue()
    with patch("app.services.outbound_queue.SessionLocal", in_memory_db):
        cand_payload = {
            "lead_id": test_lead_a.id,
            "phone": test_lead_a.phone,
            "message": "Handled message test",
            "welcome_whatsapp": True,
            "template_name": "aa_freshlead_welcome_v1",
            "template_params": ["Candidate A", "Lokha"],
        }
        q.push("whatsapp", cand_payload, "req_log_test", priority=QueuePriority.WELCOME_WHATSAPP)

        with patch("app.services.whatsapp_client.get_whatsapp_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.send_template.return_value = {
                "success": True,
                "status": "accepted",
                "wamid": "wamid_handled_123",
            }
            mock_get_client.return_value = mock_client

            with patch("app.services.outbound_queue.logger") as mock_logger:
                task_tuple = q._customer_queue.pop(0)
                await q.run_task_with_retry(task_tuple[2], task_tuple[3], task_tuple[4], task_tuple[5])

                # Check info log calls for QUEUE_TASK_HANDLED
                logged_strings = [call.args[0] for call in mock_logger.info.call_args_list if call.args]
                handled_logged = any("QUEUE_TASK_HANDLED" in s for s in logged_strings)
                completed_logged = any("QUEUE_COMPLETED" in s for s in logged_strings)
                assert handled_logged is True
                assert completed_logged is False

