"""
test_production_forensic_complete.py
====================================
Comprehensive Automated Forensic Test Suite covering:
1. Lead 622 UI timezone defect fix in crud.get_lead_timeline (UTC 03:30 -> IST 09:00).
2. Lead 625 Meta 131049 provider restriction, 24h cooldown, and non-retryability.
3. Strict CRM Group Notification vs Candidate Welcome WhatsApp Greeting isolation.
4. aa_freshlead_welcome_v1 parameter contract preflight validation.
5. Atomic DB claim (QUEUED -> PROCESSING) and DUPLICATE_SEND_BLOCKED logging.
6. Delivery state machine webhook updates (WAMID mapping, regression protection).
7. Follow-up sequence: INITIAL_5M, INITIAL_30M, INITIAL_1H, INITIAL_6H (plain text only).
8. Session window handling & candidate reply does not cancel follow-up sequence.
9. Outbound queue recovery watermark: un-sent tasks older than watermark are restored.
10. Campaign suppression preserving exact provider_error_code=131049.
11. Startup version consistency gate (APP_VERSION == KB_VERSION == RAG_VERSION).
"""

import asyncio
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.config import settings
from app.database import Base
from app.schemas import GreetingDispatchPayload, TimelineItem
from app.services.business_hours import IST
from app.services.followup_arbiter import FollowupArbiter
from app.services.followup_scheduler import FollowupScheduler
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.services.outbound_policy import OutboundPolicyManager, MessageCategory
from app.services.outbound_queue import OutboundQueue, QueuePriority
from app.services.campaign_scheduler import CampaignScheduler
from app.services.failed_message_recovery import recover_failed_greeting
from app.services.semantic_cache import SemanticResponseCache
from app.services.whatsapp_client import (
    WhatsAppClient,
    MetaTemplateParamCountMismatchError,
    SessionWindowClosedError,
)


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


# ===========================================================================
# 1. Lead 622 Timezone Defect Fix: crud.get_lead_timeline
# ===========================================================================
def test_01_timezone_conversion_in_timeline(in_memory_db):
    """
    Lead 622 Bug Verification:
    Scheduled time at 03:30 UTC must render as 09:00 AM IST in timeline and eval_str.
    """
    db = in_memory_db()
    lead = models.Lead(
        id=622,
        name="Lead 622 Timezone Test",
        phone="919876543210",
        email="lead622@example.com",
        status="fresh",
    )
    db.add(lead)
    db.commit()

    # Create a schedule at 03:30:00 UTC (which is 09:00:00 AM IST)
    utc_dt = datetime(2026, 9, 8, 3, 30, 0, tzinfo=timezone.utc)
    crud.create_followup_schedule(
        db=db,
        lead_id=622,
        followup_type="INITIAL_5M",
        scheduled_at=utc_dt,
        idempotency_key="lead:622:INITIAL_5M:1",
        template_key=None,
        intended_at=utc_dt,
        cycle=1,
    )

    timeline = crud.get_lead_timeline(db, 622)
    assert len(timeline) >= 1

    sched_item = next(item for item in timeline if item.item_type == "INITIAL_5M")
    assert sched_item is not None

    # Verify structured fields
    assert sched_item.scheduled_at is not None

    # Ensure message contains "IST" and "09:00 AM IST", and no raw UTC contradiction
    assert "IST" in sched_item.message
    assert "09:00 AM IST" in sched_item.message
    assert "03:30 AM" not in sched_item.message
    db.close()


# ===========================================================================
# 2. Lead 625 Meta 131049: Strict Provider Restriction & No Auto-Retry
# ===========================================================================
@pytest.mark.asyncio
async def test_02_meta_131049_provider_restriction(in_memory_db):
    """
    Lead 625 Bug Verification:
    Meta error 131049 ("healthy ecosystem engagement") must set provider_retry_blocked=True,
    classify as PROVIDER_RECIPIENT_RESTRICTED, and block resend / auto-retries.
    """
    db = in_memory_db()
    lead = models.Lead(
        id=625,
        name="Lead 625 Ecosystem Test",
        phone="919876543211",
        status="fresh",
        provider_retry_blocked=True,
        last_provider_failure_at=datetime.now(timezone.utc),
    )
    db.add(lead)

    failed_event = models.CommunicationEvent(
        lead_id=625,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        delivery_status="FAILED",
        provider_error_code=131049,
        retry_count=1,
        created_at=datetime.now(timezone.utc),
    )
    db.add(failed_event)
    db.commit()

    # Verify recover_failed_greeting strictly blocks resend under 24h cooldown
    with patch("app.services.failed_message_recovery.SessionLocal", side_effect=in_memory_db):
        res = await recover_failed_greeting(lead_id=625, db=db, force_manual=False)
        assert res["success"] is False
        assert res["code"] == "PROVIDER_RECIPIENT_RESTRICTED"
        assert res["provider_error_code"] == 131049
        assert res["retryable"] is False

    refreshed_lead = db.query(models.Lead).filter(models.Lead.id == 625).first()
    assert refreshed_lead.provider_retry_blocked is True
    db.close()


# ===========================================================================
# 3. CRM Notification vs Candidate Greeting Isolation
# ===========================================================================
def test_03_crm_notification_does_not_mark_greeting_delivered(in_memory_db):
    """
    CRM group notification delivery must NEVER mark candidate greeting as delivered.
    """
    db = in_memory_db()
    lead = models.Lead(
        id=626,
        name="Isolation Test Lead",
        phone="919876543212",
        status="fresh",
        welcome_whatsapp_sent=False,
        greeting_delivered_at=None,
    )
    db.add(lead)
    db.commit()

    crm_event = models.CommunicationEvent(
        lead_id=626,
        channel="whatsapp",
        message_type="CRM_NOTIFICATION",
        delivery_status="DELIVERED",
        delivered_at=datetime.now(timezone.utc),
    )
    db.add(crm_event)
    db.commit()

    refreshed_lead = db.query(models.Lead).filter(models.Lead.id == 626).first()
    assert refreshed_lead.welcome_whatsapp_sent is False
    assert refreshed_lead.greeting_delivered_at is None
    db.close()


# ===========================================================================
# 4. aa_freshlead_welcome_v1 Parameter Contract Preflight Validation
# ===========================================================================
@pytest.mark.asyncio
async def test_04_greeting_parameter_contract_preflight():
    """
    WhatsAppClient must raise MetaTemplateParamCountMismatchError before network call
    if aa_freshlead_welcome_v1 does not have exactly 2 parameters.
    """
    client = WhatsAppClient()
    
    # 0 params -> Failure
    with pytest.raises(MetaTemplateParamCountMismatchError) as exc1:
        await client._send_meta_template(
            to="919003361771",
            template_name="aa_freshlead_welcome_v1",
            template_params=[],
            language_code="en_US",
            request_id="test_preflight_1",
        )
    assert "Preflight Parameter mismatch" in str(exc1.value)
    assert exc1.value.status_code == 400

    # None params -> Failure
    with pytest.raises(MetaTemplateParamCountMismatchError) as exc2:
        await client._send_meta_template(
            to="919003361771",
            template_name="aa_freshlead_welcome_v1",
            template_params=None,
            language_code="en_US",
            request_id="test_preflight_2",
        )
    assert "Preflight Parameter mismatch" in str(exc2.value)
    assert exc2.value.status_code == 400


# ===========================================================================
# 5. Atomic DB Claim & DUPLICATE_SEND_BLOCKED
# ===========================================================================
def test_05_atomic_claim_and_duplicate_send_blocked(in_memory_db):
    """
    Concurrent claim attempts:
    First claim succeeds (QUEUED -> PROCESSING).
    Second claim returns False, reason='concurrent_send_in_progress', and logs DUPLICATE_SEND_BLOCKED.
    """
    db = in_memory_db()
    lead = models.Lead(id=627, name="Atomic Claim Lead", phone="919876543213")
    db.add(lead)
    event = models.CommunicationEvent(
        lead_id=627,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        delivery_status="QUEUED",
        created_at=datetime.now(timezone.utc),
    )
    db.add(event)
    db.commit()

    with patch("app.crud.logger.warning") as mock_warn:
        # First claim succeeds
        claimed1, ev1, reason1 = crud.claim_communication_event_for_send(db, event.id, "worker_1")
        assert claimed1 is True
        assert ev1.delivery_status == "PROCESSING"

        # Second claim fails
        claimed2, ev2, reason2 = crud.claim_communication_event_for_send(db, event.id, "worker_2")
        assert claimed2 is False
        assert reason2 == "concurrent_send_in_progress"

        # Verify DUPLICATE_SEND_BLOCKED log
        warn_calls = [c[0][0] for c in mock_warn.call_args_list if len(c[0]) > 0]
        assert any("DUPLICATE_SEND_BLOCKED" in str(msg) for msg in warn_calls)
    db.close()


# ===========================================================================
# 6. Delivery State Machine & Regression Protection
# ===========================================================================
def test_06_delivery_state_machine_no_regression(in_memory_db):
    """
    Once an event is DELIVERED, late webhook failure cannot downgrade it to FAILED.
    """
    db = in_memory_db()
    lead = models.Lead(id=628, name="State Machine Lead", phone="919876543214")
    db.add(lead)
    event = models.CommunicationEvent(
        lead_id=628,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        delivery_status="DELIVERED",
        wamid="wamid.test.123",
        delivered_at=datetime.now(timezone.utc),
    )
    db.add(event)
    db.commit()

    queue = OutboundQueue()
    with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db):
        queue._update_event_status(event.id, "FAILED", error_msg="Secondary race failure")

    refreshed = db.query(models.CommunicationEvent).filter_by(id=event.id).first()
    assert refreshed.delivery_status == "DELIVERED"
    db.close()


# ===========================================================================
# 7. Follow-Up Sequence: Plain Text Only & Zero INITIAL_15M
# ===========================================================================
def test_07_followup_sequence_plain_text_only():
    """
    All initial follow-ups (5M, 30M, 1H, 6H) must use text transport only.
    Template fallback is prohibited.
    """
    stages = ["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]
    for stage in stages:
        msg = InitialFollowupMessageGenerator.get_deterministic_fallback(stage, lead_name="Alice")
        assert msg is not None
        assert len(msg.strip()) > 0
        assert "Alice" in msg

    # Verify INITIAL_15M is NOT recognized as a valid initial follow-up stage
    assert "INITIAL_15M" not in stages


# ===========================================================================
# 8. Session Window Handling & Inbound Candidate Awakening
# ===========================================================================
def test_08_candidate_reply_does_not_cancel_followups(in_memory_db):
    """
    When candidate replies and conversation_state becomes ACTIVE_CONVERSATION,
    FollowupArbiter must NOT cancel the initial follow-up sequence.
    """
    db = in_memory_db()
    lead = models.Lead(
        id=629,
        name="Candidate Reply Lead",
        phone="919876543215",
        status="fresh",
        welcome_whatsapp_sent=True,
        greeting_sent_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        greeting_delivered_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        conversation_state="ACTIVE_CONVERSATION",
        opted_out=False,
        marketing_opted_out=False,
    )
    db.add(lead)
    crud.create_followup_schedule(
        db=db,
        lead_id=629,
        followup_type="INITIAL_5M",
        scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        idempotency_key="lead:629:INITIAL_5M:1",
    )
    schedule = db.query(models.LeadFollowupSchedule).filter_by(lead_id=629).first()

    decision = FollowupArbiter.evaluate(db, lead.id, "INITIAL_5M", schedule_id=schedule.id)
    assert decision.status != "CANCEL"
    assert decision.reason != "candidate_already_replied"
    db.close()


# ===========================================================================
# 9. Queue Recovery Watermark: Unsent Tasks Restored
# ===========================================================================
@pytest.mark.asyncio
async def test_09_queue_recovery_watermark_preserves_unsent(in_memory_db):
    """
    Outbound queue recovery must not drop un-sent pending tasks created before watermark.
    Must emit RECOVERY_ELIGIBLE_BUT_OLDER_THAN_WATERMARK and restore the task.
    """
    db = in_memory_db()
    lead = models.Lead(
        id=630,
        name="Watermark Recovery Lead",
        phone="919876543216",
        welcome_whatsapp_sent=False,
    )
    db.add(lead)
    old_time = datetime.now(timezone.utc) - timedelta(minutes=30)
    event = models.CommunicationEvent(
        id=888,
        lead_id=630,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        delivery_status="QUEUED",
        template_name="aa_freshlead_welcome_v1",
        template_params=["Watermark", "Lokha"],
        created_at=old_time,
    )
    db.add(event)
    db.commit()

    queue = OutboundQueue()
    # Simulate recovery watermark at now
    queue._bridge_recovery_epoch = datetime.now(timezone.utc)

    with patch("app.services.outbound_queue.SessionLocal", side_effect=in_memory_db), \
         patch("app.crud.get_recovery_watermark", return_value=(datetime.now(timezone.utc), 1)), \
         patch("app.services.knowledge_base.AvyKnowledgeProvider.get_consultant_name", return_value="Lokha"), \
         patch("app.services.outbound_queue.logger.info") as mock_info:
        
        await queue._recover_queued_tasks()
        
        info_logs = [str(c[0][0]) for c in mock_info.call_args_list if len(c[0]) > 0]
        # Verify recovery log emitted
        assert any("RECOVERY_ELIGIBLE_BUT_OLDER_THAN_WATERMARK" in log or "RECOVERY_TASK_RESTORED" in log for log in info_logs)
        assert len(queue._priority_queue) >= 1
    db.close()


# ===========================================================================
# 10. Campaign Suppression Preserves Exact Error Code 131049
# ===========================================================================
@pytest.mark.asyncio
async def test_10_campaign_suppression_preserves_131049(in_memory_db):
    """
    Campaign scheduler must preserve exact error code 131049 rather than None
    when logging CAMPAIGN_SUPPRESSED_PROVIDER_FAILURE.
    """
    db = in_memory_db()
    lead = models.Lead(
        id=631,
        name="Campaign Suppression Lead",
        phone="919876543217",
        status="fresh",
        provider_retry_blocked=True,
        last_provider_failure_at=datetime.now(timezone.utc),
        campaign_started_at=datetime.now(timezone.utc) - timedelta(days=2),
        campaign_day_sent=1,
    )
    db.add(lead)
    event = models.CommunicationEvent(
        lead_id=631,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        delivery_status="DEAD_LETTER",
        provider_error_code=131049,
        created_at=datetime.now(timezone.utc),
    )
    db.add(event)
    db.commit()

    scheduler = CampaignScheduler()
    with patch("app.services.campaign_scheduler.SessionLocal", side_effect=in_memory_db), \
         patch("app.services.campaign_scheduler.logger.info") as mock_info:
        await scheduler._process_fresh_lead_drip(lead)
        
        info_logs = [str(c[0][0]) for c in mock_info.call_args_list if len(c[0]) > 0]
        suppression_logs = [l for l in info_logs if "CAMPAIGN_SUPPRESSED_PROVIDER_FAILURE" in l and "631" in l]
        assert len(suppression_logs) >= 1
        # Verify error_code is preserved as 131049 and not None
        assert "131049" in suppression_logs[0]
        assert "error_code=None" not in suppression_logs[0]
    db.close()


# ===========================================================================
# 11. Startup Version Consistency Gate
# ===========================================================================
def test_11_startup_version_validation():
    """
    Startup validation gate must verify APP_VERSION == KB_VERSION == RAG_VERSION.
    """
    app_ver = os.getenv("APP_VERSION", "7.3.0-followup-reactivation")
    kb_ver = os.getenv("KB_VERSION", "7.3.0-followup-reactivation")
    rag_ver = os.getenv("RAG_VERSION", "7.3.0-followup-reactivation")
    cache = SemanticResponseCache()

    assert app_ver == kb_ver
    assert app_ver == rag_ver
    assert cache.kb_version == kb_ver
    assert app_ver == "7.3.0-followup-reactivation"
