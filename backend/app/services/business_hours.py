"""
business_hours.py — Business Hour Scheduling Utilities.

Centralizes IST (Asia/Kolkata) business hour logic for the follow-up system.
Enforces unambiguous business hours window: [09:00:00, 22:00:00) IST.
All proactive candidate messages are deferred if scheduled outside this window.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta, timezone
from typing import Optional

try:
    from zoneinfo import ZoneInfo
    _IST_TZ = ZoneInfo("Asia/Kolkata")
except Exception:
    _IST_TZ = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")

IST = _IST_TZ

from app.config import settings

logger = logging.getLogger(__name__)


def get_ist_now() -> datetime:
    """Return current datetime localized to Asia/Kolkata."""
    return datetime.now(timezone.utc).astimezone(_IST_TZ)


def is_business_hours(dt: Optional[datetime] = None) -> bool:
    """
    Checks if a given datetime (or now) falls strictly within business hours:
    09:00:00 <= time < 22:00:00 IST.
    """
    if dt is None:
        ist_dt = get_ist_now()
    else:
        if dt.tzinfo is None:
            # Assume UTC if naive
            dt = dt.replace(tzinfo=timezone.utc)
        ist_dt = dt.astimezone(_IST_TZ)

    start_h = getattr(settings, "BUSINESS_HOURS_START", 9)
    end_h = getattr(settings, "BUSINESS_HOURS_END", 22)
    start_time = time(start_h, 0, 0)
    end_time = time(end_h, 0, 0)

    current_t = ist_dt.time()
    return start_time <= current_t < end_time


def next_business_hour_slot(from_dt: datetime) -> datetime:
    """
    Given a target datetime, calculates the next valid business-hour slot in UTC.

    Rules:
    - If `from_dt` falls strictly within [09:00:00, 22:00:00) IST: returns `from_dt` unchanged (in UTC).
    - If `from_dt` is before 09:00:00 IST on that day: moves forward to 09:00:00 IST on the SAME day.
    - If `from_dt` is at or after 22:00:00 IST: moves forward to 09:00:00 IST on the NEXT day.

    Returns:
      Timezone-aware datetime in UTC.
    """
    if from_dt.tzinfo is None:
        from_dt = from_dt.replace(tzinfo=timezone.utc)

    ist_dt = from_dt.astimezone(_IST_TZ)

    start_h = getattr(settings, "BUSINESS_HOURS_START", 9)
    end_h = getattr(settings, "BUSINESS_HOURS_END", 22)
    start_time = time(start_h, 0, 0)
    end_time = time(end_h, 0, 0)

    current_t = ist_dt.time()

    if start_time <= current_t < end_time:
        # Already within business hours
        return from_dt.astimezone(timezone.utc)
    elif current_t < start_time:
        # Before 09:00 IST today -> adjust to 09:00:00 IST today
        adjusted_ist = ist_dt.replace(hour=start_h, minute=0, second=0, microsecond=0)
        return adjusted_ist.astimezone(timezone.utc)
    else:
        # At or after 22:00 IST -> adjust to 09:00:00 IST tomorrow
        tomorrow_ist = ist_dt + timedelta(days=1)
        adjusted_ist = tomorrow_ist.replace(hour=start_h, minute=0, second=0, microsecond=0)
        return adjusted_ist.astimezone(timezone.utc)
