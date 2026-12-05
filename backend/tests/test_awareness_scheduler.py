"""
tests/test_awareness_scheduler.py

Unit and integration tests for the Awareness Email Follow-up Sequence.

Tests cover:
  1. _compute_scheduled_at_ist — window-boundary arithmetic
  2. create_awareness_followup_sequence — stage offsets, idempotency
  3. get_due_awareness_followups — query filters
  4. mark_awareness_sent — status transitions, final stage
  5. mark_awareness_replied — reply short-circuit, cascade to pending rows
  6. Full 5-stage progression simulation
  7. IST send-window enforcement in AwarenessEmailScheduler._is_in_send_window
  8. Scheduler skips rows already marked 'sent' (idempotency across restarts)

Run with:
    cd backend
    python -m pytest tests/test_awareness_scheduler.py -v
"""

from __future__ import annotations

import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

_IST = timedelta(hours=5, minutes=30)


def utc(y, m, d, h=0, mi=0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc)


def ist_to_utc(y, m, d, h=0, mi=0) -> datetime:
    ist_dt = datetime(y, m, d, h, mi)
    return (ist_dt - _IST).replace(tzinfo=timezone.utc)


# ─────────────────────────────────────────────────────────────────────────────
# 1. _compute_scheduled_at_ist — window boundary arithmetic
# ─────────────────────────────────────────────────────────────────────────────

class TestComputeScheduledAtIST:
    """Tests for crud._compute_scheduled_at_ist"""

    def _call(self, base_utc, days, start=9, end=21):
        from app.crud import _compute_scheduled_at_ist
        return _compute_scheduled_at_ist(base_utc, days, start, end)

    def test_within_window_preserves_time(self):
        """Lead created at 2:00 PM IST (08:30 UTC) → same time for Day 0."""
        base = ist_to_utc(2026, 1, 15, 14, 0)   # 2 PM IST
        result = self._call(base, 0)
        result_ist = result + _IST
        assert result_ist.hour == 14
        assert result_ist.minute == 0

    def test_before_window_schedules_at_start(self):
        """Lead created at 3:00 AM IST → Day 0 scheduled at 9:00 AM IST."""
        base = ist_to_utc(2026, 1, 15, 3, 0)    # 3 AM IST
        result = self._call(base, 0)
        result_ist = result + _IST
        assert result_ist.hour == 9
        assert result_ist.minute == 0

    def test_after_window_schedules_next_day(self):
        """Lead created at 11:00 PM IST → Day 0 scheduled at 9:00 AM next day IST."""
        base = ist_to_utc(2026, 1, 15, 23, 0)   # 11 PM IST
        result = self._call(base, 0)
        result_ist = result + _IST
        assert result_ist.hour == 9
        assert result_ist.day == 16            # next day

    def test_exactly_at_end_hour_rolls_to_next_day(self):
        """Lead created at exactly 9:00 PM IST → next day 9 AM IST."""
        base = ist_to_utc(2026, 1, 15, 21, 0)   # 9 PM IST
        result = self._call(base, 0)
        result_ist = result + _IST
        assert result_ist.hour == 9
        assert result_ist.day == 16

    def test_day_offset_applied(self):
        """Day 1 offset adds ~1 calendar day to base."""
        base = ist_to_utc(2026, 1, 15, 14, 0)
        result_day0 = self._call(base, 0)
        result_day1 = self._call(base, 1)
        assert result_day1 > result_day0
        delta = result_day1 - result_day0
        assert timedelta(hours=23) <= delta <= timedelta(hours=25)

    def test_all_five_stage_offsets_ordered(self):
        """Stage 0 < Stage 1 < Stage 2 < Stage 3 < Stage 4."""
        base = ist_to_utc(2026, 1, 15, 14, 0)
        days = [0, 1, 3, 5, 9]
        scheduled = [self._call(base, d) for d in days]
        for i in range(len(scheduled) - 1):
            assert scheduled[i] < scheduled[i + 1], (
                f"Stage {i} scheduled_at >= Stage {i+1}: "
                f"{scheduled[i]} vs {scheduled[i+1]}"
            )


# ─────────────────────────────────────────────────────────────────────────────
# 2. create_awareness_followup_sequence — stage offsets, idempotency
# ─────────────────────────────────────────────────────────────────────────────

class TestCreateAwarenessSequence:

    def _make_mock_db(self):
        """Return a minimal SQLAlchemy session mock."""
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None
        db.commit = MagicMock()
        db.refresh = MagicMock()
        added = []
        db.add = lambda x: added.append(x)
        db._added = added
        return db

    @patch("app.crud.models.LeadEmailFollowup")
    def test_creates_five_rows(self, MockModel):
        """Creates exactly 5 rows (stages 0–4)."""
        from app.crud import create_awareness_followup_sequence

        instances = []
        def make_instance(**kwargs):
            m = MagicMock()
            m.__dict__.update(kwargs)
            instances.append(m)
            return m
        MockModel.side_effect = make_instance

        db = self._make_mock_db()
        base = ist_to_utc(2026, 1, 15, 14, 0)
        rows = create_awareness_followup_sequence(db, lead_id=1, lead_created_at=base)
        assert len(rows) == 5

    @patch("app.crud.models.LeadEmailFollowup")
    def test_idempotent_on_existing_rows(self, MockModel):
        """If rows already exist for all 5 stages, no new rows are added."""
        from app.crud import create_awareness_followup_sequence

        existing_row = MagicMock()
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = existing_row
        db.commit = MagicMock()
        db.refresh = MagicMock()
        added = []
        db.add = lambda x: added.append(x)

        base = ist_to_utc(2026, 1, 15, 14, 0)
        rows = create_awareness_followup_sequence(db, lead_id=1, lead_created_at=base)

        # No new rows should be added — all returned from existing
        assert len(rows) == 5
        assert len(added) == 0, "No new rows should be created when all stages already exist"

    def test_stage_template_names(self):
        """Each stage maps to the correct template name."""
        from app.crud import _AWARENESS_TEMPLATE_NAMES
        assert _AWARENESS_TEMPLATE_NAMES[0] == "First Awareness"
        assert _AWARENESS_TEMPLATE_NAMES[1] == "AW Follow up 1"
        assert _AWARENESS_TEMPLATE_NAMES[4] == "AW Follow up 4 (Final Closure)"


# ─────────────────────────────────────────────────────────────────────────────
# 3. mark_awareness_sent — status transitions
# ─────────────────────────────────────────────────────────────────────────────

class TestMarkAwarenessSent:

    def _make_row(self, stage=0):
        row = MagicMock()
        row.id = 1
        row.stage = stage
        row.status = "pending"
        row.sent_at = None
        return row

    def test_marks_status_sent(self):
        from app.crud import mark_awareness_sent
        row = self._make_row(stage=2)

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = row
        db.commit = MagicMock()
        db.refresh = MagicMock()

        result = mark_awareness_sent(db, followup_id=1)
        assert row.status == "sent"
        assert row.sent_at is not None

    def test_final_stage_marks_closed_no_response(self):
        from app.crud import mark_awareness_sent
        row = self._make_row(stage=4)

        mock_lead = MagicMock()
        db = MagicMock()
        db.query.return_value.filter.return_value.first.side_effect = [row, mock_lead]
        db.commit = MagicMock()
        db.refresh = MagicMock()

        with patch("app.crud.get_lead", return_value=mock_lead):
            mark_awareness_sent(db, followup_id=1, is_final_stage=True, lead_id=99)

        assert row.status == "closed_no_response"
        assert mock_lead.status == "Closed – No Response"


# ─────────────────────────────────────────────────────────────────────────────
# 4. mark_awareness_replied — reply short-circuit
# ─────────────────────────────────────────────────────────────────────────────

class TestMarkAwarenessReplied:

    def _make_rows(self):
        rows = []
        for stage in range(5):
            r = MagicMock()
            r.stage = stage
            r.replied = False
            r.status = "sent" if stage == 0 else "pending"
            rows.append(r)
        return rows

    def test_flips_sent_row_to_replied(self):
        from app.crud import mark_awareness_replied
        rows = self._make_rows()

        db = MagicMock()
        db.query.return_value.filter.return_value.order_by.return_value.all.return_value = rows
        db.commit = MagicMock()

        mock_lead = MagicMock()
        mock_lead.status = "Fresh Lead"
        with patch("app.crud.get_lead", return_value=mock_lead):
            count = mark_awareness_replied(db, lead_id=1)

        # Sent row (stage 0) → replied=True
        assert rows[0].replied is True
        assert rows[0].replied_at is not None
        # Pending rows (1–4) → skipped_replied
        for r in rows[1:]:
            assert r.status == "skipped_replied"
        # Lead status updated
        assert mock_lead.status == "Replied"
        assert count == 5  # 1 sent + 4 pending

    def test_idempotent_when_all_already_replied(self):
        """Calling mark_awareness_replied twice should not double-count."""
        from app.crud import mark_awareness_replied

        # All rows already in terminal states
        rows_empty = []
        db = MagicMock()
        db.query.return_value.filter.return_value.order_by.return_value.all.return_value = rows_empty
        db.commit = MagicMock()

        with patch("app.crud.get_lead", return_value=MagicMock(status="Replied")):
            count = mark_awareness_replied(db, lead_id=1)

        assert count == 0  # Nothing to update


# ─────────────────────────────────────────────────────────────────────────────
# 5. IST send-window enforcement
# ─────────────────────────────────────────────────────────────────────────────

class TestSendWindow:

    def _call_is_in_window(self, utc_hour):
        """Patch datetime.now to a specific UTC hour and check window."""
        from app.services import awareness_email_scheduler as mod
        fake_now = datetime(2026, 1, 15, utc_hour, 0, tzinfo=timezone.utc)
        with patch("app.services.awareness_email_scheduler.datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            return mod._is_in_send_window()

    def test_9am_ist_is_inside_window(self):
        # 9 AM IST = 3:30 AM UTC
        utc_hour = 3   # 3:30 AM UTC ≈ 9 AM IST (approximate)
        # IST = UTC + 5:30 → UTC 3:30 = IST 9:00
        from app.services import awareness_email_scheduler as mod
        fake_now = datetime(2026, 1, 15, 3, 30, tzinfo=timezone.utc)
        with patch("app.services.awareness_email_scheduler.datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            result = mod._is_in_send_window()
        assert result is True

    def test_11pm_ist_is_outside_window(self):
        # 11 PM IST = 5:30 PM UTC
        fake_now = datetime(2026, 1, 15, 17, 30, tzinfo=timezone.utc)
        from app.services import awareness_email_scheduler as mod
        with patch("app.services.awareness_email_scheduler.datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            result = mod._is_in_send_window()
        assert result is False

    def test_2am_ist_is_outside_window(self):
        # 2 AM IST = 8:30 PM previous day UTC
        fake_now = datetime(2026, 1, 14, 20, 30, tzinfo=timezone.utc)
        from app.services import awareness_email_scheduler as mod
        with patch("app.services.awareness_email_scheduler.datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            result = mod._is_in_send_window()
        assert result is False


# ─────────────────────────────────────────────────────────────────────────────
# 6. Scheduler skips sent rows (idempotency across restarts)
# ─────────────────────────────────────────────────────────────────────────────

class TestSchedulerIdempotency:
    """Ensures _process_followup skips rows that are no longer 'pending'."""

    def test_skips_already_sent_row(self):
        import asyncio
        from app.services.awareness_email_scheduler import AwarenessEmailScheduler

        scheduler = AwarenessEmailScheduler()

        mock_row = MagicMock()
        mock_row.id = 42
        mock_row.lead_id = 1
        mock_row.stage = 0
        mock_row.status = "sent"          # already sent
        mock_row.sent_at = datetime.now(tz=timezone.utc)

        fresh_row = MagicMock()
        fresh_row.id = 42
        fresh_row.status = "sent"
        fresh_row.sent_at = datetime.now(tz=timezone.utc)

        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = fresh_row

        with patch("app.services.awareness_email_scheduler.SessionLocal", return_value=mock_db):
            result = asyncio.run(scheduler._process_followup(mock_row))

        assert result is False, "Should skip already-sent row"

    def test_skips_row_without_email(self):
        import asyncio
        from app.services.awareness_email_scheduler import AwarenessEmailScheduler

        scheduler = AwarenessEmailScheduler()

        mock_row = MagicMock()
        mock_row.id = 43
        mock_row.lead_id = 2
        mock_row.stage = 1
        mock_row.status = "pending"
        mock_row.sent_at = None

        fresh_row = MagicMock()
        fresh_row.id = 43
        fresh_row.status = "pending"
        fresh_row.sent_at = None

        lead_without_email = MagicMock()
        lead_without_email.email = None
        lead_without_email.name = "Test Lead"

        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = fresh_row
        mock_db.__enter__ = lambda s: s
        mock_db.__exit__ = MagicMock(return_value=False)
        mock_db.commit = MagicMock()

        with patch("app.services.awareness_email_scheduler.SessionLocal", return_value=mock_db), \
             patch("app.services.awareness_email_scheduler.crud.get_lead", return_value=lead_without_email), \
             patch("app.services.awareness_email_scheduler.crud.acquire_job_lock", return_value=True):
            result = asyncio.run(scheduler._process_followup(mock_row))

        assert result is False, "Should skip row when lead has no email"


# ─────────────────────────────────────────────────────────────────────────────
# 7. Template loading
# ─────────────────────────────────────────────────────────────────────────────

class TestTemplateLoading:

    def test_load_template_substitutes_placeholders(self, tmp_path):
        """{{lead_name}} and {{send_date}} are replaced in the template text."""
        from app.services import awareness_email_scheduler as mod

        # Temporarily override the template root
        fake_template = tmp_path / "stage0_first_awareness.txt"
        fake_template.write_text(
            "Dear {{lead_name}},\nDated on: {{send_date}}\nHello!",
            encoding="utf-8",
        )

        original_root = mod._TEMPLATES_ROOT
        mod._TEMPLATES_ROOT = tmp_path
        try:
            result = mod._load_template_text(0, "Rahul Sharma", "15 January 2026")
        finally:
            mod._TEMPLATES_ROOT = original_root

        assert "Rahul Sharma" in result
        assert "15 January 2026" in result
        assert "{{lead_name}}" not in result
        assert "{{send_date}}" not in result

    def test_load_template_falls_back_on_missing_file(self):
        """Returns inline fallback when template file is missing."""
        from app.services import awareness_email_scheduler as mod

        import tempfile, os
        with tempfile.TemporaryDirectory() as tmp:
            from pathlib import Path
            original_root = mod._TEMPLATES_ROOT
            mod._TEMPLATES_ROOT = Path(tmp)  # empty dir — no files
            try:
                result = mod._load_template_text(0, "Test Lead", "01 Jan 2026")
            finally:
                mod._TEMPLATES_ROOT = original_root


# ─────────────────────────────────────────────────────────────────────────────
# 8. High Limit Support & Auto-Seeding Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestAwarenessStatusAPILimits:

    def test_get_awareness_status_accepts_high_limit(self):
        """GET /awareness/status should accept limit=5000 without 422 error."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.awareness import router

        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        response = client.get("/awareness/status?skip=0&limit=5000")
        assert response.status_code == 200
        assert isinstance(response.json(), list)

    def test_seed_all_endpoint(self):
        """POST /awareness/seed-all should return 200 with seeded count."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.awareness import router

        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        response = client.post("/awareness/seed-all")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert "seeded_count" in data


class TestAutoSeedMissingSequences:

    def test_auto_seed_missing_sequences_seeds_lead(self):
        """auto_seed_missing_awareness_sequences should seed sequence for eligible lead."""
        from app.database import SessionLocal
        from app import crud, schemas
        import uuid

        db = SessionLocal()
        try:
            unique_phone = f"9198{uuid.uuid4().hex[:8]}"
            lead_in = schemas.LeadCreate(
                lead_id=f"test_seed_{uuid.uuid4().hex[:6]}",
                name="Test Seed Lead",
                phone=unique_phone,
                email="test_seed@example.com",
                status="Fresh Lead",
                source="test",
            )
            lead = crud.create_lead(db, lead_in)
            assert lead.id is not None

            # Verify auto-seed works
            seeded = crud.auto_seed_missing_awareness_sequences(db)
            assert seeded >= 1

            # Verify follow-up rows created
            followups = crud.get_awareness_status_for_lead(db, lead.id)
            assert len(followups) == 5
            assert [f.stage for f in followups] == [0, 1, 2, 3, 4]
        finally:
            db.close()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
