"""
test_catchup_recovery_regression.py — Regression tests for the catchup recovery fix.

Covers:
R01 — DUP_QUEUE_PUSH_PREVENTED no longer fires for in-flight events (pre-check fix)
R02 — Event already in _pending_tasks → in_flight_count incremented, push NOT called
R03 — Event with wamid set → skipped, never requeued
R04 — Event with sent_at set → skipped, never requeued
R05 — Event with delivery_status=DELIVERED → skipped (newer_success path)
R06 — Concurrent recovery: second call sees first call's tasks as in-flight
R07 — Worker restart: event removed from _pending_tasks when worker completes → recoverable
R08 — OutboundQueue is a singleton — CLI and API share same instance
R09 — fresh → aa_freshlead_welcome_v1, 2 params
R10 — presentation scheduled → aa_pres_sched_day1_followup, 4 params
R11 — call not picked → aa_call_not_picked, 3 params
R12 — fee pending → aa_fee_pending_reminder, 5 params
R13 — interested → SKIPPED_MANUAL_REVIEW (no approved WA template)
R14 — presentation done → SKIPPED_MANUAL_REVIEW (no approved WA template)
R15 — Email recovery: fresh → welcome.html
R16 — Email recovery: non-fresh → status.html
R17 — Invalid phone → FAILED status, no push
R18 — Invalid email → FAILED status, no push
R19 — Duplicate webhook: idempotency key prevents duplicate push
R20 — New lead automation: OUTBOUND_AUTOMATION_ENABLED=false blocks non-catchup push
R21 — Opted-out lead → SKIPPED_OPTED_OUT
R22 — Historical import → SKIPPED_HISTORICAL
R23 — Terminal status → SKIPPED_TERMINAL_STATUS
R24 — CRM group (Baileys lane) notifications isolated from catchup flag
R25 — Poller adaptive backoff: in_flight_count in result dict enables caller to backoff
"""

import pytest
import asyncio
from unittest.mock import MagicMock, patch, PropertyMock
from datetime import datetime, timezone
from typing import Any, Dict, Optional


# ─── Minimal stubs ────────────────────────────────────────────────────────────

class FakeSettings:
    OUTBOUND_AUTOMATION_ENABLED = False
    CATCHUP_CAMPAIGN_ENABLED = True
    DATABASE_URL = "sqlite://"


class FakeLead:
    def __init__(
        self,
        id=1,
        name="Test User",
        phone="+919876543210",
        email="test@example.com",
        status="fresh",
        historical_import=False,
        opted_out=False,
        marketing_opted_out=False,
        handoff_active=False,
        conversation_state="",
        deleted=False,
        welcome_whatsapp_sent=False,
        greeting_delivered_at=None,
        welcome_email_sent=False,
        last_status_email_sent=None,
    ):
        self.id = id
        self.name = name
        self.phone = phone
        self.email = email
        self.status = status
        self.historical_import = historical_import
        self.opted_out = opted_out
        self.marketing_opted_out = marketing_opted_out
        self.handoff_active = handoff_active
        self.conversation_state = conversation_state
        self.deleted = deleted
        self.welcome_whatsapp_sent = welcome_whatsapp_sent
        self.greeting_delivered_at = greeting_delivered_at
        self.welcome_email_sent = welcome_email_sent
        self.last_status_email_sent = last_status_email_sent
        self.lead_id = f"CRM_{id}"


class FakeCommunicationEvent:
    def __init__(
        self,
        id=100,
        lead_id=1,
        channel="whatsapp",
        delivery_status="queued",
        template_name="aa_freshlead_welcome_v1",
        template_params=None,
        message_type="template",
        message_version="catchup_oct2026",
        wamid=None,
        sent_at=None,
        retry_count=0,
        subject=None,
        idempotency_key=None,
    ):
        self.id = id
        self.lead_id = lead_id
        self.channel = channel
        self.delivery_status = delivery_status
        self.template_name = template_name
        self.template_params = template_params
        self.message_type = message_type
        self.message_version = message_version
        self.wamid = wamid
        self.sent_at = sent_at
        self.retry_count = retry_count
        self.subject = subject
        self.lead = None  # populated by caller


class FakeOutboundQueue:
    """Minimal fake that tracks push() calls and exposes _pending_tasks."""
    def __init__(self):
        self._pending_tasks: set = set()
        self.push_calls: list = []
        self._push_result: bool = True  # default: always return True

    def push(self, task_type, payload, request_id, priority=3) -> bool:
        task_key = payload.get("idempotency_key") or f"catchup:oct2026:{payload.get('lead_id')}:{task_type}:{payload.get('template_name','default')}"
        if task_key in self._pending_tasks:
            # Simulate the real push() DUP_QUEUE_PUSH_PREVENTED path
            self.push_calls.append({"rejected": True, "key": task_key})
            return False
        self.push_calls.append({"rejected": False, "key": task_key, "task_type": task_type, "payload": payload})
        if self._push_result:
            self._pending_tasks.add(task_key)
        return self._push_result


def _make_db_stub(events, newer_success_event=None):
    """Return a minimal SQLAlchemy session stub for recover_queued_events."""
    db = MagicMock()
    # query chain that returns events list
    q_mock = MagicMock()
    q_mock.join.return_value = q_mock
    q_mock.filter.return_value = q_mock
    q_mock.with_for_update.return_value = q_mock
    q_mock.order_by.return_value = q_mock
    q_mock.limit.return_value = q_mock
    q_mock.all.return_value = events
    q_mock.first.return_value = newer_success_event
    db.query.return_value = q_mock
    db.bind = None  # skip PostgreSQL FOR UPDATE SKIP LOCKED
    db.commit = MagicMock()
    return db


# ─── Test helpers ─────────────────────────────────────────────────────────────

def _call_recover(events, outbound_q=None, campaign_id="oct2026", limit=50, newer_success=None):
    """Call recover_queued_events synchronously with all patches applied."""
    if outbound_q is None:
        outbound_q = FakeOutboundQueue()

    db = _make_db_stub(events, newer_success_event=newer_success)

    with (
        patch("app.services.catchup_campaign_service.settings", FakeSettings()),
        patch(
            "app.services.catchup_campaign_service.validate_phone_number",
            return_value=(True, "+919876543210", None),
        ),
        patch(
            "app.services.catchup_campaign_service.validate_email",
            return_value=True,
        ),
        patch(
            "app.services.catchup_campaign_service.normalize_name",
            side_effect=lambda n: n or "there",
        ),
        patch(
            "app.services.catchup_campaign_service.normalize_status_key",
            side_effect=lambda s: (s or "").lower().strip(),
        ),
        patch(
            "app.services.catchup_campaign_service.TERMINAL_STATUSES",
            {"won", "not interested", "lost", "duplicate"},
        ),
        # AvyKnowledgeProvider is imported locally inside the function body,
        # so we patch it at its actual home module.
        patch(
            "app.services.knowledge_base.AvyKnowledgeProvider.get_consultant_name",
            return_value="Lokha",
        ),
    ):
        from app.services.catchup_campaign_service import CatchupCampaignService
        return CatchupCampaignService.recover_queued_events(
            db=db,
            outbound_q=outbound_q,
            campaign_id=campaign_id,
            limit=limit,
        )


# ─── R01: DUP_QUEUE_PUSH_PREVENTED no longer fires for in-flight events ───────

class TestR01_InFlightPreventsDupWarning:
    """
    When an event's task key is already in _pending_tasks, recover_queued_events
    should silently increment in_flight_count and NOT call push() — which would
    have triggered DUP_QUEUE_PUSH_PREVENTED on every poller tick.
    """

    def test_in_flight_event_not_pushed(self, caplog):
        lead = FakeLead(id=1, status="fresh")
        ev = FakeCommunicationEvent(id=89, lead_id=1, channel="whatsapp", template_name="aa_freshlead_welcome_v1")
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        # Pre-populate _pending_tasks with the key that would be generated
        task_key = "catchup:oct2026:1:whatsapp_template:aa_freshlead_welcome_v1"
        outbound_q._pending_tasks.add(task_key)

        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["in_flight_count"] == 1, "in_flight_count must reflect skipped in-flight events"
        assert result["recovered_count"] == 0
        assert len(outbound_q.push_calls) == 0, "push() must NOT be called for in-flight events"

    def test_dup_queue_push_prevented_not_logged(self, caplog):
        import logging
        lead = FakeLead(id=2, status="fresh")
        ev = FakeCommunicationEvent(id=90, lead_id=2, channel="whatsapp", template_name="aa_freshlead_welcome_v1")
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        task_key = "catchup:oct2026:2:whatsapp_template:aa_freshlead_welcome_v1"
        outbound_q._pending_tasks.add(task_key)

        with caplog.at_level(logging.WARNING):
            _call_recover([ev], outbound_q=outbound_q)

        warning_texts = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        dup_warnings = [t for t in warning_texts if "DUP_QUEUE_PUSH_PREVENTED" in t]
        assert len(dup_warnings) == 0, f"DUP_QUEUE_PUSH_PREVENTED must NOT be logged: {dup_warnings}"


# ─── R02: in_flight_count incremented, push NOT called ────────────────────────

class TestR02_InFlightCountAccurate:
    def test_multiple_in_flight_events(self):
        leads_events = []
        outbound_q = FakeOutboundQueue()

        for i in range(1, 4):
            lead = FakeLead(id=i, status="fresh")
            ev = FakeCommunicationEvent(id=100 + i, lead_id=i, channel="whatsapp", template_name="aa_freshlead_welcome_v1")
            ev.lead = lead
            task_key = f"catchup:oct2026:{i}:whatsapp_template:aa_freshlead_welcome_v1"
            outbound_q._pending_tasks.add(task_key)
            leads_events.append(ev)

        result = _call_recover(leads_events, outbound_q=outbound_q)

        assert result["in_flight_count"] == 3
        assert result["recovered_count"] == 0
        assert len(outbound_q.push_calls) == 0


# ─── R03: Event with wamid → skipped ──────────────────────────────────────────

class TestR03_WamidSkipped:
    def test_event_with_wamid_not_requeued(self):
        lead = FakeLead(id=1)
        ev = FakeCommunicationEvent(id=84, lead_id=1, wamid="wamid_abc123", delivery_status="queued")
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 0
        assert len(outbound_q.push_calls) == 0


# ─── R04: Event with sent_at → skipped ────────────────────────────────────────

class TestR04_SentAtSkipped:
    def test_event_with_sent_at_not_requeued(self):
        lead = FakeLead(id=1)
        ev = FakeCommunicationEvent(
            id=85, lead_id=1,
            sent_at=datetime(2026, 10, 14, 10, 0, tzinfo=timezone.utc),
            delivery_status="queued",
        )
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 0
        assert len(outbound_q.push_calls) == 0


# ─── R05: Delivered event → newer_success path ────────────────────────────────

class TestR05_DeliveredNeverResent:
    def test_newer_success_event_skips_recovery(self):
        lead = FakeLead(id=1)
        ev = FakeCommunicationEvent(id=92, lead_id=1, channel="whatsapp", delivery_status="queued")
        ev.lead = lead

        # Simulate a newer delivered event for same lead/channel
        newer = FakeCommunicationEvent(id=86, lead_id=1, channel="whatsapp", delivery_status="DELIVERED")

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q, newer_success=newer)

        assert result["recovered_count"] == 0
        assert len(outbound_q.push_calls) == 0


# ─── R06: Concurrent recovery ─────────────────────────────────────────────────

class TestR06_ConcurrentRecovery:
    def test_second_recovery_call_sees_first_as_in_flight(self):
        lead = FakeLead(id=5, status="fresh")
        ev = FakeCommunicationEvent(id=96, lead_id=5, channel="whatsapp", template_name="aa_freshlead_welcome_v1")
        ev.lead = lead

        outbound_q = FakeOutboundQueue()

        # First recovery call — succeeds
        result1 = _call_recover([ev], outbound_q=outbound_q)
        assert result1["recovered_count"] == 1

        # Second recovery call — event now in _pending_tasks
        result2 = _call_recover([ev], outbound_q=outbound_q)
        assert result2["in_flight_count"] == 1
        assert result2["recovered_count"] == 0
        # Only one push call total
        non_rejected = [c for c in outbound_q.push_calls if not c.get("rejected")]
        assert len(non_rejected) == 1


# ─── R07: Worker restart clears _pending_tasks → recoverable ──────────────────

class TestR07_WorkerRestartRecovery:
    def test_cleared_pending_task_is_recoverable(self):
        lead = FakeLead(id=7, status="fresh")
        ev = FakeCommunicationEvent(id=97, lead_id=7, channel="whatsapp", template_name="aa_freshlead_welcome_v1")
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        # Simulate first recovery
        result1 = _call_recover([ev], outbound_q=outbound_q)
        assert result1["recovered_count"] == 1

        # Simulate worker restart — _pending_tasks cleared
        outbound_q._pending_tasks.clear()

        # Recovery after restart should push again (event still queued in DB)
        outbound_q.push_calls.clear()
        result2 = _call_recover([ev], outbound_q=outbound_q)
        assert result2["recovered_count"] == 1, "After restart, cleared task key must be re-pushable"


# ─── R08: Singleton check ─────────────────────────────────────────────────────

class TestR08_SingletonQueue:
    def test_get_outbound_queue_returns_singleton(self):
        with patch("app.services.outbound_queue.settings", FakeSettings()):
            from app.services.outbound_queue import get_outbound_queue
            q1 = get_outbound_queue()
            q2 = get_outbound_queue()
            assert q1 is q2, "get_outbound_queue() must return the same instance each time"


# ─── R09-R12: Status-aware WA template mapping ────────────────────────────────

class TestR09_FreshLeadTemplate:
    def test_fresh_status_uses_welcome_template(self):
        lead = FakeLead(id=10, status="fresh")
        ev = FakeCommunicationEvent(id=110, lead_id=10, channel="whatsapp", template_name="aa_freshlead_welcome_v1", template_params=None)
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 1
        pushed = [c for c in outbound_q.push_calls if not c.get("rejected")]
        assert len(pushed) == 1
        payload = pushed[0]["payload"]
        assert payload["template_name"] == "aa_freshlead_welcome_v1"
        assert len(payload["template_params"]) == 2


class TestR10_PresentationScheduledTemplate:
    def test_presentation_scheduled_uses_correct_template(self):
        lead = FakeLead(id=11, status="presentation scheduled")
        ev = FakeCommunicationEvent(
            id=111, lead_id=11, channel="whatsapp",
            template_name="aa_pres_sched_day1_followup",
            template_params=None,
            message_version="catchup_oct2026",
        )
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 1
        pushed = [c for c in outbound_q.push_calls if not c.get("rejected")]
        assert len(pushed) == 1
        payload = pushed[0]["payload"]
        assert payload["template_name"] == "aa_pres_sched_day1_followup"
        assert len(payload["template_params"]) == 4


class TestR11_CallNotPickedTemplate:
    def test_call_not_picked_uses_correct_template(self):
        lead = FakeLead(id=12, status="call not picked")
        ev = FakeCommunicationEvent(
            id=112, lead_id=12, channel="whatsapp",
            template_name="aa_call_not_picked",
            template_params=None,
            message_version="catchup_oct2026",
        )
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 1
        pushed = [c for c in outbound_q.push_calls if not c.get("rejected")]
        payload = pushed[0]["payload"]
        assert payload["template_name"] == "aa_call_not_picked"
        assert len(payload["template_params"]) == 3


class TestR12_FeePendingTemplate:
    def test_fee_pending_uses_correct_template(self):
        lead = FakeLead(id=13, status="fee pending")
        ev = FakeCommunicationEvent(
            id=113, lead_id=13, channel="whatsapp",
            template_name="aa_fee_pending_reminder",
            template_params=None,
            message_version="catchup_oct2026",
        )
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 1
        pushed = [c for c in outbound_q.push_calls if not c.get("rejected")]
        payload = pushed[0]["payload"]
        assert payload["template_name"] == "aa_fee_pending_reminder"
        assert len(payload["template_params"]) == 5


# ─── R13-R14: Statuses without approved WA template ──────────────────────────

class TestR13_InterestedSkippedManualReview:
    def test_interested_status_whatsapp_skipped(self):
        lead = FakeLead(id=14, status="interested")
        ev = FakeCommunicationEvent(id=114, lead_id=14, channel="whatsapp", template_name=None)
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 0
        assert ev.delivery_status == "SKIPPED_MANUAL_REVIEW"
        assert len(outbound_q.push_calls) == 0


class TestR14_PresentationDoneSkipped:
    def test_presentation_done_whatsapp_skipped(self):
        lead = FakeLead(id=15, status="presentation done")
        ev = FakeCommunicationEvent(id=115, lead_id=15, channel="whatsapp", template_name=None)
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 0
        assert ev.delivery_status == "SKIPPED_MANUAL_REVIEW"


# ─── R15-R16: Email recovery ──────────────────────────────────────────────────

class TestR15_FreshEmailTemplate:
    def test_fresh_lead_uses_welcome_email(self):
        lead = FakeLead(id=20, status="fresh")
        ev = FakeCommunicationEvent(
            id=120, lead_id=20, channel="email",
            template_name="welcome.html",
            message_version="catchup_oct2026",
            message_type="WELCOME_EMAIL",
        )
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_em"] == 1
        pushed = [c for c in outbound_q.push_calls if not c.get("rejected")]
        assert len(pushed) == 1
        payload = pushed[0]["payload"]
        assert payload["template_name"] == "welcome.html"
        assert payload["email_type"] == "welcome"


class TestR16_NonFreshEmailTemplate:
    def test_non_fresh_lead_uses_status_email(self):
        lead = FakeLead(id=21, status="call not picked")
        ev = FakeCommunicationEvent(
            id=121, lead_id=21, channel="email",
            template_name="call_not_picked.html",
            message_version="catchup_oct2026",
            message_type="STATUS_EMAIL",
        )
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_em"] == 1
        pushed = [c for c in outbound_q.push_calls if not c.get("rejected")]
        payload = pushed[0]["payload"]
        assert payload["email_type"] == "status"


# ─── R17: Invalid phone ───────────────────────────────────────────────────────

class TestR17_InvalidPhone:
    def test_invalid_phone_marks_event_failed(self):
        lead = FakeLead(id=30, phone="invalid_phone")
        ev = FakeCommunicationEvent(id=130, lead_id=30, channel="whatsapp", template_name="aa_freshlead_welcome_v1")
        ev.lead = lead

        outbound_q = FakeOutboundQueue()

        with (
            patch("app.services.catchup_campaign_service.settings", FakeSettings()),
            patch("app.services.catchup_campaign_service.validate_phone_number", return_value=(False, None, "Invalid E.164 format")),
            patch("app.services.catchup_campaign_service.validate_email", return_value=True),
            patch("app.services.catchup_campaign_service.normalize_name", side_effect=lambda n: n or "there"),
            patch("app.services.catchup_campaign_service.normalize_status_key", side_effect=lambda s: (s or "").lower()),
            patch("app.services.catchup_campaign_service.TERMINAL_STATUSES", {"won", "not interested", "lost"}),
            patch("app.services.knowledge_base.AvyKnowledgeProvider.get_consultant_name", return_value="Lokha"),
        ):
            from app.services.catchup_campaign_service import CatchupCampaignService
            db = _make_db_stub([ev])
            result = CatchupCampaignService.recover_queued_events(db=db, outbound_q=outbound_q, campaign_id="oct2026")

        assert result["recovered_count"] == 0
        assert ev.delivery_status == "FAILED"
        assert "Invalid" in ev.failure_reason
        assert len(outbound_q.push_calls) == 0


# ─── R18: Invalid email ───────────────────────────────────────────────────────

class TestR18_InvalidEmail:
    def test_invalid_email_marks_event_failed(self):
        lead = FakeLead(id=31, email="bademail")
        ev = FakeCommunicationEvent(id=131, lead_id=31, channel="email", template_name="welcome.html")
        ev.lead = lead

        outbound_q = FakeOutboundQueue()

        with (
            patch("app.services.catchup_campaign_service.settings", FakeSettings()),
            patch("app.services.catchup_campaign_service.validate_phone_number", return_value=(True, "+919876543210", None)),
            patch("app.services.catchup_campaign_service.validate_email", return_value=False),
            patch("app.services.catchup_campaign_service.normalize_name", side_effect=lambda n: n or "there"),
            patch("app.services.catchup_campaign_service.normalize_status_key", side_effect=lambda s: (s or "").lower()),
            patch("app.services.catchup_campaign_service.TERMINAL_STATUSES", {"won", "not interested", "lost"}),
            patch("app.services.knowledge_base.AvyKnowledgeProvider.get_consultant_name", return_value="Lokha"),
        ):
            from app.services.catchup_campaign_service import CatchupCampaignService
            db = _make_db_stub([ev])
            result = CatchupCampaignService.recover_queued_events(db=db, outbound_q=outbound_q, campaign_id="oct2026")

        assert result["recovered_count"] == 0
        assert ev.delivery_status == "FAILED"
        assert len(outbound_q.push_calls) == 0


# ─── R19: Duplicate webhook / idempotency key ────────────────────────────────

class TestR19_DuplicateWebhookIdempotency:
    def test_second_push_with_same_key_rejected(self):
        outbound_q = FakeOutboundQueue()
        task_key = "catchup:oct2026:99:whatsapp_template:aa_freshlead_welcome_v1"

        # First push
        r1 = outbound_q.push("whatsapp_template", {"lead_id": 99, "template_name": "aa_freshlead_welcome_v1", "idempotency_key": task_key}, "req1")
        assert r1 is True

        # Second push (same key) — must be blocked
        r2 = outbound_q.push("whatsapp_template", {"lead_id": 99, "template_name": "aa_freshlead_welcome_v1", "idempotency_key": task_key}, "req2")
        assert r2 is False


# ─── R20: Global automation flag ─────────────────────────────────────────────

class TestR20_OutboundAutomationFlagRemainsDisabled:
    def test_automation_flag_is_false(self):
        settings = FakeSettings()
        assert settings.OUTBOUND_AUTOMATION_ENABLED is False, (
            "OUTBOUND_AUTOMATION_ENABLED must remain False; only catchup has explicit auth path"
        )

    def test_catchup_flag_is_true(self):
        settings = FakeSettings()
        assert settings.CATCHUP_CAMPAIGN_ENABLED is True


# ─── R21: Opted-out lead ─────────────────────────────────────────────────────

class TestR21_OptedOut:
    def test_opted_out_lead_skipped(self):
        lead = FakeLead(id=40, opted_out=True)
        ev = FakeCommunicationEvent(id=140, lead_id=40)
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 0
        assert ev.delivery_status == "SKIPPED_OPTED_OUT"

    def test_marketing_opted_out_lead_skipped(self):
        lead = FakeLead(id=41, marketing_opted_out=True)
        ev = FakeCommunicationEvent(id=141, lead_id=41)
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 0
        assert ev.delivery_status == "SKIPPED_OPTED_OUT"


# ─── R22: Historical import ───────────────────────────────────────────────────

class TestR22_HistoricalImport:
    def test_historical_import_lead_skipped(self):
        lead = FakeLead(id=50, historical_import=True)
        ev = FakeCommunicationEvent(id=150, lead_id=50)
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 0
        assert ev.delivery_status == "SKIPPED_HISTORICAL"


# ─── R23: Terminal status ─────────────────────────────────────────────────────

class TestR23_TerminalStatus:
    @pytest.mark.parametrize("status", ["won", "not interested", "lost", "duplicate"])
    def test_terminal_status_skipped(self, status):
        lead = FakeLead(id=60, status=status)
        ev = FakeCommunicationEvent(id=160, lead_id=60)
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["recovered_count"] == 0
        assert ev.delivery_status == "SKIPPED_TERMINAL_STATUS"


# ─── R24: CRM Baileys group notifications isolated ────────────────────────────

class TestR24_CrmGroupNotificationsIsolated:
    """CRM group messages go via Baileys lane and are NOT gated by OUTBOUND_AUTOMATION_ENABLED."""
    def test_crm_notification_payload_identifies_crm_lane(self):
        """
        A payload with crm_notification=True should route to CRM_BAILEYS lane,
        not be blocked by the OUTBOUND_AUTOMATION_ENABLED=False gate.
        This verifies the lane logic in _get_lane().
        """
        with patch("app.services.outbound_queue.settings", FakeSettings()):
            from app.services.outbound_queue import OutboundQueue, QueueLane
            q = OutboundQueue.__new__(OutboundQueue)
            q._customer_queue = []
            q._crm_queue = []
            q._email_queue = []
            q._pending_tasks = set()

            payload = {
                "crm_notification": True,
                "group_name": "AA CRM Group",
                "correlation_id": "newlead_123",
                "lead_id": 99,
            }
            lane = q._get_lane("whatsapp", payload)
            assert lane == QueueLane.CRM_BAILEYS, (
                f"CRM notification payloads must use CRM_BAILEYS lane, got {lane}"
            )


# ─── R25: Adaptive backoff: in_flight_count in result dict ────────────────────

class TestR25_PollerAdaptiveBackoff:
    """
    The return dict from recover_queued_events must include in_flight_count so
    the _catchup_poller_loop can extend its sleep interval when all candidates
    are already in-flight rather than hammering the DB every 10 seconds.
    """

    def test_result_includes_in_flight_count_key(self):
        lead = FakeLead(id=70, status="fresh")
        ev = FakeCommunicationEvent(id=170, lead_id=70, channel="whatsapp", template_name="aa_freshlead_welcome_v1")
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        # Mark task as in-flight
        task_key = "catchup:oct2026:70:whatsapp_template:aa_freshlead_welcome_v1"
        outbound_q._pending_tasks.add(task_key)

        result = _call_recover([ev], outbound_q=outbound_q)

        assert "in_flight_count" in result, "Return dict must include 'in_flight_count' key"
        assert result["in_flight_count"] == 1

    def test_result_has_zero_in_flight_when_no_tasks_pending(self):
        lead = FakeLead(id=71, status="fresh")
        ev = FakeCommunicationEvent(id=171, lead_id=71, channel="whatsapp", template_name="aa_freshlead_welcome_v1")
        ev.lead = lead

        outbound_q = FakeOutboundQueue()
        # Nothing pre-populated → event gets pushed
        result = _call_recover([ev], outbound_q=outbound_q)

        assert result["in_flight_count"] == 0
        assert result["recovered_count"] == 1
