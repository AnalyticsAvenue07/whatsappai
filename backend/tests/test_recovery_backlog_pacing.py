import pytest
import asyncio
import time
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch, AsyncMock

from app import models
from app.config import settings
from app.services.outbound_queue import OutboundQueue, QueuePriority
from app.services.whatsapp_client import (
    MetaRecipientNotAllowlistedError,
    MetaTemplateNotFoundError,
    MetaCloudAPIError,
)

@pytest.fixture
def anyio_backend():
    return 'asyncio'

@pytest.fixture
def db_session():
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    return db

@pytest.mark.anyio
async def test_backlog_recovery_pacing(db_session):
    """
    BUG A TEST: Recover a backlog of 50 items and verify that pacing checks / sleep
    intervals occur between dispatches rather than draining continuously in a tight loop.
    """
    queue = OutboundQueue()
    queue.resume()

    # Create 50 mock queued communication events
    mock_events = []
    for i in range(1, 51):
        lead = MagicMock()
        lead.name = f"Test Lead {i}"
        lead.created_at = datetime.now(timezone.utc)
        lead.historical_import = False
        lead.deleted = False

        event = MagicMock()
        event.id = i
        event.lead_id = i
        event.channel = "whatsapp"
        event.recipient = f"9198765432{i:02d}"
        event.message = f"Backlog message {i}"
        event.delivery_status = "QUEUED"
        event.retry_count = 0
        event.wamid = None
        event.template_name = "manual"
        event.message_version = "1.0"
        event.created_at = datetime.now(timezone.utc)
        event.lead = lead
        event.message_type = "WELCOME_WHATSAPP"
        mock_events.append(event)

    def mock_query(model):
        q = MagicMock()
        if model == models.CommunicationEvent:
            q_join = MagicMock()
            q_join.filter.return_value = q_join
            q_join.order_by.return_value.all.return_value = mock_events
            q.join.return_value = q_join
            q.filter.return_value.first.return_value = None
        return q

    db_session.query = mock_query

    with patch("app.services.outbound_queue.SessionLocal", return_value=db_session), \
         patch("app.crud.get_recovery_watermark", return_value=(None, 0)), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True):
        await queue._recover_queued_tasks()
        assert len(queue._priority_queue) == 50

        # Verify all 50 items are marked as recovery tasks
        for item in queue._priority_queue:
            prio, seq, task_type, payload, req_id, task_key = item
            assert prio in (QueuePriority.RECOVERED_TASK, QueuePriority.WELCOME_WHATSAPP)
            assert payload.get("is_recovery") is True

    # Test pacing worker sleep behavior when processing recovery tasks
    sleep_calls = []
    real_sleep = asyncio.sleep

    async def mock_sleep(seconds, *args, **kwargs):
        sleep_calls.append(seconds)
        # Yield to event loop without long delay
        await real_sleep(0.001)

    # Mock WhatsAppPacingState returning a recent send timestamp (10 seconds ago)
    recent_pacing_state = MagicMock()
    recent_pacing_state.last_send_at = datetime.now(timezone.utc) - timedelta(seconds=10)
    
    def mock_pacing_query(model):
        q = MagicMock()
        q.filter.return_value.first.return_value = recent_pacing_state
        return q

    db_session.query = mock_pacing_query

    with patch("app.services.outbound_queue.SessionLocal", return_value=db_session), \
         patch("asyncio.sleep", side_effect=mock_sleep), \
         patch.object(settings, "RECOVERY_THROTTLE_SECONDS", 300), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True), \
         patch.object(queue, "_bounded_run", new_callable=AsyncMock):

        queue.running = True
        queue._queue_event.set()
        worker_task = asyncio.create_task(queue._worker())
        for _ in range(50):
            if len(sleep_calls) > 0:
                break
            await real_sleep(0.02)
        queue.running = False
        queue._queue_event.set()
        await worker_task

    # Verify that recovery pacing gate slept for approximately 290 seconds (300 - 10)
    pacing_sleeps = [s for s in sleep_calls if s > 250]
    assert len(pacing_sleeps) >= 1, f"Recovery pacing gate failed to enforce pacing sleep between backlog dispatches. Sleeps: {sleep_calls}"
    assert 285 <= pacing_sleeps[0] <= 300


@pytest.mark.anyio
async def test_meta_allowlist_error_131030_no_retry(db_session):
    """
    BUG B TEST: Error 131030 (Recipient phone number not in allowed list)
    must be logged as WHATSAPP_RECIPIENT_NOT_ALLOWLISTED and dead-lettered immediately with zero retries.
    """
    queue = OutboundQueue()
    payload = {
        "lead_id": 355,
        "phone": "919876543210",
        "message": "Hello test lead",
        "event_id": 101,
    }

    error_data = {
        "error": {
            "message": "(#131030) Recipient phone number not in allowed list",
            "type": "OAuthException",
            "code": 131030,
            "error_data": {"messaging_product": "whatsapp"},
        }
    }
    allowlist_err = MetaRecipientNotAllowlistedError(400, error_data)

    with patch.object(queue, "_send_whatsapp", side_effect=allowlist_err), \
         patch.object(queue, "_update_event_status") as mock_update_status, \
         patch("app.crud.claim_communication_event_for_send", return_value=(True, MagicMock(), "claimed")), \
         patch("app.services.outbound_queue.SessionLocal", return_value=db_session):

        await queue.run_task_with_retry("whatsapp", payload, "req_allowlist_test", "key_131030")

    # Assert status was set to DEAD_LETTER immediately and total_failed incremented without 3 retries
    assert mock_update_status.call_args[0] == (101, "DEAD_LETTER")
    assert mock_update_status.call_args[1]["error_msg"] == str(allowlist_err)
    assert queue._total_dlq == 1


@pytest.mark.anyio
async def test_meta_template_missing_error_132001_no_retry(db_session):
    """
    BUG C TEST: Error 132001 (Template name does not exist)
    must be dead-lettered without retry loops.
    """
    queue = OutboundQueue()
    payload = {
        "lead_id": 356,
        "phone": "919876543211",
        "message": "Template alert",
        "event_id": 102,
        "template_name": "aa_crm_alert_v1",
    }

    error_data = {
        "error": {
            "message": "(#132001) Template name does not exist in the translation",
            "type": "OAuthException",
            "code": 132001,
        }
    }
    template_err = MetaTemplateNotFoundError(400, error_data)

    with patch.object(queue, "_send_whatsapp", side_effect=template_err), \
         patch.object(queue, "_update_event_status") as mock_update_status, \
         patch("app.crud.claim_communication_event_for_send", return_value=(True, MagicMock(), "claimed")), \
         patch("app.services.outbound_queue.SessionLocal", return_value=db_session):

        await queue.run_task_with_retry("whatsapp", payload, "req_template_test", "key_132001")

    assert mock_update_status.call_args[0] == (102, "DEAD_LETTER")
    assert mock_update_status.call_args[1]["error_msg"] == str(template_err)
    assert queue._total_dlq == 1
