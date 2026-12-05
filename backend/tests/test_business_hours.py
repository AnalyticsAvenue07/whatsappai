"""
Unit tests for Business Hours scheduling logic.
Verifies exact [09:00:00, 22:00:00) IST window, timezone conversions, and next-slot calculations.
"""

import pytest
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from app.services.business_hours import (
    is_business_hours,
    next_business_hour_slot,
    get_ist_now,
)

_IST = ZoneInfo("Asia/Kolkata")


def test_business_hours_within_window():
    # 10:30 AM IST -> within window
    dt_ist = datetime(2026, 8, 27, 10, 30, 0, tzinfo=_IST)
    dt_utc = dt_ist.astimezone(timezone.utc)
    assert is_business_hours(dt_utc) is True

    # 21:59:59 IST -> within window (last second)
    dt_ist_last = datetime(2026, 8, 27, 21, 59, 59, tzinfo=_IST)
    assert is_business_hours(dt_ist_last.astimezone(timezone.utc)) is True

    # 09:00:00 IST -> exact start boundary (included)
    dt_ist_start = datetime(2026, 8, 27, 9, 0, 0, tzinfo=_IST)
    assert is_business_hours(dt_ist_start.astimezone(timezone.utc)) is True


def test_business_hours_outside_window():
    # 08:59:59 IST -> before start
    dt_before = datetime(2026, 8, 27, 8, 59, 59, tzinfo=_IST)
    assert is_business_hours(dt_before.astimezone(timezone.utc)) is False

    # 22:00:00 IST -> exact end boundary (excluded)
    dt_end = datetime(2026, 8, 27, 22, 0, 0, tzinfo=_IST)
    assert is_business_hours(dt_end.astimezone(timezone.utc)) is False

    # 23:30:00 IST -> late night
    dt_night = datetime(2026, 8, 27, 23, 30, 0, tzinfo=_IST)
    assert is_business_hours(dt_night.astimezone(timezone.utc)) is False

    # 03:00:00 IST -> early morning
    dt_early = datetime(2026, 8, 27, 3, 0, 0, tzinfo=_IST)
    assert is_business_hours(dt_early.astimezone(timezone.utc)) is False


def test_next_business_hour_slot_inside_window():
    # Target is 14:00 IST -> returned unchanged
    dt_inside = datetime(2026, 8, 27, 14, 0, 0, tzinfo=_IST).astimezone(timezone.utc)
    slot = next_business_hour_slot(dt_inside)
    assert slot == dt_inside


def test_next_business_hour_slot_before_start():
    # Target is 06:30 IST on Aug 27 -> should move to 09:00:00 IST on Aug 27
    dt_early = datetime(2026, 8, 27, 6, 30, 0, tzinfo=_IST).astimezone(timezone.utc)
    slot = next_business_hour_slot(dt_early)
    expected = datetime(2026, 8, 27, 9, 0, 0, tzinfo=_IST).astimezone(timezone.utc)
    assert slot == expected


def test_next_business_hour_slot_after_end():
    # Target is 22:15 IST on Aug 27 -> should move to 09:00:00 IST on Aug 28
    dt_late = datetime(2026, 8, 27, 22, 15, 0, tzinfo=_IST).astimezone(timezone.utc)
    slot = next_business_hour_slot(dt_late)
    expected = datetime(2026, 8, 28, 9, 0, 0, tzinfo=_IST).astimezone(timezone.utc)
    assert slot == expected
