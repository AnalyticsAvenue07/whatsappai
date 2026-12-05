import sys
import os
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.services.bridge_readiness import get_bridge_readiness_watcher, BridgeReadinessWatcher
from app.services.outbound_queue import get_outbound_queue, OutboundQueue
from app.config import settings

@pytest.fixture
def anyio_backend():
    return 'asyncio'

@pytest.mark.anyio
async def test_watcher_transitions_and_queue_pause(monkeypatch):
    """
    Test that BridgeReadinessWatcher correctly polls /status and pauses/resumes the OutboundQueue.
    """
    watcher = BridgeReadinessWatcher()
    queue = OutboundQueue()
    
    # Mock settings
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "baileys")
    monkeypatch.setattr(settings, "WHATSAPP_BRIDGE_URL", "http://localhost:3001")
    monkeypatch.setattr(settings, "WHATSAPP_BRIDGE_STABILIZATION_SECONDS", 0)

    
    # Mock queue pause/resume methods
    queue.pause = MagicMock()
    queue.resume = MagicMock()
    
    async def mock_sleep(seconds):
        watcher._running = False
    
    # Patch get_outbound_queue to return our mock queue
    with patch("app.services.outbound_queue.get_outbound_queue", return_value=queue), \
         patch("asyncio.sleep", side_effect=mock_sleep):
        # 1. Simulate bridge not ready
        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.json = lambda: {
            "status": "disconnected",
            "bridge_ready": False,
            "http_running": True,
            "authenticated": False,
            "socket_connected": False,
            "groups_loaded": False,
            "lid_map_loaded": True,
            "session_ready": True
        }
        
        # We will mock the httpx.AsyncClient.get call
        with patch("httpx.AsyncClient.get", return_value=mock_response):
            watcher._ready = True
            watcher._running = True
            # Run one iteration of the poll loop
            await watcher._poll_loop()
            
            assert watcher.is_ready() is False
            queue.pause.assert_called_once()
            queue.resume.assert_not_called()
            
        queue.pause.reset_mock()
        queue.resume.reset_mock()
        
        # 2. Simulate bridge becomes ready
        mock_response_ready = AsyncMock()
        mock_response_ready.status_code = 200
        mock_response_ready.json = lambda: {
            "status": "connected",
            "bridge_ready": True,
            "http_running": True,
            "authenticated": True,
            "socket_connected": True,
            "groups_loaded": True,
            "lid_map_loaded": True,
            "session_ready": True
        }
        
        with patch("httpx.AsyncClient.get", return_value=mock_response_ready):
            watcher._ready = False
            watcher._running = True
            # Run one iteration
            await watcher._poll_loop()
            
            assert watcher.is_ready() is True
            queue.resume.assert_called_once()
            queue.pause.assert_not_called()

@pytest.mark.anyio
async def test_wait_until_ready_timeout(monkeypatch):
    """
    Test that wait_until_ready raises asyncio.TimeoutError if timeout is reached before bridge is ready.
    """
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "baileys")
    watcher = BridgeReadinessWatcher()
    # It starts unready
    assert watcher.is_ready() is False
    
    with pytest.raises(asyncio.TimeoutError):
        await watcher.wait_until_ready(timeout=0.1)

@pytest.mark.anyio
async def test_queue_buffering_during_downtime(monkeypatch):
    """
    Test that OutboundQueue buffers messages when bridge is down/paused,
    and resumes processing them when the bridge becomes ready.
    """
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "baileys")
    watcher = BridgeReadinessWatcher()
    queue = OutboundQueue()
    monkeypatch.setattr(settings, "WHATSAPP_BRIDGE_STABILIZATION_SECONDS", 0)

    
    # Initially paused
    assert queue.is_paused() is True
    
    # We will patch the readiness watcher to return unready
    watcher._ready = False
    
    # Mock send handlers
    queue._send_whatsapp = AsyncMock()
    queue._send_email = AsyncMock()
    
    # Patch dependencies
    with patch("app.services.outbound_queue.get_outbound_queue", return_value=queue), \
         patch("app.services.bridge_readiness.get_bridge_readiness_watcher", return_value=watcher), \
         patch("app.services.outbound_queue.SessionLocal") as mock_session_local:
             
        # Mock DB session and pacer to prevent real connection attempts
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = None
        mock_session_local.return_value = mock_db

        mock_pacer = MagicMock()
        mock_pacer.check_rate_limits.return_value = (True, "OK", 0)

        with patch("app.services.outbound_pacer.get_outbound_pacer", return_value=mock_pacer):
            try:
                # Start queue worker
                await queue.start()
            
                # Push a whatsapp task while bridge is down
                payload = {"phone": "919876543210", "message": "Test message", "lead_id": 123}
                queue.push("whatsapp", payload, "req_1", priority=1)
                
                # Verify queue is paused for whatsapp task processing
                assert queue.is_paused() is True
                
                # Simulate watcher reporting ready, which resumes queue
                watcher._ready = True
                watcher._stabilized = True
                queue.resume()

                assert queue.is_paused() is False
                # Pop next whatsapp task after resume
                task = await queue.pop_next_whatsapp_task()
                assert task is not None
                assert task[3]["phone"] == "919876543210"
            finally:
                await queue.stop()


def test_outbound_queue_dedup_correlation_id():
    """
    Test that _generate_task_key creates unique keys for distinct correlation_ids
    even if the outbound message text is identical.
    """
    queue = OutboundQueue()
    payload_a = {
        "phone": "919025279547",
        "message": "Let me connect you with a Senior Data Consultant.",
        "lead_id": 24,
        "correlation_id": "message_id_A"
    }
    payload_b = {
        "phone": "919025279547",
        "message": "Let me connect you with a Senior Data Consultant.",
        "lead_id": 24,
        "correlation_id": "message_id_B"
    }
    key_a = queue._generate_task_key("whatsapp", payload_a)
    key_b = queue._generate_task_key("whatsapp", payload_b)
    
    assert key_a != key_b
    assert "message_id_A" in key_a
    assert "message_id_B" in key_b

    # Same correlation_id should produce the same key (legitimate retry)
    payload_c = {
        "phone": "919025279547",
        "message": "Let me connect you with a Senior Data Consultant.",
        "lead_id": 24,
        "correlation_id": "message_id_A"
    }
    key_c = queue._generate_task_key("whatsapp", payload_c)
    assert key_a == key_c
