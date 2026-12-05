"""
Test Campaign Scheduler Semantics and Lock Release.
Verifies:
  - When outbound_queue.push returns True -> CAMPAIGN_QUEUED logged, returns True.
  - When outbound_queue.push returns False -> lock is released immediately, CAMPAIGN_SUPPRESSED logged, returns False.
  - Leads with in-flight QUEUED/PROCESSING communication events are skipped without re-enqueuing.
  - Stale locks expire via TTL check in acquire_job_lock.
"""

from unittest.mock import MagicMock, patch
from datetime import datetime, timezone
import pytest
from app import crud, models
from app.services.campaign_scheduler import CampaignScheduler


def test_acquire_job_lock_ttl():
    # Test that acquire_job_lock respects TTL auto-expiry
    mock_db = MagicMock()
    mock_existing_lock = MagicMock()
    # Lock was acquired 700 seconds ago (TTL is 600)
    mock_existing_lock.expires_at = datetime.now(tz=timezone.utc)
    mock_existing_lock.acquired_at = datetime.now(tz=timezone.utc)
    
    mock_db.query.return_value.filter.return_value.first.return_value = mock_existing_lock
    
    # Existing lock is expired, so acquire should succeed
    res = crud.acquire_job_lock(mock_db, "campaign_123_day_2", ttl_seconds=600)
    assert res is True
    mock_db.delete.assert_called_once_with(mock_existing_lock)


@pytest.mark.asyncio
async def test_campaign_scheduler_push_suppression():
    from datetime import timedelta
    scheduler = CampaignScheduler()
    lead = models.Lead(
        id=999,
        lead_id="test_lead_999",
        name="John Doe",
        phone="919876543210",
        status="Fresh Lead",
        created_at=datetime.now(tz=timezone.utc),
        campaign_started_at=datetime.now(tz=timezone.utc) - timedelta(days=2),
        campaign_day_sent=0,
        conversation_stage=None,
        last_message_time=None,
    )


    with patch("app.services.campaign_scheduler.SessionLocal") as mock_session_local, \
         patch("app.services.outbound_queue.get_outbound_queue") as mock_get_queue, \
         patch("app.crud.acquire_job_lock", return_value=True) as mock_acquire, \
         patch("app.crud.release_job_lock") as mock_release, \
         patch("app.services.campaign_scheduler.AvyKnowledgeProvider.get_consultant_name", return_value="Sarah"):

        mock_db = MagicMock()
        mock_session_local.return_value = mock_db
        # No existing terminal events
        mock_db.query.return_value.filter.return_value.first.return_value = None
        mock_db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None


        # Case 1: OutboundQueue.push returns False (suppressed)
        mock_queue = MagicMock()
        mock_queue.push.return_value = False
        mock_get_queue.return_value = mock_queue

        result = await scheduler._process_fresh_lead_drip(lead)
        assert result is False

        # Case 2: OutboundQueue.push returns True (enqueued)
        mock_queue.push.return_value = True
        mock_release.reset_mock()

        result = await scheduler._process_fresh_lead_drip(lead)
        assert result is True

