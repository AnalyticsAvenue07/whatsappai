"""
test_final_production_forensic_fix_v2.py
========================================
Comprehensive automated verification suite (Part 2) verifying:
1. Shared Queue Starvation Isolation (Candidate Meta traffic vs CRM Baileys group notifications)
2. Meta Pacing Clock Isolation (WhatsAppPacingState id=1 for Meta vs id=2 for Baileys)
3. Non-Blocking Worker Pacing (No blocking sleep in worker loops; reactive yield)
4. Campaign Presentation Idempotency Isolation (No collision with fresh lead Day 2)
5. Campaign Suppression Error Code Preservation & Backfill (Never emit error_code=None)
6. Inbound Candidate Awakening (Immediate evaluation of deferred follow-ups)
7. Deferred Follow-Up Max Age Expiration (72h limit marks stale tasks as SKIPPED)
8. Cadence Preservation & Staged Recalculation (Relative to actual sent time)
9. Historical Failed Greeting Audit (Exact 7-category breakdown)
10. Meta 131049 Cooldown Enforcement (force_manual=True cannot bypass cooldown)
11. Resend Greeting Immutability (Original FAILED event untouched, brand new event created)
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
from app.services.campaign_scheduler import check_prior_permanent_provider_failure
from app.services.failed_message_recovery import audit_historical_failed_greetings, recover_failed_greeting
from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
from app.services.outbound_policy import OutboundPolicyManager, MessageCategory
from app.services.outbound_queue import OutboundQueue, QueueLane, QueuePriority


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
def lead_v2(in_memory_db):
    db = in_memory_db()
    lead = models.Lead(
        id=701,
        name="Test Candidate",
        phone="919876543210",
        email="candidate701@example.com",
        status="fresh",
        welcome_whatsapp_sent=False,
        greeting_sent_at=None,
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
# 1. Shared Queue Starvation Isolation
# ===========================================================================
def test_queue_starvation_isolation_crm_and_candidate(in_memory_db, lead_v2):
    """
    Verify that CRM Baileys notifications and Candidate Meta messages are
    strictly segregated into independent queues (_crm_queue and _customer_queue).
    Even when 20 CRM notifications arrive first, the candidate greeting is
    not queued behind them and sits at the head of the candidate queue.
    """
    q = OutboundQueue()
    with patch("app.services.outbound_queue.SessionLocal", in_memory_db):
        # 1. Push 20 CRM Baileys group notifications
        for i in range(20):
            crm_payload = {
                "lead_id": lead_v2.id,
                "crm_notification": True,
                "group_name": "Crm Updates",
                "phone": f"120363000000{i}@g.us",
                "message": f"Lead alert notification {i}",
                "channel": "crm_group",
                "message_type": "CRM_NOTIFICATION",
                "message_version": f"crm_{i}",
                "correlation_id": f"crm_alert_{i}",
            }
            enqueued = q.push("whatsapp", crm_payload, f"req_crm_{i}", priority=QueuePriority.CRM_NOTIFICATION)
            assert enqueued is True

        assert q.get_crm_queue_depth() == 20
        assert q.get_candidate_queue_depth() == 0

        # 2. Push 1 candidate welcome greeting
        candidate_payload = {
            "lead_id": lead_v2.id,
            "welcome_whatsapp": True,
            "phone": "919876543210",
            "template_name": "aa_freshlead_welcome_v1",
            "template_params": ["Test Candidate", "Data Analytics"],
            "message_type": "WELCOME_WHATSAPP",
            "correlation_id": "cand_welcome_1",
        }
        enqueued = q.push("whatsapp", candidate_payload, "req_cand_1", priority=QueuePriority.WELCOME_WHATSAPP)
        assert enqueued is True

        # 3. Assert lane isolation
        assert q.get_crm_queue_depth() == 20
        assert q.get_candidate_queue_depth() == 1
        assert q.get_queue_depth() == 21

        # 4. Candidate lane has the greeting immediately at index 0
        candidate_item = q._customer_queue[0]
        assert candidate_item[0] == QueuePriority.WELCOME_WHATSAPP
        assert candidate_item[3]["template_name"] == "aa_freshlead_welcome_v1"
        assert candidate_item[3]["lead_id"] == lead_v2.id


# ===========================================================================
# 2. Meta Pacing Clock Isolation
# ===========================================================================
@pytest.mark.asyncio
async def test_pacing_state_lane_isolation(in_memory_db, lead_v2):
    """
    Verify that completing a CRM Baileys notification updates WhatsAppPacingState(id=2)
    and NEVER touches WhatsAppPacingState(id=1). Candidate Meta traffic uses id=1.
    """
    q = OutboundQueue()
    with patch("app.services.outbound_queue.SessionLocal", in_memory_db):
        db = in_memory_db()
        try:
            # Initially no pacing states exist
            assert db.query(models.WhatsAppPacingState).count() == 0

            # Complete CRM notification
            crm_payload = {
                "lead_id": lead_v2.id,
                "crm_notification": True,
                "group_name": "Crm Updates",
                "phone": "120363000000@g.us",
                "message": "CRM alert",
            }
            await q._record_success_in_db("whatsapp", crm_payload, "req_crm_success")

            # Check DB: id=2 must exist with updated timestamp; id=1 must NOT exist
            pacing_crm = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 2).first()
            pacing_meta = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 1).first()

            assert pacing_crm is not None
            assert pacing_crm.last_send_at is not None
            assert pacing_meta is None

            # Complete Customer Meta notification
            cust_payload = {
                "lead_id": lead_v2.id,
                "welcome_whatsapp": True,
                "phone": "919876543210",
                "template_name": "aa_freshlead_welcome_v1",
            }
            await q._record_success_in_db("whatsapp", cust_payload, "req_cust_success")

            # Now id=1 must exist as well
            db.expire_all()
            pacing_meta_after = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 1).first()
            assert pacing_meta_after is not None
            assert pacing_meta_after.last_send_at is not None
        finally:
            db.close()


# ===========================================================================
# 3. Non-Blocking Worker Pacing
# ===========================================================================
@pytest.mark.asyncio
async def test_non_sleeping_worker_pacing(in_memory_db, lead_v2):
    """
    Verify that throttled recovery tasks yield reactively via wait_for timeout
    rather than freezing the thread with a blocking sleep(300s).
    """
    q = OutboundQueue()
    q.running = True

    # Seed WhatsAppPacingState(id=1) as sent 5 seconds ago
    db = in_memory_db()
    try:
        now_utc = datetime.now(timezone.utc)
        pstate = models.WhatsAppPacingState(
            id=1,
            last_send_at=now_utc - timedelta(seconds=5),
            hourly_send_count=1,
        )
        db.add(pstate)
        db.commit()
    finally:
        db.close()

    with patch("app.services.outbound_queue.SessionLocal", in_memory_db):
        # Enqueue a throttled recovery task requiring 300s elapsed
        throttled_payload = {
            "lead_id": lead_v2.id,
            "phone": "919876543210",
            "message": "Throttled message",
            "_recovery_throttle": 300.0,
            "event_id": 999,
        }
        q._customer_queue.append((
            QueuePriority.CAMPAIGN,
            1,
            "whatsapp",
            throttled_payload,
            "req_throttled",
            "key_throttled",
        ))

        # Run worker loop for a brief window: it should check pacing, see elapsed < 300,
        # and wait with timeout without raising an error or blocking indefinitely
        worker_task = asyncio.create_task(q._customer_worker())
        await asyncio.sleep(0.15)
        q.running = False
        q._customer_event.set()
        await worker_task

        # Task remains in queue because it was throttled, but worker did not crash
        assert len(q._customer_queue) == 1


# ===========================================================================
# 4. Campaign Presentation Idempotency Isolation
# ===========================================================================
def test_campaign_presentation_idempotency_isolation(in_memory_db, lead_v2):
    """
    Verify that a prior CAMPAIGN_DAY_2 event does NOT suppress a presentation
    schedule Day 2 template (aa_pres_sched_day2_followup).
    Verify that an identical presentation schedule Day 2 DOES get suppressed.
    """
    db = in_memory_db()
    try:
        # 1. Lead has received fresh lead drip Day 2
        prior_fresh_day2 = models.CommunicationEvent(
            lead_id=lead_v2.id,
            channel="whatsapp",
            message_type="CAMPAIGN_DAY_2",
            template_name="aa_freshlead_day2_drip",
            delivery_status="DELIVERED",
            created_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        db.add(prior_fresh_day2)
        db.commit()

        # 2. Evaluate presentation schedule Day 2
        pres_idemp_key = f"campaign:presentation_schedule_day_2:{lead_v2.id}"
        valid, reason = OutboundPolicyManager.validate_and_log_outbound(
            db=db,
            to=lead_v2.phone,
            message="Presentation Day 2 message",
            category=MessageCategory.CAMPAIGN,
            originating_module="campaign_scheduler",
            request_id="test_pres_d2",
            lead_id=lead_v2.id,
            idempotency_key=pres_idemp_key,
        )
        # MUST BE VALID — not suppressed by prior_fresh_day2!
        assert valid is True, f"Expected valid=True but got reason: {reason}"

        # 3. Now insert a presentation Day 2 event
        pres_event = models.CommunicationEvent(
            lead_id=lead_v2.id,
            channel="whatsapp",
            message_type="CAMPAIGN_PRES_DAY_2",
            template_name="aa_pres_sched_day2_followup",
            delivery_status="SENT",
            created_at=datetime.now(timezone.utc),
        )
        db.add(pres_event)
        db.commit()

        # 4. Evaluate presentation schedule Day 2 again
        valid2, reason2 = OutboundPolicyManager.validate_and_log_outbound(
            db=db,
            to=lead_v2.phone,
            message="Presentation Day 2 message",
            category=MessageCategory.CAMPAIGN,
            originating_module="campaign_scheduler",
            request_id="test_pres_d2_dup",
            lead_id=lead_v2.id,
            idempotency_key=pres_idemp_key,
        )
        # MUST BE SUPPRESSED as duplicate presentation
        assert valid2 is False
        assert "duplicate" in reason2.lower() or "suppressed" in reason2.lower()
    finally:
        db.close()


# ===========================================================================
# 5. Campaign Suppression Error Code Preservation & Backfill
# ===========================================================================
def test_campaign_suppression_error_code_preservation(in_memory_db, lead_v2):
    """
    Verify that check_prior_permanent_provider_failure extracts and backfills
    the error code, never returning error_code=None.
    """
    db = in_memory_db()
    try:
        # Create a DEAD_LETTER event with null provider_error_code but error in failure_reason
        dead_ev = models.CommunicationEvent(
            lead_id=lead_v2.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            delivery_status="DEAD_LETTER",
            failure_reason="[Meta Cloud API 131049] Recipient is restricted by WhatsApp policy",
            provider_error_code=None,
            created_at=datetime.now(timezone.utc) - timedelta(hours=2),
        )
        db.add(dead_ev)
        db.commit()

        has_perm, err_code = check_prior_permanent_provider_failure(db, lead_v2)
        assert has_perm is True
        assert err_code == 131049

        # Verify backfill on the record
        db.refresh(dead_ev)
        assert dead_ev.provider_error_code == 131049

        # Case 2: Lead has provider_retry_blocked=True
        lead_v2.provider_retry_blocked = True
        db.commit()
        has_perm2, err_code2 = check_prior_permanent_provider_failure(db, lead_v2)
        assert has_perm2 is True
        assert err_code2 == 131049
    finally:
        db.close()


# ===========================================================================
# 6. Inbound Candidate Awakening (Immediate Evaluation)
# ===========================================================================
@pytest.mark.asyncio
async def test_inbound_awakening_immediate_evaluation_of_deferred(in_memory_db, lead_v2):
    """
    Verify that evaluate_lead_followups immediately processes a DEFERRED_WINDOW_CLOSED
    follow-up when called (e.g. upon inbound message awakening).
    """
    db = in_memory_db()
    now_utc = datetime.now(timezone.utc)
    try:
        fu = models.LeadFollowupSchedule(
            lead_id=lead_v2.id,
            followup_type="INITIAL_5M",
            scheduled_at=now_utc - timedelta(minutes=10),
            status="DEFERRED_WINDOW_CLOSED",
            idempotency_key=f"lead:{lead_v2.id}:initial_followup:5m:1",
        )
        db.add(fu)
        db.commit()
        fu_id = fu.id
    finally:
        db.close()

    scheduler = get_followup_scheduler()
    with patch("app.services.followup_scheduler.SessionLocal", in_memory_db), \
         patch.object(scheduler, "_process_single_followup", new_callable=AsyncMock) as mock_proc:
        processed_count = await scheduler.evaluate_lead_followups(lead_v2.id)
        assert processed_count == 1
        mock_proc.assert_awaited_once()
        call_args = mock_proc.await_args[0]
        assert call_args[0] == fu_id


# ===========================================================================
# 7. Deferred Follow-Up Max Age Expiration (72h Limit)
# ===========================================================================
@pytest.mark.asyncio
async def test_inbound_awakening_expires_stale_deferred_followup(in_memory_db, lead_v2):
    """
    Verify that a follow-up deferred longer than FOLLOWUP_MAX_DEFER_HOURS (72h)
    is marked SKIPPED with reason 'deferred_exceeded_72h'.
    """
    db = in_memory_db()
    now_utc = datetime.now(timezone.utc)
    try:
        stale_dt = now_utc - timedelta(hours=80)
        fu = models.LeadFollowupSchedule(
            lead_id=lead_v2.id,
            followup_type="INITIAL_5M",
            scheduled_at=stale_dt,
            intended_at=stale_dt,
            status="DEFERRED",
            idempotency_key=f"lead:{lead_v2.id}:initial_followup:5m:stale",
        )
        db.add(fu)
        db.commit()
        fu_id = fu.id
    finally:
        db.close()

    scheduler = get_followup_scheduler()
    with patch("app.services.followup_scheduler.SessionLocal", in_memory_db), \
         patch.object(scheduler, "_process_single_followup", new_callable=AsyncMock) as mock_proc:
        processed_count = await scheduler.evaluate_lead_followups(lead_v2.id)
        assert processed_count == 0
        mock_proc.assert_not_awaited()

    db = in_memory_db()
    try:
        expired_fu = db.query(models.LeadFollowupSchedule).filter(models.LeadFollowupSchedule.id == fu_id).first()
        assert expired_fu.status == "SKIPPED"
        assert "deferred_exceeded_72h" in str(expired_fu.cancel_reason)
    finally:
        db.close()


# ===========================================================================
# 8. Cadence Preservation & Staged Recalculation
# ===========================================================================
def test_cadence_recalculation_from_delayed_sent_time(in_memory_db, lead_v2):
    """
    Verify that when INITIAL_5M is dispatched late, subsequent stages
    (INITIAL_30M, INITIAL_1H, INITIAL_6H) are postponed relative to
    the actual sent timestamp.
    """
    db = in_memory_db()
    try:
        # Simulate business hours (e.g. 10:00 UTC = 15:30 IST)
        actual_sent_at = datetime(2026, 9, 9, 10, 0, 0, tzinfo=timezone.utc)

        fu_30m = models.LeadFollowupSchedule(
            lead_id=lead_v2.id,
            followup_type="INITIAL_30M",
            scheduled_at=actual_sent_at,
            status="PENDING",
            idempotency_key=f"lead:{lead_v2.id}:30m",
        )
        fu_1h = models.LeadFollowupSchedule(
            lead_id=lead_v2.id,
            followup_type="INITIAL_1H",
            scheduled_at=actual_sent_at,
            status="PENDING",
            idempotency_key=f"lead:{lead_v2.id}:1h",
        )
        fu_6h = models.LeadFollowupSchedule(
            lead_id=lead_v2.id,
            followup_type="INITIAL_6H",
            scheduled_at=actual_sent_at,
            status="DEFERRED",
            idempotency_key=f"lead:{lead_v2.id}:6h",
        )
        db.add_all([fu_30m, fu_1h, fu_6h])
        db.commit()

        # Run postponement relative to actual_sent_at
        crud.postpone_subsequent_initial_followups(db, lead_v2.id, "INITIAL_5M", actual_sent_at)

        db.refresh(fu_30m)
        db.refresh(fu_1h)
        db.refresh(fu_6h)

        # 30m offset from 5m is 25 minutes
        expected_30m = actual_sent_at + timedelta(minutes=25)
        # 1h offset from 5m is 55 minutes
        expected_1h = actual_sent_at + timedelta(minutes=55)

        fu_30m_dt = fu_30m.scheduled_at.replace(tzinfo=timezone.utc) if fu_30m.scheduled_at.tzinfo is None else fu_30m.scheduled_at
        fu_1h_dt = fu_1h.scheduled_at.replace(tzinfo=timezone.utc) if fu_1h.scheduled_at.tzinfo is None else fu_1h.scheduled_at

        assert abs((fu_30m_dt - expected_30m).total_seconds()) < 60
        assert abs((fu_1h_dt - expected_1h).total_seconds()) < 60
    finally:
        db.close()


# ===========================================================================
# 9. Historical Failed Greeting Audit Breakdown
# ===========================================================================
def test_audit_historical_failed_greetings_breakdown(in_memory_db):
    """
    Verify that audit_historical_failed_greetings categorizes failed greetings into:
      - eligible_retry
      - cooldown_131049
      - permanent_error
      - invalid_data
      - already_recovered
      - cancelled
    """
    db = in_memory_db()
    now_utc = datetime.now(timezone.utc)
    try:
        # Lead 1: Cooldown 131049
        l1 = models.Lead(id=801, name="L1", phone="919000000001", status="fresh", provider_retry_blocked=True, next_retry_at=now_utc + timedelta(hours=10))
        ev1 = models.CommunicationEvent(id=801, lead_id=801, channel="whatsapp", message_type="WELCOME_WHATSAPP", delivery_status="FAILED", provider_error_code=131049, created_at=now_utc)

        # Lead 2: Permanent error 131026
        l2 = models.Lead(id=802, name="L2", phone="919000000002", status="fresh")
        ev2 = models.CommunicationEvent(id=802, lead_id=802, channel="whatsapp", message_type="WELCOME_WHATSAPP", delivery_status="FAILED", provider_error_code=131026, created_at=now_utc)

        # Lead 3: Invalid data (invalid phone)
        l3 = models.Lead(id=803, name="L3", phone="000", status="fresh")
        ev3 = models.CommunicationEvent(id=803, lead_id=803, channel="whatsapp", message_type="WELCOME_WHATSAPP", delivery_status="FAILED", failure_reason="Invalid phone", created_at=now_utc)

        # Lead 4: Already recovered
        l4 = models.Lead(id=804, name="L4", phone="919000000004", status="fresh")
        ev4_fail = models.CommunicationEvent(id=804, lead_id=804, channel="whatsapp", message_type="WELCOME_WHATSAPP", delivery_status="FAILED", created_at=now_utc - timedelta(hours=1))
        ev4_ok = models.CommunicationEvent(id=805, lead_id=804, channel="whatsapp", message_type="WELCOME_WHATSAPP", delivery_status="DELIVERED", created_at=now_utc)

        # Lead 5: Cancelled (opted out)
        l5 = models.Lead(id=805, name="L5", phone="919000000005", status="fresh", opted_out=True)
        ev5 = models.CommunicationEvent(id=806, lead_id=805, channel="whatsapp", message_type="WELCOME_WHATSAPP", delivery_status="FAILED", created_at=now_utc)

        # Lead 6: Eligible retry (transient error e.g. 500)
        l6 = models.Lead(id=806, name="L6", phone="919000000006", status="fresh")
        ev6 = models.CommunicationEvent(id=807, lead_id=806, channel="whatsapp", message_type="WELCOME_WHATSAPP", delivery_status="FAILED", provider_error_code=500, created_at=now_utc)

        db.add_all([l1, ev1, l2, ev2, l3, ev3, l4, ev4_fail, ev4_ok, l5, ev5, l6, ev6])
        db.commit()

        metrics = audit_historical_failed_greetings(db)

        assert metrics["total_failed_greetings"] == 6
        assert metrics["cooldown_131049"] == 1
        assert metrics["permanent_error"] == 1
        assert metrics["invalid_data"] == 1
        assert metrics["already_recovered"] == 1
        assert metrics["cancelled"] == 1
        assert metrics["eligible_retry"] == 1
    finally:
        db.close()


# ===========================================================================
# 10. Meta 131049 Cooldown Enforcement
# ===========================================================================
@pytest.mark.asyncio
async def test_131049_cooldown_blocks_resend_even_with_force_manual(in_memory_db):
    """
    Verify that resend_failed_greeting strictly refuses to resend while
    in cooldown, even when force_manual=True.
    """
    db = in_memory_db()
    now_utc = datetime.now(timezone.utc)
    try:
        lead = models.Lead(
            id=901,
            name="Restricted User",
            phone="919000000901",
            status="fresh",
            provider_retry_blocked=True,
            next_retry_at=now_utc + timedelta(hours=12),
        )
        ev = models.CommunicationEvent(
            id=901,
            lead_id=901,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            delivery_status="FAILED",
            provider_error_code=131049,
            created_at=now_utc - timedelta(hours=1),
        )
        db.add_all([lead, ev])
        db.commit()

        res = await recover_failed_greeting(lead_id=901, force_manual=True, db=db)
        assert res["success"] is False
        assert res["code"] == "PROVIDER_RECIPIENT_RESTRICTED"
        assert res["provider_error_code"] == 131049
        assert "cooldown" in res["message"].lower() or "restricting" in res["message"].lower()
    finally:
        db.close()


# ===========================================================================
# 11. Resend Greeting Immutability (New Event Created)
# ===========================================================================
@pytest.mark.asyncio
async def test_greeting_resend_creates_new_event_immutable_failure(in_memory_db):
    """
    Verify that resending an eligible greeting does NOT overwrite the original
    failed CommunicationEvent. Instead, it creates a brand new CommunicationEvent.
    """
    db = in_memory_db()
    now_utc = datetime.now(timezone.utc)
    try:
        lead = models.Lead(
            id=902,
            name="Eligible User",
            phone="919000000902",
            status="fresh",
            provider_retry_blocked=False,
        )
        orig_ev = models.CommunicationEvent(
            id=902,
            lead_id=902,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            template_name="aa_freshlead_welcome_v1",
            template_params=["Eligible User", "Data Science"],
            delivery_status="FAILED",
            provider_error_code=500,
            failure_reason="Transient provider 500 error",
            created_at=now_utc - timedelta(hours=1),
        )
        db.add_all([lead, orig_ev])
        db.commit()

        mock_client = MagicMock()
        mock_client.send_template = AsyncMock(return_value={
            "success": True,
            "status": "accepted",
            "wamid": "wamid.HBgLOTA5OTAwMDAwOTAy",
            "rendered_body": "Hello Eligible User, welcome to Data Science!",
        })

        with patch("app.services.failed_message_recovery.get_whatsapp_client", return_value=mock_client), \
             patch("app.services.failed_message_recovery.is_business_hours", return_value=True):
            res = await recover_failed_greeting(lead_id=902, db=db)

            assert res["success"] is True
            assert res["status"] == "accepted"
            new_event_id = res["new_event_id"]
            assert new_event_id != 902

            # Refresh original event
            db.refresh(orig_ev)
            # Original MUST remain FAILED (immutable failure record)
            assert orig_ev.delivery_status == "FAILED"
            assert orig_ev.id == 902

            # New event must exist in SENT / accepted status
            new_ev = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.id == new_event_id).first()
            assert new_ev is not None
            assert new_ev.delivery_status == "SENT"
            assert new_ev.wamid == "wamid.HBgLOTA5OTAwMDAwOTAy"
            assert new_ev.template_params == ["Eligible", "Lokha"]
    finally:
        db.close()
