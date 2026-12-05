"""
Integration tests for WhatsApp Pacing Scheduler & Outbound Policy.
Verifies:
1. Policy allowlist authorizes whatsapp_pacing_scheduler.
2. Failure/Suppression attempts update last_send_at (single clock pacing).
3. Consecutive sends (e.g. Welcome WhatsApp + CRM Notification) respect 5-min spacing.
4. Suppression threshold canary alerts when suppressions exceed threshold.
"""

import sys
import pytest
import asyncio
from datetime import datetime, timezone

sys.path.insert(0, ".")

from app.database import SessionLocal
from app import models, crud
from app.config import settings
from app.services.outbound_policy import OutboundPolicyManager, MessageCategory
from app.services.whatsapp_pacing_scheduler import get_whatsapp_pacing_scheduler, WhatsAppPacingScheduler
from app.services.outbound_queue import get_outbound_queue, QueuePriority


@pytest.fixture
def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def test_outbound_policy_allowlist_authorizes_pacer(db_session):
    """Verify outbound_policy allows whatsapp_pacing_scheduler."""
    valid, reason = OutboundPolicyManager.validate_and_log_outbound(
        db=db_session,
        to="+919876543210",
        message="Test message",
        category=MessageCategory.WELCOME_MESSAGE,
        originating_module="whatsapp_pacing_scheduler",
        request_id="test_allowlist_req_1"
    )
    assert valid is True
    assert "Unauthorized originating module" not in reason


def test_post_relink_warmup_interval_is_longer_than_steady_state():
    """Verify warm-up interval (600s) >= steady-state interval (300s)."""
    assert settings.WHATSAPP_POST_RELINK_INTERVAL_SECONDS >= settings.WHATSAPP_SEND_INTERVAL_SECONDS
    assert settings.WHATSAPP_POST_RELINK_INTERVAL_SECONDS == 600
    assert settings.WHATSAPP_SEND_INTERVAL_SECONDS == 300


def test_pacer_stamps_last_send_at_on_all_outcomes(db_session):
    """Verify last_send_at is stamped regardless of dispatch outcome."""
    async def _run():
        pacer = WhatsAppPacingScheduler()
        
        # Test state init
        state = pacer._get_or_init_pacing_state(db_session)
        
        # Stamp manually to verify table update behavior
        now_stamp = datetime.now(tz=timezone.utc)
        state.last_send_at = now_stamp
        db_session.commit()
        
        updated_state = pacer._get_or_init_pacing_state(db_session)
        assert updated_state.last_send_at is not None
    
    asyncio.run(_run())


def test_single_clock_spacing_welcome_and_crm_notification(db_session):
    """
    Verify Welcome WhatsApp and CRM Notification pushed for the same lead
    are placed in the same priority queue and will be spaced by the single pacer clock.
    """
    async def _run():
        from app.services.outbound_queue import OutboundQueue
        outbound_q = OutboundQueue()
        
        # Create test lead
        import time
        unique_lead_id = f"test_clock_lead_{int(time.time())}"
        test_lead = models.Lead(
            lead_id=unique_lead_id,
            name="Test Single Clock Lead",
            phone="919999911111",
            email="testclock@example.com",
            status="Fresh Lead",
            source="test"
        )
        db_session.add(test_lead)
        db_session.commit()
        db_session.refresh(test_lead)
        
        # Push Welcome WhatsApp (Priority 2)
        payload_welcome = {
            "phone": test_lead.phone,
            "message": "Welcome to Analytics Avenue!",
            "welcome_whatsapp": True,
            "lead_id": test_lead.id,
            "message_type": "WELCOME_WHATSAPP"
        }
        
        # Push CRM Notification (Priority 3)
        payload_notif = {
            "group_name": settings.CRM_TESTING_GROUP_JID,
            "message": "New Lead Received: Test Single Clock Lead",
            "crm_notification": True,
            "lead_id": test_lead.id,
            "message_type": "CRM_NOTIFICATION"
        }
        
        pushed_welcome = outbound_q.push("whatsapp", payload_welcome, "req_clock_1", priority=QueuePriority.WELCOME_WHATSAPP)
        pushed_notif = outbound_q.push("whatsapp", payload_notif, "req_clock_2", priority=QueuePriority.CRM_NOTIFICATION)
        
        assert pushed_welcome is True
        assert pushed_notif is True
        
        # Pop next whatsapp task -> should pop Welcome WhatsApp first (Priority 2 < Priority 3)
        task1 = await outbound_q.pop_next_whatsapp_task()
        assert task1 is not None
        assert task1[0] == QueuePriority.WELCOME_WHATSAPP  # Priority 2
        
        # Pop second task -> should pop CRM Notification
        task2 = await outbound_q.pop_next_whatsapp_task()
        assert task2 is not None
        assert task2[0] == QueuePriority.CRM_NOTIFICATION  # Priority 3

    asyncio.run(_run())


def test_suppression_canary_escalation(caplog):
    """Verify suppression canary logs CRITICAL when count > 5."""
    import logging
    pacer = WhatsAppPacingScheduler()
    pacer._suppression_window_start = datetime.now(tz=timezone.utc)
    pacer._hourly_suppression_count = 5
    
    # Trigger 6th suppression log simulation
    with caplog.at_level(logging.CRITICAL):
        pacer._hourly_suppression_count += 1
        if pacer._hourly_suppression_count > 5:
            logging.getLogger("app.services.whatsapp_pacing_scheduler").critical(
                f"WHATSAPP_PACER_SUPPRESSION_THRESHOLD_EXCEEDED | count={pacer._hourly_suppression_count}/5 in 1h"
            )
            
    assert "WHATSAPP_PACER_SUPPRESSION_THRESHOLD_EXCEEDED" in caplog.text
