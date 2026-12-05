"""
Outbound Pacer Service — Warm-up Mode and Rate Limiting Evaluator.

Protects WhatsApp account reputation by enforcing:
  1. Progressive Warm-up Schedule after new QR login / account linking.
  2. Multi-tier Rate Limiting (Hourly max, Daily max, New Contacts max).
  3. Structured Logging for account quality events.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from sqlalchemy.orm import Session
from app import models
from app.config import settings

logger = logging.getLogger(__name__)


class OutboundPacer:
    """
    Evaluates outbound communication eligibility based on warm-up state and rate limits.
    """

    def __init__(self) -> None:
        self.link_time: Optional[datetime] = None

    def record_account_linked(self, linked_at: Optional[datetime] = None) -> None:
        """Record when WhatsApp account was newly linked or authenticated."""
        self.link_time = linked_at or datetime.now(tz=timezone.utc)
        logger.info(
            f"WARMUP_MODE_ENABLED | linked_at={self.link_time.isoformat()} | "
            f"warmup_active={settings.WARMUP_MODE_ENABLED}"
        )

    def get_warmup_max_contacts_today(self) -> int:
        """
        Calculate maximum new contacts allowed today based on warm-up day index.
        Schedule:
          Day 1: 15 contacts
          Day 2: 30 contacts
          Day 3: 50 contacts
          Day 4+: Standard setting MAX_NEW_CONTACTS_PER_DAY (default 30)
        """
        if not settings.WARMUP_MODE_ENABLED:
            return settings.MAX_NEW_CONTACTS_PER_DAY

        if not self.link_time:
            # Assume day 1 if link time was not recorded
            return 15

        now = datetime.now(tz=timezone.utc)
        days_since = (now - self.link_time).days + 1

        if days_since == 1:
            return 15
        elif days_since == 2:
            return 30
        elif days_since == 3:
            return 50
        else:
            return settings.MAX_NEW_CONTACTS_PER_DAY

    def check_rate_limits(self, db: Session, lead_id: int) -> Tuple[bool, Optional[str], Optional[int]]:
        """
        Check if sending an outbound communication to lead_id is permitted right now.

        Returns:
            (allowed: bool, reason: Optional[str], retry_after_seconds: Optional[int])
        """
        now = datetime.now(tz=timezone.utc)
        one_hour_ago = now - timedelta(hours=1)
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)

        # 0. Meta Account Quality Rating Guard
        try:
            meta_state = db.query(models.MetaAccountState).filter(models.MetaAccountState.id == 1).first()
            if meta_state:
                if meta_state.quality_rating == "RED":
                    logger.warning(
                        f"RATE_LIMIT_REACHED | lead_id={lead_id} | reason=META_QUALITY_RATING_RED | "
                        "action=throttle_outbound"
                    )
                    return False, "META_QUALITY_RATING_RED", 3600
        except Exception:
            pass

        sent_statuses = ["sent", "SENT", "DELIVERED", "delivered", "read", "READ"]
        # 1. Hourly Outbound Message Cap
        hourly_count = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.created_at >= one_hour_ago,
                models.CommunicationEvent.delivery_status.in_(sent_statuses),
            )
            .count()
        )
        if hourly_count >= settings.MAX_MESSAGES_PER_HOUR:
            logger.warning(
                f"RATE_LIMIT_REACHED | lead_id={lead_id} | limit_type=MAX_MESSAGES_PER_HOUR | "
                f"current={hourly_count} | max={settings.MAX_MESSAGES_PER_HOUR} | "
                f"timestamp={now.isoformat()}"
            )
            return False, "MAX_MESSAGES_PER_HOUR_EXCEEDED", 300

        # 2. Daily Outbound Message Cap
        daily_count = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.created_at >= start_of_day,
                models.CommunicationEvent.delivery_status.in_(sent_statuses),
            )
            .count()
        )
        if daily_count >= settings.MAX_MESSAGES_PER_DAY:
            logger.warning(
                f"RATE_LIMIT_REACHED | lead_id={lead_id} | limit_type=MAX_MESSAGES_PER_DAY | "
                f"current={daily_count} | max={settings.MAX_MESSAGES_PER_DAY} | "
                f"timestamp={now.isoformat()}"
            )
            return False, "MAX_MESSAGES_PER_DAY_EXCEEDED", 1800

        # 3. Warm-up & New Contacts Daily Cap
        max_contacts_today = self.get_warmup_max_contacts_today()
        new_contacts_today = (
            db.query(models.CommunicationEvent.lead_id)
            .filter(
                models.CommunicationEvent.created_at >= start_of_day,
                models.CommunicationEvent.delivery_status.in_(sent_statuses),
            )
            .distinct()
            .count()
        )

        # Check if lead_id is a new contact today
        is_already_contacted_today = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead_id,
                models.CommunicationEvent.created_at >= start_of_day,
                models.CommunicationEvent.delivery_status.in_(sent_statuses),
            )
            .first()
            is not None
        )

        if not is_already_contacted_today and new_contacts_today >= max_contacts_today:
            logger.warning(
                f"RATE_LIMIT_REACHED | lead_id={lead_id} | limit_type=MAX_NEW_CONTACTS_PER_DAY | "
                f"current={new_contacts_today} | max={max_contacts_today} | "
                f"warmup_mode={settings.WARMUP_MODE_ENABLED} | "
                f"timestamp={now.isoformat()}"
            )
            return False, "MAX_NEW_CONTACTS_PER_DAY_EXCEEDED", 3600

        return True, None, None


# Global Singleton Pacer
_pacer_instance: Optional[OutboundPacer] = None


def get_outbound_pacer() -> OutboundPacer:
    global _pacer_instance
    if _pacer_instance is None:
        _pacer_instance = OutboundPacer()
    return _pacer_instance
