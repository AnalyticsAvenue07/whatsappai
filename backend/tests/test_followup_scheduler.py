"""
Unit tests for FollowupScheduler.
Tests:
- P0-1, P0-2, P0-3: Initial follow-up scheduling from confirmed greeting anchor
- Timing offsets calculation (30m, 1h, 6h from original greeting)
- P0-4: Atomic claim
- P0-5: Cancellation on candidate reply / opt-out
- Memory follow-up scheduling and dispatch
"""

import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

from app.services.followup_scheduler import FollowupScheduler
from app import models


def test_schedule_initial_followups_offsets():
    db = MagicMock()
    anchor_dt = datetime(2026, 8, 27, 10, 0, 0, tzinfo=timezone.utc)
    lead = models.Lead(
        id=101,
        phone="919876543210",
        conversation_state="WAITING_FOR_REPLY",
        greeting_sent_at=anchor_dt,
    )

    created_rows = []
    def mock_create(db, lead_id, followup_type, scheduled_at, idempotency_key, template_key=None, **kwargs):
        row = models.LeadFollowupSchedule(
            lead_id=lead_id,
            followup_type=followup_type,
            scheduled_at=scheduled_at,
            idempotency_key=idempotency_key,
            template_key=template_key,
        )
        created_rows.append(row)
        return row

    with patch("app.crud.get_lead", return_value=lead), \
         patch("app.crud.create_followup_schedule", side_effect=mock_create):
        count = FollowupScheduler.schedule_initial_followups(
            db=db,
            lead_id=101,
            greeting_sent_at=anchor_dt,
            request_id="req_test_101",
        )
        assert count == 4
        assert len(created_rows) == 4

        # Step 1: 5m offset from anchor
        assert created_rows[0].followup_type == "INITIAL_5M"
        assert created_rows[0].scheduled_at == anchor_dt + timedelta(minutes=5)
        assert "5m" in created_rows[0].idempotency_key

        # Step 2: 30m offset from anchor
        assert created_rows[1].followup_type == "INITIAL_30M"
        assert created_rows[1].scheduled_at == anchor_dt + timedelta(minutes=30)
        assert "30m" in created_rows[1].idempotency_key

        # Step 3: 1h offset from anchor
        assert created_rows[2].followup_type == "INITIAL_1H"
        assert created_rows[2].scheduled_at == anchor_dt + timedelta(hours=1)
        assert "1h" in created_rows[2].idempotency_key

        # Step 4: 6h offset from anchor
        assert created_rows[3].followup_type == "INITIAL_6H"
        assert created_rows[3].scheduled_at == anchor_dt + timedelta(hours=6)
        assert "6h" in created_rows[3].idempotency_key


def test_cancel_initial_followups_on_reply():
    db = MagicMock()
    with patch("app.crud.cancel_lead_followups", return_value=4) as mock_cancel, \
         patch("app.crud.set_initial_followup_stopped") as mock_stop:
        cancelled = FollowupScheduler.cancel_initial_followups(db, lead_id=101, reason="candidate_replied")
        assert cancelled == 4
        mock_cancel.assert_called_once_with(
            db=db,
            lead_id=101,
            followup_types=["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"],
            reason="candidate_replied",
        )
        mock_stop.assert_called_once_with(db, 101, reason="candidate_replied")


def test_schedule_memory_followup():
    db = MagicMock()
    lead = models.Lead(
        id=202,
        phone="919876543210",
        conversation_state="IDLE",
        memory_followup_count=0,
    )
    with patch("app.crud.get_lead", return_value=lead), \
         patch("app.services.followup_arbiter.FollowupArbiter.evaluate", return_value=MagicMock(allowed=True, status="ALLOW")), \
         patch("app.crud.create_followup_schedule", return_value=models.LeadFollowupSchedule(id=1, lead_id=202)) as mock_create:
        row = FollowupScheduler.schedule_memory_followup(db, lead_id=202, request_id="req_mem_202")
        assert row is not None
        mock_create.assert_called_once()
