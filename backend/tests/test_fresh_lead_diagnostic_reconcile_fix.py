"""
test_fresh_lead_diagnostic_reconcile_fix.py
============================================
Comprehensive test suite verifying fresh-lead diagnostic accounting and reconciliation fixes:
1.  test_pre_reconcile_queue_zero_does_not_produce_false_stall
2.  test_post_reconcile_queue_depth_correct
3.  test_eligible_count_based_on_unique_lead_ids_with_joins
4.  test_diagnostic_and_reconciliation_use_identical_eligibility_semantics
5.  test_classification_counters_sum_to_examined
6.  test_remaining_unprocessed_is_based_on_unique_eligible_leads
7.  test_pagination_progresses_from_cursor_0_to_50_and_beyond
8.  test_message_type_remains_canonical
9.  test_followups_not_created_before_confirmed_greeting_delivery
"""

from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.database import Base
from app.services.greeting_service import (
    GreetingDecision,
    audit_fresh_greeting_eligibility,
    count_fresh_lead_eligible,
    ensure_fresh_lead_greeting,
    reconcile_fresh_lead_outreach_state,
)
from app.services.outbound_queue import OutboundQueue, QueuePriority
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.followup_scheduler import FollowupScheduler


@pytest.fixture(scope="function")
def in_memory_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return TestingSession


def _create_test_lead(db, lead_id: int, phone: str = None, status: str = "Fresh Lead", **kwargs):
    phone = phone or f"91987654{lead_id:04d}"
    lead = models.Lead(
        id=lead_id,
        name=f"Candidate {lead_id}",
        phone=phone,
        status=status,
        opted_out=kwargs.get("opted_out", False),
        marketing_opted_out=kwargs.get("marketing_opted_out", False),
        historical_import=kwargs.get("historical_import", False),
        welcome_whatsapp_sent=kwargs.get("welcome_whatsapp_sent", False),
        greeting_delivered_at=kwargs.get("greeting_delivered_at", None),
        provider_retry_blocked=kwargs.get("provider_retry_blocked", False),
        next_retry_at=kwargs.get("next_retry_at", None),
        conversation_state=kwargs.get("conversation_state", "WAITING_FOR_REPLY"),
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


# ── Test 1 & 2: Pre-reconcile queue=0 followed by enqueue=24 does not produce false stall ──
def test_pre_reconcile_queue_zero_does_not_produce_false_stall(in_memory_db):
    """
    1. Pre-reconcile queue=0 followed by successful enqueue does NOT emit CUSTOMER_INTAKE_STALLED.
    2. Emits CUSTOMER_INTAKE_AUDIT_BEFORE_RECONCILE and CUSTOMER_INTAKE_AUDIT_AFTER_RECONCILE.
    3. Post-reconcile queue depth reflects newly enqueued tasks.
    """
    db = in_memory_db()
    try:
        # Create 5 fresh leads missing greeting
        for i in range(1, 6):
            _create_test_lead(db, i, status="Fresh Lead", welcome_whatsapp_sent=False)

        oq = OutboundQueue()
        scheduler = LeadSyncScheduler()

        with patch("app.services.lead_sync_scheduler.SessionLocal", in_memory_db), \
             patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
             patch("app.services.outbound_queue.get_outbound_queue", return_value=oq), \
             patch("app.services.greeting_service.get_outbound_queue", return_value=oq), \
             patch("app.services.lead_sync_scheduler.logger") as mock_log:

            result = scheduler.audit_customer_intake(db_audit=db)

            assert result is not None
            assert result["enqueued"] == 5
            assert oq.get_candidate_queue_depth() == 5

            all_logs = [call.args[0] for call in mock_log.info.call_args_list if call.args]
            all_warnings = [call.args[0] for call in mock_log.warning.call_args_list if call.args]

            # CUSTOMER_INTAKE_AUDIT_BEFORE_RECONCILE emitted
            before_logs = [m for m in all_logs if "CUSTOMER_INTAKE_AUDIT_BEFORE_RECONCILE" in m]
            assert len(before_logs) >= 1
            assert "queue_depth=0" in before_logs[0]

            # CUSTOMER_INTAKE_AUDIT_AFTER_RECONCILE emitted
            after_logs = [m for m in all_logs if "CUSTOMER_INTAKE_AUDIT_AFTER_RECONCILE" in m]
            assert len(after_logs) >= 1
            assert "queue_depth=5" in after_logs[0]
            assert "enqueued_this_cycle=5" in after_logs[0]

            # CUSTOMER_INTAKE_STALLED must NOT be emitted because auto-heal enqueued tasks
            stalled_logs = [m for m in all_warnings if "CUSTOMER_INTAKE_STALLED" in m]
            assert len(stalled_logs) == 0, f"False stall logged: {stalled_logs}"
    finally:
        db.close()


# ── Test 3: Count based on unique lead IDs when joins exist ───────────────────
def test_eligible_count_based_on_unique_lead_ids_with_joins(in_memory_db):
    """
    3. count_fresh_lead_eligible and audit_fresh_greeting_eligibility count
    strictly UNIQUE lead IDs even when multiple CommunicationEvents or other rows exist.
    """
    db = in_memory_db()
    try:
        lead = _create_test_lead(db, 100, status="Fresh Lead", welcome_whatsapp_sent=False)

        # Create multiple communication events for this same lead
        for i in range(5):
            ev = models.CommunicationEvent(
                lead_id=lead.id,
                channel="whatsapp",
                message_type="template",
                delivery_status="FAILED",
                provider_error_code=500,
                created_at=datetime.now(tz=timezone.utc),
                priority=1,
            )
            db.add(ev)
        db.commit()

        # Count must be exactly 1, not 5
        count = count_fresh_lead_eligible(db)
        assert count == 1

        audit = audit_fresh_greeting_eligibility(db)
        assert audit["unique_leads"] == 1
        assert audit["eligible"] == 1
        assert audit["missing"] == 1
    finally:
        db.close()


# ── Test 4: Diagnostic and reconciliation use identical eligibility semantics ─
def test_diagnostic_and_reconciliation_use_identical_eligibility_semantics(in_memory_db):
    """
    4. Diagnostic count and reconciliation candidate query use identical semantics.
    Emits FRESH_GREETING_ELIGIBILITY_AUDIT.
    """
    db = in_memory_db()
    try:
        # Create a mix of leads: 3 fresh, 1 historical (excluded), 1 opted out
        _create_test_lead(db, 201, status="Fresh Lead", welcome_whatsapp_sent=False)
        _create_test_lead(db, 202, status="New", welcome_whatsapp_sent=False)
        _create_test_lead(db, 203, status="fresh", welcome_whatsapp_sent=False)
        _create_test_lead(db, 204, status="Fresh Lead", historical_import=True)
        _create_test_lead(db, 205, status="Fresh Lead", opted_out=True)

        with patch("app.services.greeting_service.logger") as mock_log:
            audit = audit_fresh_greeting_eligibility(db)
            assert audit["source_population"] == 5
            assert audit["unique_leads"] == 5
            assert audit["duplicate_rows_removed"] == 0
            assert audit["eligible"] == 4  # 201, 202, 203, 205 (opt-out is evaluated during reconcile)
            assert audit["excluded"] == 1  # 204 historical is excluded

            audit_logs = [call.args[0] for call in mock_log.info.call_args_list if "FRESH_GREETING_ELIGIBILITY_AUDIT" in call.args[0]]
            assert len(audit_logs) >= 1
            assert "eligible=4" in audit_logs[0]
            assert "source_population=5" in audit_logs[0]

            # Reconcile should evaluate the exact same 4 eligible leads
            res = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, dry_run=True)
            assert res["examined"] == 4
    finally:
        db.close()


# ── Test 5: Classification counters sum to examined exactly ───────────────────
def test_classification_counters_sum_to_examined(in_memory_db):
    """
    5. Examined=N classification counters always sum to exactly N.
    Categories: enqueue, already_delivered, waiting_webhook, active_task, cooldown,
                permanent_failure, terminal, opt_out, invalid_phone, retryable_failure, skipped.
    enqueued <= examined.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)

        # 1. Fresh lead to enqueue
        _create_test_lead(db, 301, phone="919876543001", status="Fresh Lead", welcome_whatsapp_sent=False)

        # 2. Already delivered lead
        _create_test_lead(db, 302, phone="919876543002", status="Fresh Lead", welcome_whatsapp_sent=True, greeting_delivered_at=now_utc)
        ev_deliv = models.CommunicationEvent(lead_id=302, channel="whatsapp", message_type="template", delivery_status="DELIVERED", priority=1)
        db.add(ev_deliv)

        # 3. Sent awaiting webhook
        _create_test_lead(db, 303, phone="919876543003", status="Fresh Lead", welcome_whatsapp_sent=False)
        ev_sent = models.CommunicationEvent(lead_id=303, channel="whatsapp", message_type="template", delivery_status="SENT", priority=1)
        db.add(ev_sent)

        # 4. Active queued task
        _create_test_lead(db, 304, phone="919876543004", status="Fresh Lead", welcome_whatsapp_sent=False)
        ev_queued = models.CommunicationEvent(lead_id=304, channel="whatsapp", message_type="template", delivery_status="QUEUED", priority=1)
        db.add(ev_queued)

        # 5. Cooldown 131049
        _create_test_lead(db, 305, phone="919876543005", status="Fresh Lead", welcome_whatsapp_sent=False, provider_retry_blocked=True, next_retry_at=now_utc + timedelta(hours=1))
        ev_cool = models.CommunicationEvent(lead_id=305, channel="whatsapp", message_type="template", delivery_status="FAILED", provider_error_code=131049, priority=1)
        db.add(ev_cool)

        # 6. Permanent failure (131026)
        _create_test_lead(db, 306, phone="919876543006", status="Fresh Lead", welcome_whatsapp_sent=False)
        ev_perm = models.CommunicationEvent(lead_id=306, channel="whatsapp", message_type="template", delivery_status="FAILED", provider_error_code=131026, provider_error_message="User opted out", priority=1)
        db.add(ev_perm)

        # 7. Terminal lead status
        _create_test_lead(db, 307, phone="919876543007", status="won", welcome_whatsapp_sent=False)

        # 8. Opt-out lead
        _create_test_lead(db, 308, phone="919876543008", status="Fresh Lead", opted_out=True, welcome_whatsapp_sent=False)

        # 9. Invalid phone lead
        _create_test_lead(db, 309, phone="000", status="Fresh Lead", welcome_whatsapp_sent=False)

        # 10. Retryable failure (e.g. 500 transient)
        _create_test_lead(db, 310, phone="919876543010", status="Fresh Lead", welcome_whatsapp_sent=False)
        ev_retry = models.CommunicationEvent(lead_id=310, channel="whatsapp", message_type="template", delivery_status="FAILED", provider_error_code=500, provider_error_message="Temporary server error", priority=1)
        db.add(ev_retry)

        db.commit()

        oq = OutboundQueue()
        with patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
             patch("app.services.greeting_service.get_outbound_queue", return_value=oq):
            res = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, dry_run=False)

        assert res["examined"] == 10

        # Exact Mutually Exclusive Partition Check
        partition_sum = (
            res["enqueue"]
            + res["already_delivered"]
            + res["waiting_webhook"]
            + res["active_task"]
            + res["cooldown"]
            + res["permanent_failure"]
            + res["terminal"]
            + res["opt_out"]
            + res["invalid_phone"]
            + res["retryable_failure"]
            + res["skipped"]
        )
        assert partition_sum == res["examined"], f"Sum {partition_sum} != {res['examined']}"
        assert res["enqueue"] == 1
        assert res["already_delivered"] == 1
        assert res["waiting_webhook"] == 1
        assert res["active_task"] == 1
        assert res["cooldown"] == 1
        assert res["permanent_failure"] == 1
        assert res["terminal"] == 1
        assert res["opt_out"] == 1
        assert res["invalid_phone"] == 1
        assert res["retryable_failure"] == 1
        assert res["skipped"] == 0

        # Enqueued count must be 2 (1 fresh + 1 retry) and <= examined
        assert res["enqueued"] == 2
        assert res["enqueued"] <= res["examined"]
        # Active queue task was NOT counted again in enqueued
        assert res["active_task"] == 1
    finally:
        db.close()


# ── Test 6: remaining_unprocessed is based on unique eligible leads ───────────
def test_remaining_unprocessed_is_based_on_unique_eligible_leads(in_memory_db):
    """
    6. remaining_unprocessed refers strictly to eligible unique leads not yet
    evaluated in the current pagination cycle.
    FRESH_GREETING_RECONCILE_PAGE logs eligible_population and remaining_unprocessed.
    """
    db = in_memory_db()
    try:
        # Create 15 eligible fresh leads
        for i in range(1, 16):
            _create_test_lead(db, i, status="Fresh Lead", welcome_whatsapp_sent=False)

        with patch("app.services.greeting_service.logger") as mock_log:
            # Batch size = 5, page 1: examined=5, remaining=10
            res = reconcile_fresh_lead_outreach_state(db=db, batch_size=5, start_after_id=0, dry_run=True)
            assert res["examined"] == 5
            assert res["last_processed_id"] == 5
            assert res["has_more"] is True
            assert res["remaining_unprocessed"] == 10

            page_logs = [call.args[0] for call in mock_log.info.call_args_list if "FRESH_GREETING_RECONCILE_PAGE" in call.args[0]]
            assert len(page_logs) >= 1
            log_line = page_logs[0]
            assert "eligible_population=15" in log_line
            assert "remaining_unprocessed=10" in log_line
            assert "examined=5" in log_line
            assert "start_after_id=0" in log_line
    finally:
        db.close()


# ── Test 7: Pagination still progresses from cursor 0 to 50 and beyond ────────
def test_pagination_progresses_from_cursor_0_to_50_and_beyond(in_memory_db):
    """
    7. Pagination correctly traverses batches sequentially and resets cursor on cycle completion.
    """
    db = in_memory_db()
    try:
        sync_state = models.TeleCRMSyncState(id=1, fresh_lead_reconcile_last_id=0)
        db.add(sync_state)
        # Create 70 leads
        for i in range(1, 71):
            _create_test_lead(db, i, status="Fresh Lead", welcome_whatsapp_sent=False)
        db.commit()

        oq = OutboundQueue()
        scheduler = LeadSyncScheduler()

        with patch("app.services.lead_sync_scheduler.SessionLocal", in_memory_db), \
             patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
             patch("app.services.outbound_queue.get_outbound_queue", return_value=oq):

            # Cycle 1: batch 1-50
            r1 = scheduler.audit_customer_intake(db_audit=db)
            assert r1["examined"] == 50
            assert r1["last_processed_id"] == 50
            assert r1["has_more"] is True

            db.refresh(sync_state)
            assert sync_state.fresh_lead_reconcile_last_id == 50

            # Drain queue to simulate next sync cycle
            oq._customer_queue.clear()

            # Cycle 2: batch 51-70
            r2 = scheduler.audit_customer_intake(db_audit=db)
            assert r2["examined"] == 20
            assert r2["last_processed_id"] == 70
            assert r2["has_more"] is False

            # Reset cursor after full pass
            db.refresh(sync_state)
            assert sync_state.fresh_lead_reconcile_last_id == 0
    finally:
        db.close()


# ── Test 8: Message type remains canonical ────────────────────────────────────
def test_message_type_remains_canonical(in_memory_db):
    """
    8. Fresh greetings enqueued by reconciliation have message_type="template".
    """
    db = in_memory_db()
    try:
        _create_test_lead(db, 401, status="Fresh Lead", welcome_whatsapp_sent=False)
        oq = OutboundQueue()

        with patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
             patch("app.services.greeting_service.get_outbound_queue", return_value=oq):
            res = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, dry_run=False)
            assert res["enqueued"] == 1

        assert len(oq._customer_queue) == 1
        payload = oq._customer_queue[0][3]
        assert payload.get("message_type") == "template"
        assert payload.get("welcome_whatsapp") is True
    finally:
        db.close()


# ── Test 9: Followups are NOT created before confirmed greeting delivery ──────
def test_followups_not_created_before_confirmed_greeting_delivery(in_memory_db):
    """
    9. Initial follow-ups (INITIAL_5M, INITIAL_30M, INITIAL_1H, INITIAL_6H)
    are strictly anchored to CONFIRMED greeting delivery (greeting_delivered_at).
    They are NOT created when greeting is merely enqueued or examined.
    """
    db = in_memory_db()
    try:
        # Create fresh lead without greeting delivery
        lead = _create_test_lead(db, 501, status="Fresh Lead", welcome_whatsapp_sent=False, greeting_delivered_at=None)

        oq = OutboundQueue()
        with patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
             patch("app.services.greeting_service.get_outbound_queue", return_value=oq):
            res = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, dry_run=False)
            assert res["enqueued"] == 1

        # Verify NO followup schedules exist for this lead
        schedules = db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead.id).all()
        assert len(schedules) == 0, f"Followup schedules created prematurely: {schedules}"

        # Now simulate Meta confirmed delivery webhook
        now_utc = datetime.now(tz=timezone.utc)
        lead.greeting_delivered_at = now_utc
        lead.welcome_whatsapp_sent = True
        db.commit()

        count = FollowupScheduler.schedule_initial_followups(
            db=db,
            lead_id=lead.id,
            greeting_sent_at=lead.greeting_delivered_at,
            request_id="meta_webhook_deliv_501",
        )
        assert count == 4

        # Verify 4 initial schedules exist now
        post_schedules = db.query(models.LeadFollowupSchedule).filter_by(lead_id=lead.id).all()
        assert len(post_schedules) == 4
        types = {s.followup_type for s in post_schedules}
        assert types == {"INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"}
    finally:
        db.close()
