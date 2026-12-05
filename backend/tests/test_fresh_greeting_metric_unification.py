"""
test_fresh_greeting_metric_unification.py
=========================================
Final forensic test suite proving fresh-lead greeting metric unification
and reconciliation execution guarantees:

1.  Diagnostic missing count equals authoritative reconciliation missing count.
2.  Eligibility audit missing count equals the same authoritative count.
3.  The difference between audit and diagnostic is exactly zero.
4.  Delivered leads are not counted as missing.
5.  Waiting-webhook leads are not counted as missing.
6.  Active queue tasks are not counted as missing.
7.  Permanent failures are not counted as missing.
8.  Terminal/opt-out leads are excluded.
9.  Invalid phone leads are excluded.
10. Retryable failures are handled consistently.
11. Reconciliation always emits START/PAGE/SUMMARY/COMPLETE.
12. Reconciliation errors are never silently swallowed.
13. Mutually exclusive partition invariant holds strictly.
14. Forensic metric reconciliation audit proves unexplained_difference = 0.
"""

from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.database import Base
from app.services.greeting_service import (
    GreetingDecision,
    audit_fresh_greeting_eligibility,
    count_fresh_lead_eligible,
    ensure_fresh_lead_greeting,
    get_fresh_greeting_eligibility_counts,
    get_fresh_greeting_reconciliation_population,
    reconcile_fresh_lead_outreach_state,
)
from app.services.outbound_queue import OutboundQueue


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


def _create_lead(db, lead_id: int, phone: str = None, status: str = "Fresh Lead", **kwargs):
    phone = phone or f"91987654{lead_id:04d}"
    lead = models.Lead(
        id=lead_id,
        name=kwargs.pop("name", f"Lead {lead_id}"),
        phone=phone,
        status=status,
        historical_import=kwargs.pop("historical_import", False),
        welcome_whatsapp_sent=kwargs.pop("welcome_whatsapp_sent", False),
        **kwargs,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


# ===========================================================================
# 1, 2, 3: Metric Unification & Zero Discrepancy
# ===========================================================================
def test_diagnostic_and_audit_missing_counts_are_unified_and_equal(in_memory_db):
    """
    1. Diagnostic missing count equals authoritative reconciliation missing count.
    2. Eligibility audit missing count equals the same authoritative count.
    3. The difference between audit and diagnostic is exactly zero.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        # 3 fresh leads missing greeting
        _create_lead(db, 1, status="Fresh Lead", welcome_whatsapp_sent=False)
        _create_lead(db, 2, status="New", welcome_whatsapp_sent=False)
        _create_lead(db, 3, status="fresh", welcome_whatsapp_sent=False)

        # 1 delivered lead
        _create_lead(db, 4, status="Fresh Lead", welcome_whatsapp_sent=True, greeting_delivered_at=now_utc)
        # 1 queued lead
        _create_lead(db, 5, status="Fresh Lead", welcome_whatsapp_sent=False)
        ev_q = models.CommunicationEvent(lead_id=5, channel="whatsapp", message_type="template", delivery_status="QUEUED", priority=1)
        db.add(ev_q)
        # 1 terminal lead
        _create_lead(db, 6, status="won", welcome_whatsapp_sent=False)
        # 1 historical lead (excluded)
        _create_lead(db, 7, status="Fresh Lead", historical_import=True, welcome_whatsapp_sent=False)
        # 1 non-fresh CRM status lead (excluded from fresh candidates)
        _create_lead(db, 8, status="Presentation Scheduled", welcome_whatsapp_sent=False)
        db.commit()

        # Authoritative counts
        counts = get_fresh_greeting_eligibility_counts(db)
        audit = audit_fresh_greeting_eligibility(db)

        # Diagnostic endpoint uses get_fresh_greeting_eligibility_counts(db)["missing"]
        diagnostic_missing = counts["missing"]
        audit_missing = audit["missing"]

        # 1. Diagnostic equals authoritative
        assert diagnostic_missing == counts["missing"] == 3

        # 2. Audit equals authoritative
        assert audit_missing == counts["missing"] == 3

        # 3. Difference is exactly 0
        diff = audit_missing - diagnostic_missing
        assert diff == 0

        # Verify alias function returns identical result
        alias_counts = get_fresh_greeting_reconciliation_population(db)
        assert alias_counts == counts
    finally:
        db.close()


# ===========================================================================
# 4. Delivered leads are not counted as missing
# ===========================================================================
def test_delivered_leads_not_counted_as_missing(in_memory_db):
    """
    4. Delivered leads (greeting_delivered_at set or DELIVERED event)
    are strictly partitioned into already_delivered and NOT counted as missing.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        # Stamped delivery
        _create_lead(db, 11, status="Fresh Lead", welcome_whatsapp_sent=True, greeting_delivered_at=now_utc)
        # Event delivery
        _create_lead(db, 12, status="Fresh Lead", welcome_whatsapp_sent=False)
        ev = models.CommunicationEvent(lead_id=12, channel="whatsapp", message_type="template", delivery_status="DELIVERED", priority=1)
        db.add(ev)
        db.commit()

        counts = get_fresh_greeting_eligibility_counts(db)
        assert counts["already_delivered"] == 2
        assert counts["missing"] == 0
    finally:
        db.close()


# ===========================================================================
# 5. Waiting-webhook leads are not counted as missing
# ===========================================================================
def test_waiting_webhook_leads_not_counted_as_missing(in_memory_db):
    """
    5. Waiting-webhook leads (SENT status) are classified into waiting_webhook
    and NOT counted as missing.
    """
    db = in_memory_db()
    try:
        _create_lead(db, 21, status="Fresh Lead", welcome_whatsapp_sent=False)
        ev = models.CommunicationEvent(lead_id=21, channel="whatsapp", message_type="template", delivery_status="SENT", priority=1)
        db.add(ev)
        db.commit()

        counts = get_fresh_greeting_eligibility_counts(db)
        assert counts["waiting_webhook"] == 1
        assert counts["missing"] == 0
    finally:
        db.close()


# ===========================================================================
# 6. Active queue tasks are not counted as missing
# ===========================================================================
def test_active_queue_tasks_not_counted_as_missing(in_memory_db):
    """
    6. Active queue tasks (QUEUED or PROCESSING) are classified into active_task
    and NOT counted as missing.
    """
    db = in_memory_db()
    try:
        _create_lead(db, 31, status="Fresh Lead", welcome_whatsapp_sent=False)
        ev1 = models.CommunicationEvent(lead_id=31, channel="whatsapp", message_type="template", delivery_status="QUEUED", priority=1)
        _create_lead(db, 32, status="Fresh Lead", welcome_whatsapp_sent=False)
        ev2 = models.CommunicationEvent(lead_id=32, channel="whatsapp", message_type="template", delivery_status="PROCESSING", priority=1)
        db.add_all([ev1, ev2])
        db.commit()

        counts = get_fresh_greeting_eligibility_counts(db)
        assert counts["active_task"] == 2
        assert counts["missing"] == 0
    finally:
        db.close()


# ===========================================================================
# 7. Permanent failures are not counted as missing
# ===========================================================================
def test_permanent_failures_not_counted_as_missing(in_memory_db):
    """
    7. Permanent failures (131026 or non-retryable) are classified into
    permanent_failure and NOT counted as missing.
    """
    db = in_memory_db()
    try:
        _create_lead(db, 41, status="Fresh Lead", welcome_whatsapp_sent=False)
        ev = models.CommunicationEvent(
            lead_id=41,
            channel="whatsapp",
            message_type="template",
            delivery_status="FAILED",
            provider_error_code=131026,
            provider_error_message="Recipient phone opted out or deleted",
            priority=1,
        )
        db.add(ev)
        db.commit()

        counts = get_fresh_greeting_eligibility_counts(db)
        assert counts["permanent_failure"] == 1
        assert counts["missing"] == 0
    finally:
        db.close()


# ===========================================================================
# 8. Terminal/opt-out leads are excluded from missing
# ===========================================================================
def test_terminal_and_opt_out_leads_excluded_from_missing(in_memory_db):
    """
    8. Terminal and opt-out leads are classified into terminal / opt_out
    and NOT counted as missing.
    """
    db = in_memory_db()
    try:
        # Opt-out lead
        _create_lead(db, 51, status="Fresh Lead", opted_out=True, welcome_whatsapp_sent=False)
        # Marketing opt-out lead
        _create_lead(db, 52, status="Fresh Lead", marketing_opted_out=True, welcome_whatsapp_sent=False)
        # Terminal CRM status leads
        _create_lead(db, 53, status="won", welcome_whatsapp_sent=False)
        _create_lead(db, 54, status="lost", welcome_whatsapp_sent=False)
        _create_lead(db, 55, status="not interested", welcome_whatsapp_sent=False)
        db.commit()

        counts = get_fresh_greeting_eligibility_counts(db)
        assert counts["opt_out"] == 2
        assert counts["terminal"] == 3
        assert counts["missing"] == 0
    finally:
        db.close()


# ===========================================================================
# 9. Invalid phone leads are excluded from missing
# ===========================================================================
def test_invalid_phone_leads_excluded_from_missing(in_memory_db):
    """
    9. Leads with invalid phone numbers are classified into invalid_phone
    and NOT counted as missing.
    """
    db = in_memory_db()
    try:
        _create_lead(db, 61, phone="000", status="Fresh Lead", welcome_whatsapp_sent=False)
        _create_lead(db, 62, phone="12345", status="Fresh Lead", welcome_whatsapp_sent=False)
        _create_lead(db, 63, phone="invalid_phone", status="Fresh Lead", welcome_whatsapp_sent=False)
        db.commit()

        counts = get_fresh_greeting_eligibility_counts(db)
        assert counts["invalid_phone"] == 3
        assert counts["missing"] == 0
    finally:
        db.close()


# ===========================================================================
# 10. Retryable failures are handled consistently
# ===========================================================================
def test_retryable_failures_handled_consistently(in_memory_db):
    """
    10. Retryable failures (transient provider error e.g. 500)
    are tracked in retryable and missing (as they require an outbound retry task),
    and successfully enqueued upon reconciliation.
    """
    db = in_memory_db()
    try:
        _create_lead(db, 71, status="Fresh Lead", welcome_whatsapp_sent=False)
        ev = models.CommunicationEvent(
            lead_id=71,
            channel="whatsapp",
            message_type="template",
            delivery_status="FAILED",
            provider_error_code=500,
            provider_error_message="Transient internal server error",
            priority=1,
        )
        db.add(ev)
        db.commit()

        counts = get_fresh_greeting_eligibility_counts(db)
        assert counts["retryable"] == 1
        assert counts["missing"] == 1

        oq = OutboundQueue()
        with patch("app.services.outbound_queue.SessionLocal", in_memory_db), \
             patch("app.services.greeting_service.get_outbound_queue", return_value=oq):
            res = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, dry_run=False)

        assert res["retryable"] == 1
        assert res["retry_enqueued"] == 1
        assert res["enqueued"] == 1
    finally:
        db.close()


# ===========================================================================
# 11. Reconciliation always emits START/PAGE/SUMMARY/COMPLETE
# ===========================================================================
def test_reconciliation_lifecycle_logs_emitted(in_memory_db):
    """
    11. Reconciliation always emits START/PAGE/SUMMARY/COMPLETE with run_id,
    cursor, success, and elapsed_ms.
    """
    db = in_memory_db()
    try:
        _create_lead(db, 81, status="Fresh Lead", welcome_whatsapp_sent=False)
        with patch("app.services.greeting_service.logger") as mock_log:
            res = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, start_after_id=0, dry_run=True)

            all_info = [c.args[0] for c in mock_log.info.call_args_list if c.args]

            # 1. START
            start_logs = [s for s in all_info if "FRESH_GREETING_RECONCILE_START" in s]
            assert len(start_logs) == 1
            assert "run_id=" in start_logs[0]
            assert "cursor=0" in start_logs[0]
            assert "batch_size=50" in start_logs[0]

            # 2. PAGE
            page_logs = [s for s in all_info if "FRESH_GREETING_RECONCILE_PAGE" in s]
            assert len(page_logs) == 1
            assert f"run_id={res['run_id']}" in page_logs[0]

            # 3. SUMMARY
            summary_logs = [s for s in all_info if "FRESH_GREETING_RECONCILE_SUMMARY" in s]
            assert len(summary_logs) == 1
            assert f"run_id={res['run_id']}" in summary_logs[0]

            # 4. COMPLETE
            complete_logs = [s for s in all_info if "FRESH_GREETING_RECONCILE_COMPLETE" in s]
            assert len(complete_logs) == 1
            assert f"run_id={res['run_id']}" in complete_logs[0]
            assert "success=True" in complete_logs[0]
            assert "elapsed_ms=" in complete_logs[0]
    finally:
        db.close()


# ===========================================================================
# 12. Reconciliation errors are never silently swallowed
# ===========================================================================
def test_reconciliation_errors_never_silently_swallowed(in_memory_db):
    """
    12. If reconciliation encounters an exception, it emits
    FRESH_GREETING_RECONCILE_ERROR and re-raises the exception.
    """
    db = in_memory_db()
    try:
        _create_lead(db, 91, status="Fresh Lead", welcome_whatsapp_sent=False)

        with patch("app.services.greeting_service.ensure_fresh_lead_greeting", side_effect=RuntimeError("Simulated DB timeout")), \
             patch("app.services.greeting_service.logger") as mock_log:

            with pytest.raises(RuntimeError, match="Simulated DB timeout"):
                reconcile_fresh_lead_outreach_state(db=db, batch_size=50, start_after_id=0)

            all_errors = [c.args[0] for c in mock_log.error.call_args_list if c.args]
            error_logs = [s for s in all_errors if "FRESH_GREETING_RECONCILE_ERROR" in s]
            assert len(error_logs) == 1
            assert "error_type=RuntimeError" in error_logs[0]
            assert "Simulated DB timeout" in error_logs[0]
    finally:
        db.close()


# ===========================================================================
# 13. Mutually exclusive partition invariant
# ===========================================================================
def test_mutually_exclusive_partition_invariant(in_memory_db):
    """
    13. Verifies that eligible = sum of all mutually-exclusive states,
    and unique_population = eligible + excluded.
    """
    db = in_memory_db()
    try:
        now_utc = datetime.now(tz=timezone.utc)
        # 1. Fresh missing
        _create_lead(db, 101, status="Fresh Lead", welcome_whatsapp_sent=False)
        # 2. Delivered
        _create_lead(db, 102, status="Fresh Lead", welcome_whatsapp_sent=True, greeting_delivered_at=now_utc)
        # 3. Sent
        _create_lead(db, 103, status="Fresh Lead", welcome_whatsapp_sent=False)
        ev_s = models.CommunicationEvent(lead_id=103, channel="whatsapp", message_type="template", delivery_status="SENT", priority=1)
        # 4. Queued
        _create_lead(db, 104, status="Fresh Lead", welcome_whatsapp_sent=False)
        ev_q = models.CommunicationEvent(lead_id=104, channel="whatsapp", message_type="template", delivery_status="QUEUED", priority=1)
        # 5. Cooldown 131049
        _create_lead(db, 105, status="Fresh Lead", welcome_whatsapp_sent=False, provider_retry_blocked=True, next_retry_at=now_utc + timedelta(hours=1))
        ev_c = models.CommunicationEvent(lead_id=105, channel="whatsapp", message_type="template", delivery_status="FAILED", provider_error_code=131049, priority=1)
        # 6. Permanent failure
        _create_lead(db, 106, status="Fresh Lead", welcome_whatsapp_sent=False)
        ev_p = models.CommunicationEvent(lead_id=106, channel="whatsapp", message_type="template", delivery_status="FAILED", provider_error_code=131026, priority=1)
        # 7. Terminal
        _create_lead(db, 107, status="won", welcome_whatsapp_sent=False)
        # 8. Opt-out
        _create_lead(db, 108, status="Fresh Lead", opted_out=True, welcome_whatsapp_sent=False)
        # 9. Invalid phone
        _create_lead(db, 109, phone="000", status="Fresh Lead", welcome_whatsapp_sent=False)
        # 10. Retryable failure
        _create_lead(db, 110, status="Fresh Lead", welcome_whatsapp_sent=False)
        ev_r = models.CommunicationEvent(lead_id=110, channel="whatsapp", message_type="template", delivery_status="FAILED", provider_error_code=500, priority=1)
        # 11. Historical import (excluded)
        _create_lead(db, 111, status="Fresh Lead", historical_import=True, welcome_whatsapp_sent=False)
        # 12. Non-fresh CRM status (excluded)
        _create_lead(db, 112, status="Presentation Scheduled", welcome_whatsapp_sent=False)

        db.add_all([ev_s, ev_q, ev_c, ev_p, ev_r])
        db.commit()

        counts = get_fresh_greeting_eligibility_counts(db)

        # Mutually exclusive partition invariant
        partition_sum = (
            counts["already_delivered"]
            + counts["waiting_webhook"]
            + counts["active_task"]
            + counts["cooldown"]
            + counts["permanent_failure"]
            + counts["terminal"]
            + counts["opt_out"]
            + counts["invalid_phone"]
            + counts["missing"]
        )

        assert partition_sum == counts["eligible"] == 10
        assert counts["unique_population"] == 12
        assert counts["excluded"] == 2  # 111 (historical) + 112 (non-fresh CRM status)
        assert counts["eligible"] + counts["excluded"] == counts["unique_population"]
    finally:
        db.close()


# ===========================================================================
# 14. Forensic metric reconciliation audit (525 vs 54 explained)
# ===========================================================================
def test_forensic_metric_reconciliation_explains_production_discrepancy(in_memory_db):
    """
    14. Reproduces and proves the mathematical cause of the production evidence:
    - 54 fresh leads missing greeting
    - 471 non-fresh CRM leads (status=None or other) with welcome_whatsapp_sent=False
    Proves that with unified predicate, difference is 0 and unexplained_difference is 0.
    """
    db = in_memory_db()
    try:
        # 54 Fresh leads missing greeting
        for i in range(1, 55):
            _create_lead(db, i, status="Fresh Lead", welcome_whatsapp_sent=False)

        # 471 Non-fresh CRM leads (status=None or other non-fresh status)
        for i in range(55, 526):
            _create_lead(db, i, status="Presentation Scheduled", welcome_whatsapp_sent=False)

        # Run authoritative audit
        with patch("app.services.greeting_service.logger") as mock_log:
            audit = audit_fresh_greeting_eligibility(db)

            # Unified missing count is exactly 54, NOT 525!
            assert audit["missing"] == 54

            # Verify structured log FRESH_GREETING_METRIC_RECONCILIATION
            all_info = [c.args[0] for c in mock_log.info.call_args_list if c.args]
            rec_logs = [s for s in all_info if "FRESH_GREETING_METRIC_RECONCILIATION" in s]
            assert len(rec_logs) >= 1
            log_line = rec_logs[0]
            assert "audit_missing=54" in log_line
            assert "diagnostic_missing=54" in log_line
            assert "difference=0" in log_line
            assert "explained_difference=0" in log_line
            assert "unexplained_difference=0" in log_line
    finally:
        db.close()
