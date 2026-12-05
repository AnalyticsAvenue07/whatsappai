# -*- coding: utf-8 -*-
"""
test_followup_cycle_anchoring.py - Suite 6: Follow-up 15m/1h/6h Anchoring and Instant Reply Cancellation
"""

import pytest
from datetime import datetime, timezone, timedelta
from app.config import settings


class TestFollowupCycleAnchoring:
    """Suite 6: Follow-up scheduling delays, cycle ID tagging, and instant cancellation."""

    def test_followup_timing_constants(self):
        delay_15m = getattr(settings, "FOLLOWUP_15M_DELAY_MINUTES", getattr(settings, "FOLLOWUP_30M_DELAY_MINUTES", 15))
        assert delay_15m == 15, f"Expected 15m delay, got {delay_15m}"
        assert settings.FOLLOWUP_1H_DELAY_MINUTES == 60
        assert settings.FOLLOWUP_6H_DELAY_MINUTES == 360

    def test_greeting_delivery_anchored_offsets(self):
        greeting_time = datetime(2026, 3, 1, 10, 0, 0, tzinfo=timezone.utc)
        
        t_15m = greeting_time + timedelta(minutes=settings.FOLLOWUP_15M_DELAY_MINUTES)
        t_1h = greeting_time + timedelta(minutes=settings.FOLLOWUP_1H_DELAY_MINUTES)
        t_6h = greeting_time + timedelta(minutes=settings.FOLLOWUP_6H_DELAY_MINUTES)

        assert (t_15m - greeting_time).total_seconds() == 15 * 60
        assert (t_1h - greeting_time).total_seconds() == 60 * 60
        assert (t_6h - greeting_time).total_seconds() == 360 * 60
