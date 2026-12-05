"""
test_pagination_reconcile.py
============================
Regression tests A–O for the keyset-paginated fresh-lead reconciliation.

These are *additive* — they do not replace any existing tests.
"""

from unittest.mock import patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.database import Base
from app.services.greeting_service import (
    reconcile_fresh_lead_outreach_state,
    count_fresh_lead_eligible,
    _fresh_lead_eligibility_filter,
)


# ── Fixtures ────────────────────────────────────────────────────────────────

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


def _make_fresh_lead(db, lead_id: int, phone: str = None, status: str = "Fresh",
                     opted_out: bool = False, historical_import: bool = False,
                     welcome_whatsapp_sent: bool = False, greeting_delivered_at=None,
                     marketing_opted_out: bool = False):
    """Helper to create a minimal fresh lead in the DB."""
    lead = models.Lead(
        id=lead_id,
        name=f"Lead {lead_id}",
        phone=phone or f"9198765{lead_id:05d}",
        status=status,
        opted_out=opted_out,
        marketing_opted_out=marketing_opted_out,
        historical_import=historical_import,
        welcome_whatsapp_sent=welcome_whatsapp_sent,
        greeting_delivered_at=greeting_delivered_at,
        provider_retry_blocked=False,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


# ── Tests ───────────────────────────────────────────────────────────────────

def test_a_first_page_has_more(in_memory_db):
    """A: 79 leads, batch=50 — first page processes leads 1–50 and reports has_more=True."""
    db = in_memory_db()
    try:
        for i in range(1, 80):
            _make_fresh_lead(db, i)
        result = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, start_after_id=0, dry_run=True)
        assert result["examined"] == 50
        assert result["has_more"] is True
        assert result["last_processed_id"] == 50
        assert result["start_after_id"] == 0
    finally:
        db.close()


def test_b_second_page_no_more(in_memory_db):
    """B: With cursor at 50, the second page processes leads 51–79 and has_more=False."""
    db = in_memory_db()
    try:
        for i in range(1, 80):
            _make_fresh_lead(db, i)
        result = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, start_after_id=50, dry_run=True)
        assert result["examined"] == 29
        assert result["has_more"] is False
        assert result["last_processed_id"] == 79
    finally:
        db.close()


def test_c_cursor_resets_after_full_cycle(in_memory_db):
    """C: When has_more=False the result signals cycle complete (cursor should reset to 0)."""
    db = in_memory_db()
    try:
        for i in range(1, 11):
            _make_fresh_lead(db, i)
        state = models.TeleCRMSyncState(
            id=1, initial_sync_completed=True, fresh_lead_reconcile_last_id=5
        )
        db.add(state)
        db.commit()
        result = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, start_after_id=5, dry_run=True)
        assert result["has_more"] is False
        assert result["examined"] == 5   # leads 6–10
        assert result["last_processed_id"] == 10
    finally:
        db.close()


def test_d_cursor_persists_in_db(in_memory_db):
    """D: After saving cursor to TeleCRMSyncState, a fresh DB session reads back the same value."""
    db = in_memory_db()
    try:
        state = models.TeleCRMSyncState(
            id=1, initial_sync_completed=True, fresh_lead_reconcile_last_id=42
        )
        db.add(state)
        db.commit()
        db.close()  # close first session to release any write lock

        # Open a brand-new session (simulates scheduler restart reading the cursor)
        db2 = in_memory_db()
        try:
            loaded = db2.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
            assert loaded is not None
            assert loaded.fresh_lead_reconcile_last_id == 42
        finally:
            db2.close()
    except Exception:
        db.close()
        raise


def test_e_has_more_boundary(in_memory_db):
    """E: has_more is True only when more leads exist beyond the current batch window."""
    db = in_memory_db()
    try:
        for i in range(1, 4):
            _make_fresh_lead(db, i)

        # Exactly fills batch — no more
        r = reconcile_fresh_lead_outreach_state(db=db, batch_size=3, start_after_id=0, dry_run=True)
        assert r["has_more"] is False
        assert r["examined"] == 3

        # One lead left over
        r2 = reconcile_fresh_lead_outreach_state(db=db, batch_size=2, start_after_id=0, dry_run=True)
        assert r2["has_more"] is True
        assert r2["examined"] == 2
        assert r2["last_processed_id"] == 2
    finally:
        db.close()


def test_f_no_duplicate_leads_across_pages(in_memory_db):
    """F: Page 1 and page 2 process strictly non-overlapping lead sets."""
    db = in_memory_db()
    try:
        for i in range(1, 11):
            _make_fresh_lead(db, i)
        r1 = reconcile_fresh_lead_outreach_state(db=db, batch_size=5, start_after_id=0, dry_run=True)
        r2 = reconcile_fresh_lead_outreach_state(
            db=db, batch_size=5, start_after_id=r1["last_processed_id"], dry_run=True
        )
        ids1 = {d["lead_id"] for d in r1["details"]}
        ids2 = {d["lead_id"] for d in r2["details"]}
        assert ids1.isdisjoint(ids2), "Pages must not overlap"
        assert ids1 | ids2 == set(range(1, 11)), "Pages must cover all leads"
    finally:
        db.close()


def test_g_canonical_count_matches_reconcile_examined(in_memory_db):
    """G: count_fresh_lead_eligible() returns the same total as reconcile examines across all pages."""
    db = in_memory_db()
    try:
        for i in range(1, 21):
            _make_fresh_lead(db, i)
        canonical = count_fresh_lead_eligible(db)
        r1 = reconcile_fresh_lead_outreach_state(db=db, batch_size=15, start_after_id=0, dry_run=True)
        r2 = reconcile_fresh_lead_outreach_state(
            db=db, batch_size=15, start_after_id=r1["last_processed_id"], dry_run=True
        )
        assert r1["examined"] + r2["examined"] == canonical
    finally:
        db.close()


def test_h_page_log_event_emitted(in_memory_db):
    """H: reconcile emits FRESH_GREETING_RECONCILE_PAGE log with run_id, start_after_id, has_more."""
    db = in_memory_db()
    try:
        _make_fresh_lead(db, 1)
        with patch("app.services.greeting_service.logger") as mock_log:
            reconcile_fresh_lead_outreach_state(db=db, batch_size=50, start_after_id=0, dry_run=True)
            all_info = [c.args[0] for c in mock_log.info.call_args_list if c.args]
            page_logs = [s for s in all_info if "FRESH_GREETING_RECONCILE_PAGE" in s]
            assert len(page_logs) >= 1
            log_line = page_logs[0]
            assert "run_id=" in log_line
            assert "start_after_id=0" in log_line
            assert "has_more=" in log_line
            assert "examined=" in log_line
    finally:
        db.close()


def test_i_summary_log_event_emitted(in_memory_db):
    """I: reconcile emits FRESH_GREETING_RECONCILE_SUMMARY with all 14 required fields."""
    required = [
        "run_id=", "start_after_id=", "last_processed_id=", "has_more=",
        "examined=", "eligible=", "already_delivered=", "waiting_webhook=",
        "active_task=", "cooldown=", "enqueued=", "retryable=",
        "skipped=", "remaining_unprocessed=",
    ]
    db = in_memory_db()
    try:
        _make_fresh_lead(db, 1)
        with patch("app.services.greeting_service.logger") as mock_log:
            reconcile_fresh_lead_outreach_state(db=db, batch_size=50, start_after_id=0, dry_run=True)
            all_info = [c.args[0] for c in mock_log.info.call_args_list if c.args]
            summary_logs = [s for s in all_info if "FRESH_GREETING_RECONCILE_SUMMARY" in s]
            assert len(summary_logs) >= 1
            log_line = summary_logs[0]
            for field in required:
                assert field in log_line, f"Missing required field {field!r} in SUMMARY log"
    finally:
        db.close()


def test_j_opted_out_leads_skipped(in_memory_db):
    """J: Leads with opted_out=True are skipped with opt_out count incremented."""
    db = in_memory_db()
    try:
        _make_fresh_lead(db, 1, opted_out=True)
        _make_fresh_lead(db, 2, opted_out=False)
        result = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, dry_run=True)
        assert result["opt_out"] == 1
        d = next(x for x in result["details"] if x["lead_id"] == 1)
        assert d["action"] == "opted_out_skipped"
    finally:
        db.close()


def test_k_invalid_phone_counted(in_memory_db):
    """K: Leads with non-dialable phone are counted in invalid_phone, and permanent provider failures in permanent_failure."""
    db = in_memory_db()
    try:
        _make_fresh_lead(db, 1, phone="000")
        _make_fresh_lead(db, 2, phone="919876543210")
        ev2 = models.CommunicationEvent(
            lead_id=2, channel="whatsapp", message_type="template",
            delivery_status="FAILED", provider_error_code=131026,
            provider_error_message="Permanent failure", priority=1,
        )
        db.add(ev2)
        db.commit()

        result = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, dry_run=True)
        assert result["invalid_phone"] >= 1
        assert result["permanent_failure"] >= 1
    finally:
        db.close()


def test_l_terminal_leads_skipped(in_memory_db):
    """L: Leads in terminal status are skipped with terminal count incremented."""
    db = in_memory_db()
    try:
        lead = models.Lead(
            id=1, name="Won Lead", phone="919876500001", status="won",
            opted_out=False, marketing_opted_out=False,
            historical_import=False, welcome_whatsapp_sent=False,
        )
        db.add(lead)
        db.commit()
        result = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, dry_run=True)
        assert result["terminal"] >= 1
        d = next(x for x in result["details"] if x["lead_id"] == 1)
        assert d["action"] == "terminal_skipped"
    finally:
        db.close()


def test_m_reconcile_does_not_call_meta_directly(in_memory_db):
    """M: reconcile only enqueues — it never calls Meta API directly."""
    db = in_memory_db()
    try:
        _make_fresh_lead(db, 1)
        with patch("app.services.greeting_service.enqueue_fresh_lead_greeting") as mock_enq:
            mock_enq.return_value = True
            with patch("httpx.AsyncClient") as mock_http:
                reconcile_fresh_lead_outreach_state(db=db, batch_size=50, start_after_id=0)
                mock_http.assert_not_called()
    finally:
        db.close()


def test_n_empty_table_returns_sane_defaults(in_memory_db):
    """N: When no eligible leads exist, reconcile returns examined=0, has_more=False."""
    db = in_memory_db()
    try:
        result = reconcile_fresh_lead_outreach_state(db=db, batch_size=50, start_after_id=0, dry_run=True)
        assert result["examined"] == 0
        assert result["has_more"] is False
        assert result["last_processed_id"] == 0
        assert result["enqueued"] == 0
    finally:
        db.close()


def test_o_single_lead_reconcile_bypasses_pagination(in_memory_db):
    """O: When lead_id is specified, exactly that lead is processed regardless of batch_size/cursor."""
    db = in_memory_db()
    try:
        for i in range(1, 6):
            _make_fresh_lead(db, i)
        result = reconcile_fresh_lead_outreach_state(
            db=db, batch_size=50, lead_id=3, start_after_id=0, dry_run=True
        )
        assert result["examined"] == 1
        assert result["details"][0]["lead_id"] == 3
    finally:
        db.close()
