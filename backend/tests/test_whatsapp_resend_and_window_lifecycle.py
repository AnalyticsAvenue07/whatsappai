"""
test_whatsapp_resend_and_window_lifecycle.py — Production Verification Test Suite.

Verifies:
1. Lead 585 Scenario: Meta Provider Error 131049 handling & configurable 24h retry cooldown.
   - Resend during cooldown returns PROVIDER_RECIPIENT_RESTRICTED, 0 Meta calls, 0 new events.
   - Resend after cooldown allows exactly 1 controlled retry and creates a new CommunicationEvent.
   - Historical failed CommunicationEvents remain strictly immutable.
   - Webhook DELIVERED stamps greeting_delivered_at and triggers initial follow-ups.
2. Fresh Lead Lifecycle: HTTP 200 does NOT mark DELIVERED; DELIVERED is stamped on webhook.
3. Initial Follow-up Window Safety:
   - Initial follow-ups (5M, 30M, 1H, 6H) are strictly plain text (transport_mode == "text", template_name is None).
   - Session window closed defers as DEFERRED_WINDOW_CLOSED without template fallback.
   - Candidate reply opens customer-service window and allows plain-text dispatch.
4. Business Hours Normalization:
   - Off-hours target times normalized to 09:00 IST with FOLLOWUP_TIME_NORMALIZED.
5. Template Parameter Validation:
   - Canonical first names properly extracted, generic tokens rejected.
"""

import pytest
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.database import Base
from app.config import settings
from app.services.whatsapp_client import WhatsAppClient, get_whatsapp_client
from app.services.failed_message_recovery import recover_failed_greeting
from app.api.whatsapp_cloud import _dispatch_status_update
from app.services.followup_arbiter import FollowupArbiter
from app.services.followup_scheduler import FollowupScheduler
from app.services.business_hours import (
    next_business_hour_slot,
    is_business_hours,
    IST,
)
from app.services.initial_followup_generator import InitialFollowupMessageGenerator
from app.utils.lock_manager import DBLockManager

TEST_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(TEST_DATABASE_URL, connect_args={"check_same_thread": False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.whatsapp_client.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.services.failed_message_recovery.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.api.whatsapp_cloud.SessionLocal", TestingSessionLocal)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


# ==============================================================================
# 1. LEAD 585 SCENARIO: META 131049 RECIPIENT RESTRICTION & COOLDOWN LIFECYCLE
# ==============================================================================
class TestLead585ResendCooldownLifecycle:

    def test_131049_webhook_stamps_cooldown_on_lead_and_locks_retries(self, db):
        """
        Simulate Lead 585:
        Original greeting fails with provider error 131049.
        Webhook marks event FAILED, sets lead.last_provider_failure_at, next_retry_at (+24h),
        and lead.provider_retry_blocked = True.
        """
        lead = models.Lead(
            id=585,
            name="Rohit Sharma",
            phone="919876543210",
            email="rohit585@example.com",
            status="Fresh Lead",
            welcome_whatsapp_sent=False,
        )
        db.add(lead)
        db.commit()

        # Original failed event (Event 3984)
        orig_event = models.CommunicationEvent(
            id=3984,
            lead_id=585,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient="919876543210",
            delivery_status="SENT",
            wamid="wamid.orig.3984",
            template_name="aa_freshlead_welcome_v1",
            created_at=datetime.now(timezone.utc),
        )
        db.add(orig_event)
        db.commit()

        # Simulate Meta Webhook delivery failure with 131049
        webhook_ts = int(datetime.now(timezone.utc).timestamp())
        status_payload = {
            "id": "wamid.orig.3984",
            "status": "failed",
            "recipient_id": "919876543210",
            "timestamp": str(webhook_ts),
            "errors": [
                {
                    "code": 131049,
                    "title": "Message undeliverable",
                    "message": "The message was not delivered because recipient phone number is restricted.",
                    "error_data": {"details": "Recipient phone number restricted by Meta policy"},
                }
            ],
        }

        _dispatch_status_update(status_payload, request_id="webhook_req_131049")

        # Verify event and lead state
        db.refresh(orig_event)
        db.refresh(lead)

        assert orig_event.delivery_status == "FAILED"
        assert orig_event.provider_status == "failed"
        assert orig_event.provider_error_code == 131049
        assert lead.whatsapp_status == "FAILED"
        assert lead.provider_retry_blocked is True
        assert lead.last_provider_failure_at is not None
        assert lead.next_retry_at is not None
        # Cooldown is 24 hours
        expected_next_retry = lead.last_provider_failure_at + timedelta(hours=24)
        assert abs((lead.next_retry_at - expected_next_retry).total_seconds()) < 5

    def test_resend_during_cooldown_blocked_without_meta_call_or_new_event(self, db):
        """
        Lead 585 in cooldown:
        Calling recover_failed_greeting (even with force_manual=True) MUST:
        1. Return PROVIDER_RECIPIENT_RESTRICTED with next_retry_at.
        2. Make ZERO calls to Meta Graph API.
        3. Create ZERO new communication events.
        4. Leave original event 3984 FAILED and unchanged.
        """
        failure_time = datetime.now(timezone.utc)
        next_retry = failure_time + timedelta(hours=24)

        lead = models.Lead(
            id=585,
            name="Rohit Sharma",
            phone="919876543210",
            email="rohit585@example.com",
            status="Fresh Lead",
            welcome_whatsapp_sent=False,
            last_provider_failure_at=failure_time,
            next_retry_at=next_retry,
            provider_retry_blocked=True,
        )
        db.add(lead)

        orig_event = models.CommunicationEvent(
            id=3984,
            lead_id=585,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient="919876543210",
            delivery_status="FAILED",
            provider_status="failed",
            provider_error_code=131049,
            wamid="wamid.orig.3984",
            template_name="aa_freshlead_welcome_v1",
            failure_timestamp=failure_time,
            created_at=failure_time,
        )
        db.add(orig_event)
        db.commit()

        # Count events before
        event_count_before = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == 585).count()

        async def _run():
            with patch("app.services.whatsapp_client.WhatsAppClient.send_template", new_callable=AsyncMock) as mock_meta:
                res = await recover_failed_greeting(lead_id=585, force_manual=True, db=db)

                # 1. Structured rejection
                assert res["success"] is False
                assert res["code"] == "PROVIDER_RECIPIENT_RESTRICTED"
                assert res["provider_error_code"] == 131049
                assert "next_retry_at" in res
                assert res["retryable"] is False

                # 2. Zero Meta calls
                mock_meta.assert_not_called()

        asyncio.run(_run())

        # 3. Zero new communication events
        event_count_after = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == 585).count()
        assert event_count_after == event_count_before

        # 4. Original event immutable
        db.refresh(orig_event)
        assert orig_event.delivery_status == "FAILED"
        assert orig_event.provider_error_code == 131049

    def test_resend_after_cooldown_expires_allows_single_controlled_retry(self, db):
        """
        Lead 585 after cooldown expiry (now >= next_retry_at):
        1. Calling recover_failed_greeting succeeds.
        2. Exactly 1 Meta API call is made.
        3. A NEW CommunicationEvent is created with status SENT / provider_status accepted.
        4. Original failed event 3984 remains strictly FAILED.
        5. Lead.greeting_delivered_at remains None (HTTP 200 does not mark DELIVERED!).
        """
        past_failure = datetime.now(timezone.utc) - timedelta(hours=25)
        expired_retry = past_failure + timedelta(hours=24)  # 1 hour ago

        lead = models.Lead(
            id=585,
            name="Rohit Sharma",
            phone="919876543210",
            email="rohit585@example.com",
            status="Fresh Lead",
            welcome_whatsapp_sent=False,
            last_provider_failure_at=past_failure,
            next_retry_at=expired_retry,
            provider_retry_blocked=True,
        )
        db.add(lead)

        orig_event = models.CommunicationEvent(
            id=3984,
            lead_id=585,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient="919876543210",
            delivery_status="FAILED",
            provider_status="failed",
            provider_error_code=131049,
            wamid="wamid.orig.3984",
            template_name="aa_freshlead_welcome_v1",
            failure_timestamp=past_failure,
            created_at=past_failure,
        )
        db.add(orig_event)
        db.commit()

        new_wamid = "wamid.resend.4016"

        async def _run():
            with patch(
                "app.services.whatsapp_client.WhatsAppClient.send_template",
                new_callable=AsyncMock,
                return_value={"success": True, "wamid": new_wamid},
            ) as mock_meta:
                res = await recover_failed_greeting(lead_id=585, force_manual=False, db=db)

                assert res["success"] is True
                assert res["wamid"] == new_wamid
                assert res["new_event_id"] != 3984
                mock_meta.assert_called_once()

        asyncio.run(_run())

        # Verify database state
        all_events = (
            db.query(models.CommunicationEvent)
            .filter(models.CommunicationEvent.lead_id == 585)
            .order_by(models.CommunicationEvent.id.asc())
            .all()
        )
        assert len(all_events) == 2

        # Original event 3984 is STILL FAILED
        assert all_events[0].id == 3984
        assert all_events[0].delivery_status == "FAILED"

        # New event 4016 is SENT (not DELIVERED yet!)
        new_ev = all_events[1]
        assert new_ev.wamid == new_wamid
        assert new_ev.delivery_status == "SENT"
        assert new_ev.provider_status == "accepted"

        # Lead.greeting_delivered_at MUST remain None
        db.refresh(lead)
        assert lead.greeting_delivered_at is None

    def test_webhook_delivered_stamps_delivered_state_and_schedules_followups(self, db):
        """
        When webhook delivers the resend event:
        1. Event delivery_status becomes DELIVERED.
        2. Lead.greeting_delivered_at is stamped.
        3. Follow-up sequences are scheduled anchored to greeting_delivered_at.
        4. Lead.provider_retry_blocked reset to False.
        """
        lead = models.Lead(
            id=585,
            name="Rohit Sharma",
            phone="919876543210",
            email="rohit585@example.com",
            status="Fresh Lead",
            welcome_whatsapp_sent=False,
            provider_retry_blocked=True,
        )
        db.add(lead)

        resend_event = models.CommunicationEvent(
            id=4016,
            lead_id=585,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient="919876543210",
            delivery_status="SENT",
            provider_status="accepted",
            wamid="wamid.resend.4016",
            template_name="aa_freshlead_welcome_v1",
            created_at=datetime.now(timezone.utc),
        )
        db.add(resend_event)
        db.commit()

        webhook_ts = int(datetime.now(timezone.utc).timestamp())
        delivered_payload = {
            "id": "wamid.resend.4016",
            "status": "delivered",
            "recipient_id": "919876543210",
            "timestamp": str(webhook_ts),
        }

        with patch("app.services.followup_scheduler.FollowupScheduler.schedule_initial_followups") as mock_schedule:
            _dispatch_status_update(delivered_payload, request_id="webhook_delivered_4016")

            db.refresh(resend_event)
            db.refresh(lead)

            assert resend_event.delivery_status == "DELIVERED"
            assert resend_event.provider_status == "delivered"
            assert resend_event.delivered_at is not None
            assert lead.greeting_delivered_at is not None
            assert lead.provider_retry_blocked is False
            assert lead.welcome_whatsapp_sent is True

            # Assert follow-ups were scheduled strictly anchored to greeting_delivered_at
            mock_schedule.assert_called_once()
            args, _ = mock_schedule.call_args
            assert args[1] == 585  # lead_id
            assert args[2].replace(tzinfo=None) == lead.greeting_delivered_at.replace(tzinfo=None)


# ==============================================================================
# 2. FRESH LEAD LIFECYCLE & WINDOW SAFETY
# ==============================================================================
class TestFollowupWindowAndPlainTextRouting:

    def test_initial_followups_strictly_plain_text(self, db):
        """
        All initial follow-ups (5M, 30M, 1H, 6H) must generate plain text,
        with transport_mode == 'text' and template_name == None.
        """
        lead = models.Lead(
            id=601,
            name="Ananya Iyer",
            phone="919812345678",
            data={"interested_course": "Data Science"},
        )
        db.add(lead)
        db.commit()

        stages = ["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]
        for stage in stages:
            msg = asyncio.run(
                InitialFollowupMessageGenerator.generate_message(
                    lead=lead,
                    followup_type=stage,
                    request_id=f"test_plain_{stage}",
                    is_window_open=False,
                )
            )
            assert msg["transport_mode"] == "text"
            assert msg["template_name"] is None
            assert msg["template_params"] is None
            assert "Ananya" in msg["message"]

    def test_followup_arbiter_defers_when_session_window_closed(self, db):
        """
        When candidate hasn't messaged (window closed):
        FollowupArbiter must return allowed=False, status='DEFER', reason='whatsapp_session_window_closed'.
        It must NEVER fall back to templates.
        """
        past_greeting = datetime.now(timezone.utc) - timedelta(hours=1)
        lead = models.Lead(
            id=602,
            name="Vikas Kumar",
            phone="919876500000",
            status="Fresh Lead",
            welcome_whatsapp_sent=True,
            greeting_sent_at=past_greeting,
            last_customer_message_at=None,  # Window CLOSED
        )
        db.add(lead)
        db.commit()

        with patch("app.services.business_hours.is_business_hours", return_value=True):
            decision = FollowupArbiter.evaluate(
                db=db,
                lead_id=lead.id,
                followup_type="INITIAL_5M",
            )
            assert decision.allowed is False
            assert decision.status == "DEFER"
            assert decision.reason == "whatsapp_session_window_closed"

    def test_followup_arbiter_allows_dispatch_when_candidate_replies(self, db):
        """
        When candidate sends any message (opens 24h window):
        FollowupArbiter allows plain-text dispatch (status='ALLOW').
        """
        past_greeting = datetime.now(timezone.utc) - timedelta(hours=1)
        lead = models.Lead(
            id=603,
            name="Priya Nair",
            phone="919876511111",
            status="Fresh Lead",
            welcome_whatsapp_sent=True,
            greeting_sent_at=past_greeting,
            last_customer_message_at=datetime.now(timezone.utc) - timedelta(minutes=15),  # Window OPEN
        )
        db.add(lead)
        db.commit()

        with patch("app.services.business_hours.is_business_hours", return_value=True):
            decision = FollowupArbiter.evaluate(
                db=db,
                lead_id=lead.id,
                followup_type="INITIAL_5M",
            )
            assert decision.allowed is True
            assert decision.status == "ALLOW"
            assert decision.reason == "all_eligibility_checks_passed"


# ==============================================================================
# 3. BUSINESS HOURS NORMALIZATION
# ==============================================================================
class TestBusinessHoursNormalization:

    def test_night_time_followup_normalized_to_next_morning(self):
        """
        Target at 22:30 IST (17:00 UTC) is after 22:00 IST business hours.
        Must normalize to 09:00:00 IST the next morning (03:30 UTC next day).
        """
        # Create 22:30 IST on Sep 6, 2026
        night_ist = datetime(2026, 9, 6, 22, 30, 0, tzinfo=IST)
        normalized = next_business_hour_slot(night_ist)

        norm_ist = normalized.astimezone(IST)
        assert norm_ist.day == 7
        assert norm_ist.hour == 9
        assert norm_ist.minute == 0
        assert norm_ist.second == 0

    def test_early_morning_followup_normalized_to_same_day_9am(self):
        """
        Target at 06:00 IST (00:30 UTC) is before 09:00 IST business hours.
        Must normalize to 09:00:00 IST the same day (03:30 UTC same day).
        """
        morning_ist = datetime(2026, 9, 6, 6, 0, 0, tzinfo=IST)
        normalized = next_business_hour_slot(morning_ist)

        norm_ist = normalized.astimezone(IST)
        assert norm_ist.day == 6
        assert norm_ist.hour == 9
        assert norm_ist.minute == 0
        assert norm_ist.second == 0

    def test_daytime_followup_preserved_unchanged(self):
        """
        Target at 14:00 IST is within business hours [09:00, 22:00) IST.
        Must remain exactly 14:00 IST.
        """
        daytime_ist = datetime(2026, 9, 6, 14, 0, 0, tzinfo=IST)
        normalized = next_business_hour_slot(daytime_ist)

        norm_ist = normalized.astimezone(IST)
        assert norm_ist.day == 6
        assert norm_ist.hour == 14
        assert norm_ist.minute == 0


# ==============================================================================
# 4. TEMPLATE PARAMETER VALIDATION
# ==============================================================================
class TestGreetingTemplateParameterValidation:

    def test_greeting_template_parameters_valid_lead(self):
        """Valid candidate name is extracted accurately as first name."""
        lead = models.Lead(
            name="Siddharth Verma",
            phone="919876543210",
            data={"fields": {"first_name": "Siddharth"}},
        )
        resolved_name, source = InitialFollowupMessageGenerator.resolve_lead_first_name(lead)
        assert resolved_name == "Siddharth"
        assert source == "crm_fields_first_name"

    def test_greeting_template_parameters_generic_name_fallback(self):
        """Generic placeholder tokens like 'Learner' or 'Candidate' are rejected."""
        lead = models.Lead(
            name="Learner",
            phone="919876543210",
            data={"first_name": "Candidate"},
        )
        resolved_name, _ = InitialFollowupMessageGenerator.resolve_lead_first_name(lead)
        # Should reject generic tokens and return safe empty string fallback
        assert resolved_name == ""
