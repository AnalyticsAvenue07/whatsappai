import pytest
import time
import asyncio
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

from app import models, schemas
from app.config import settings
from app.services.outbound_policy import OutboundPolicyManager, MessageCategory, NotificationDecisionEngine
from app.services.outbound_queue import OutboundQueue, QueuePriority
from app.services.message_types import OutboundPolicyViolationError

@pytest.fixture
def anyio_backend():
    return 'asyncio'

@pytest.fixture
def db_session():
    db = MagicMock()
    # Ensure database queries return None by default to prevent mock truthiness from triggering fake duplicate keys
    db.query.return_value.filter.return_value.first.return_value = None
    return db

def test_outbound_policy_recipient_validation(db_session):
    # Case 1: Personal recipient cannot receive operational notifications
    valid, reason = OutboundPolicyManager.validate_and_log_outbound(
        db=db_session,
        to="919876543210",
        message="Consultation requested alert!",
        category=MessageCategory.HUMAN_HANDOFF_ALERT,
        originating_module="handoff_lifecycle",
        request_id="req_1"
    )
    assert not valid
    assert "internal operational category" in reason

    # Case 2: Group recipient JID cannot receive personal AI replies
    valid, reason = OutboundPolicyManager.validate_and_log_outbound(
        db=db_session,
        to=settings.CRM_TESTING_GROUP_JID,
        message="Hello candidate!",
        category=MessageCategory.AI_REPLY,
        originating_module="ai_gateway",
        request_id="req_2"
    )
    assert not valid
    assert "non-operational category" in reason

    # Case 3: Valid personal AI reply
    valid, reason = OutboundPolicyManager.validate_and_log_outbound(
        db=db_session,
        to="919876543210",
        message="Hello! How can I help you?",
        category=MessageCategory.AI_REPLY,
        originating_module="ai_gateway",
        request_id="req_3"
    )
    assert valid

def test_outbound_policy_email_lead_isolation(db_session):
    # Mock lead from email source
    email_lead = models.Lead(
        id=10,
        name="John Email",
        phone="919876543220",
        source="email",
        conversation_state="QUALIFICATION"
    )
    
    with patch("app.crud.get_lead", return_value=email_lead):
        # Case 1: Email lead cannot receive personal welcome WhatsApp if configuration is False
        with patch.object(settings, "ALLOW_EMAIL_LEAD_WHATSAPP", False):
            valid, reason = OutboundPolicyManager.validate_and_log_outbound(
                db=db_session,
                to="919876543220",
                message="Welcome 1!",
                category=MessageCategory.WELCOME_MESSAGE,
                originating_module="lead_processor",
                request_id="req_4",
                lead_id=10
            )
            assert not valid
            assert "isolated from WhatsApp" in reason

        # Case 2: Email lead CAN receive WhatsApp alerts if configuration is True
        with patch.object(settings, "ALLOW_EMAIL_LEAD_WHATSAPP", True):
            valid, reason = OutboundPolicyManager.validate_and_log_outbound(
                db=db_session,
                to="919876543220",
                message="Welcome 2!",
                category=MessageCategory.WELCOME_MESSAGE,
                originating_module="lead_processor",
                request_id="req_5",
                lead_id=10
            )
            assert valid

def test_outbound_policy_duplicate_suppression(db_session):
    recipient = "919876543230"
    msg = "This is a unique test message."
    
    # First send is allowed
    valid, reason = OutboundPolicyManager.validate_and_log_outbound(
        db=db_session,
        to=recipient,
        message=msg,
        category=MessageCategory.AI_REPLY,
        originating_module="ai_gateway",
        request_id="req_uniq_1"
    )
    assert valid

    # Immediate second duplicate send is suppressed
    valid, reason = OutboundPolicyManager.validate_and_log_outbound(
        db=db_session,
        to=recipient,
        message=msg,
        category=MessageCategory.AI_REPLY,
        originating_module="ai_gateway",
        request_id="req_uniq_2"
    )
    assert not valid
    assert "Duplicate suppressed" in reason

def test_outbound_policy_rate_limiting(db_session):
    recipient = "919876543240"
    
    # Enforce maximum 5 messages per 60s
    with patch.object(settings, "OUTBOUND_RATE_LIMIT_MAX", 5), \
         patch.object(settings, "OUTBOUND_RATE_LIMIT_WINDOW", 60):
         
        # Clear rate limits map
        from app.services.outbound_policy import _RECIPIENT_RATE_LIMITS
        _RECIPIENT_RATE_LIMITS[recipient] = []

        # First 5 messages succeed
        for i in range(5):
            valid, reason = OutboundPolicyManager.validate_and_log_outbound(
                db=db_session,
                to=recipient,
                message=f"Rate limit msg {i}",
                category=MessageCategory.AI_REPLY,
                originating_module="ai_gateway",
                request_id=f"rate_{i}"
            )
            assert valid

        # 6th message is rate limited
        valid, reason = OutboundPolicyManager.validate_and_log_outbound(
            db=db_session,
            to=recipient,
            message="Rate limit msg 6",
            category=MessageCategory.AI_REPLY,
            originating_module="ai_gateway",
            request_id="rate_6"
        )
        assert not valid
        assert "Rate limit exceeded" in reason

def test_notification_decision_engine(db_session):
    # Classify Consultation Requested event
    send, channel, recipient, category = NotificationDecisionEngine.route_event(
        db=db_session,
        event_name="CONSULTATION_REQUESTED",
        lead_id=None,
        details={}
    )
    assert send
    assert channel == "whatsapp"
    assert recipient == settings.CRM_UPDATES_GROUP_NAME
    assert category == MessageCategory.HUMAN_HANDOFF_ALERT

    # Classify non-actionable pipeline failure event
    send, channel, recipient, category = NotificationDecisionEngine.route_event(
        db=db_session,
        event_name="PIPELINE_FAILURE",
        lead_id=None,
        details={"reason": "spam_detected"}
    )
    assert not send

    # Classify actionable pipeline failure event
    send, channel, recipient, category = NotificationDecisionEngine.route_event(
        db=db_session,
        event_name="PIPELINE_FAILURE",
        lead_id=None,
        details={"reason": "faiss_index_not_found"}
    )
    assert send
    assert category == MessageCategory.PIPELINE_FAILURE_ALERT

@pytest.mark.anyio
async def test_queue_startup_recovery(db_session):
    # Mock communication events in DB status QUEUED
    queued_event = models.CommunicationEvent(
        id=999,
        lead_id=5,
        channel="whatsapp",
        message_type="WELCOME_WHATSAPP",
        recipient="919876543250",
        message="Recovered welcome greeting!",
        delivery_status="QUEUED",
        priority=3
    )

    db_session.query.return_value.join.return_value.filter.return_value.order_by.return_value.all.return_value = [queued_event]
    db_session.query.return_value.filter.return_value.order_by.return_value.all.return_value = [queued_event]

    queue = OutboundQueue()
    with patch("app.services.outbound_queue.SessionLocal", return_value=db_session):
        await queue._recover_queued_tasks()
        # Verify it was loaded into priority queue
        assert len(queue._priority_queue) == 1
        prio, seq, task_type, payload, req_id, task_key = queue._priority_queue[0]
        assert task_type == "whatsapp"
        assert payload["event_id"] == 999
        assert payload["phone"] == "919876543250"
        assert payload["message"] == "Recovered welcome greeting!"

@pytest.mark.anyio
async def test_queue_backpressure_throttling():
    queue = OutboundQueue()
    queue.resume()
    
    # Push 12 campaign messages (exceeding backpressure threshold of 10)
    for i in range(12):
        # Bypass validation check in push by manipulating the heapq directly
        queue._priority_queue.append((
            QueuePriority.CAMPAIGN,
            i,
            "whatsapp",
            {"phone": f"9198765432{i:02d}", "message": f"drip {i}"},
            f"req_bp_{i}",
            f"key_bp_{i}"
        ))

    # Verify backpressure sleep occurs for campaign messages when queue size is large
    with patch("asyncio.sleep") as mock_sleep, \
         patch.object(settings, "BACKPRESSURE_QUEUE_THRESHOLD", 10):
         
         # Mock bridge readiness
         from app.services.bridge_readiness import get_bridge_readiness_watcher
         get_bridge_readiness_watcher()._ready = True
         
         # Mock send execution to return immediately
         with patch.object(queue, "_bounded_run") as mock_run:
             # Trigger worker cycle
             queue._queue_event.set()
             worker_task = asyncio.create_task(queue._worker())
             await asyncio.sleep(0.5)
             await queue.stop()
             await worker_task
             
             # Assert that sleep was called to backpressure/throttle campaigns
             assert mock_sleep.called


def test_outbound_queue_no_self_suppression_on_execution(db_session):
    # Clear cache and rate limits to isolate test
    from app.services.outbound_policy import _SENT_DEDUP_CACHE, _RECIPIENT_RATE_LIMITS
    _SENT_DEDUP_CACHE.clear()
    _RECIPIENT_RATE_LIMITS.clear()

    # Mock lead
    lead = models.Lead(id=11, phone="919876543210")
    with patch("app.crud.get_lead", return_value=lead):
        # 1. Enqueue (queue_push) resolves successfully because key is not in DB
        task_key = "whatsapp:11:manual:919876543210::AC06E28CF2A1A2AFA7487CBA7E79C22A:16c28f2dd08b28f1"
        valid, reason = OutboundPolicyManager.validate_and_log_outbound(
            db=db_session,
            to="919876543210",
            message="What does your organization do?",
            category=MessageCategory.AI_REPLY,
            originating_module="outbound_queue",
            request_id="AC06E28CF2A1A2AFA7487CBA7E79C22A",
            lead_id=11,
            trigger_source="queue_push",
            idempotency_key=task_key
        )
        assert valid

        # Simulate task_key being written to DB
        existing_key = models.IdempotencyKey(key=task_key)
        
        # When querying the DB for task_key during execution, return the existing key
        def mock_query(model):
            mock_q = MagicMock()
            if model == models.IdempotencyKey:
                # filter by key
                def mock_filter(*args, **kwargs):
                    filter_q = MagicMock()
                    filter_q.first.return_value = existing_key
                    return filter_q
                mock_q.filter = mock_filter
            else:
                mock_q.filter.return_value.first.return_value = None
            return mock_q
        db_session.query = mock_query

        # Clear sliding cache to avoid 5s identical content suppression in the unit test
        _SENT_DEDUP_CACHE.clear()
        _RECIPIENT_RATE_LIMITS.clear()

        # 2. Execute (queue_execution) should skip the collision check for queued keys
        valid, reason = OutboundPolicyManager.validate_and_log_outbound(
            db=db_session,
            to="919876543210",
            message="What does your organization do?",
            category=MessageCategory.AI_REPLY,
            originating_module="outbound_queue",
            request_id="AC06E28CF2A1A2AFA7487CBA7E79C22A",
            lead_id=11,
            trigger_source="queue_execution",
            idempotency_key=task_key
        )
        assert valid


def test_outbound_queue_true_duplicate_pushed_twice(db_session):
    # Clear cache and rate limits to isolate test
    from app.services.outbound_policy import _SENT_DEDUP_CACHE, _RECIPIENT_RATE_LIMITS
    _SENT_DEDUP_CACHE.clear()
    _RECIPIENT_RATE_LIMITS.clear()

    # Mock lead
    lead = models.Lead(id=11, phone="919876543210")
    with patch("app.crud.get_lead", return_value=lead):
        task_key = "whatsapp:11:manual:919876543210::AC06E28CF2A1A2AFA7487CBA7E79C22A:16c28f2dd08b28f1"
        
        # Simulating first push: DB is empty.
        db_session.query.return_value.filter.return_value.first.return_value = None
        
        # Push 1: Should succeed
        payload = {"phone": "919876543210", "message": "Test Message", "lead_id": 11}
        queue = OutboundQueue()
        with patch("app.services.outbound_queue.SessionLocal", return_value=db_session):
            res1 = queue.push("whatsapp", payload, "AC06E28CF2A1A2AFA7487CBA7E79C22A")
            assert res1 is True
            
            # Now simulate DB containing the key (first push committed it)
            existing_key = models.IdempotencyKey(key=task_key)
            db_session.query.return_value.filter.return_value.first.return_value = existing_key
            
            # Clear caches to avoid identical message suppression in queue push checks
            _SENT_DEDUP_CACHE.clear()
            _RECIPIENT_RATE_LIMITS.clear()

            # Push 2 with same payload/key: Should be rejected
            res2 = queue.push("whatsapp", payload, "AC06E28CF2A1A2AFA7487CBA7E79C22A")
            assert res2 is False


def test_fallback_idempotency_key_uniqueness(db_session):
    # Clear cache and rate limits to isolate test
    from app.services.outbound_policy import _SENT_DEDUP_CACHE, _RECIPIENT_RATE_LIMITS
    _SENT_DEDUP_CACHE.clear()
    _RECIPIENT_RATE_LIMITS.clear()

    lead = models.Lead(id=11, phone="919876543210")
    with patch("app.crud.get_lead", return_value=lead):
        # We will track the keys generated and committed
        generated_keys = []
        def mock_add(obj):
            if isinstance(obj, models.IdempotencyKey):
                generated_keys.append(obj.key)
        db_session.add = mock_add

        # Try to validate and log fallback send for request 1
        valid, reason = OutboundPolicyManager.validate_and_log_outbound(
            db=db_session,
            to="919876543210",
            message="I apologize, I'm having a brief technical issue...",
            category=MessageCategory.AI_REPLY,
            originating_module="message_handler",
            request_id="request_one",
            lead_id=11,
            trigger_source="low_level_send"
        )
        assert valid
        assert len(generated_keys) == 1
        key1 = generated_keys[0]
        # Key should contain correlation_id "request_one"
        assert "request_one" in key1

        # Clear sliding cache and rate limits to avoid 5s identical content suppression in the unit test
        _SENT_DEDUP_CACHE.clear()
        _RECIPIENT_RATE_LIMITS.clear()

        # Try to validate and log fallback send for request 2
        valid, reason = OutboundPolicyManager.validate_and_log_outbound(
            db=db_session,
            to="919876543210",
            message="I apologize, I'm having a brief technical issue...",
            category=MessageCategory.AI_REPLY,
            originating_module="message_handler",
            request_id="request_two",
            lead_id=11,
            trigger_source="low_level_send"
        )
        assert valid
        assert len(generated_keys) == 2
        key2 = generated_keys[1]
        assert "request_two" in key2
        
        # Verify both generated keys are distinct
        assert key1 != key2

