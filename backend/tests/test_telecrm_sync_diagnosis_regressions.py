"""
Regression tests for TeleCRM pagination, newest-first discovery, timestamp
normalization, overlap windows, checkpoint safety, continuation across restarts,
duplicate/loop protection, and outbound safety during sync.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.config import settings
from app.database import Base
from app.services.lead_sync_scheduler import LeadSyncScheduler, _decode_scan_cursor
from app.services.telecrm_service import (
    EFFECTIVE_MAX_PAGE_SIZE,
    TeleCRMSyncService,
    parse_telecrm_timestamp,
)


def _make_raw_lead(
    lead_id: str,
    created_on,
    *,
    modified_on=None,
    status: str = "Fresh Lead",
    name: str = "Test Lead",
) -> dict:
    fields = {
        "name": name,
        "phone": "919876543210",
        "email": f"{lead_id}@example.com",
        "source": "Facebook Lead Ads",
        "created_on": created_on,
    }
    if modified_on is not None:
        fields["modified_on"] = modified_on
    return {
        "id": lead_id,
        "status": status,
        "fields": fields,
    }


def _make_sqlite_session(*, initial_sync_completed: bool = True, seed_lead: bool = True):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = Session()
    db.add(
        models.TeleCRMSyncState(
            id=1,
            initial_sync_completed=initial_sync_completed,
            lock_state="LIVE_MODE" if initial_sync_completed else "INITIAL_IMPORT_LOCK",
        )
    )
    if seed_lead:
        db.add(
            models.Lead(
                lead_id="seed_existing",
                name="Seed",
                phone="919000000001",
                status="Fresh Lead",
            )
        )
    db.commit()
    db.close()
    return Session


# ── 1. New lead & old lead classification (creation timestamp strictly) ──────

@pytest.mark.asyncio
async def test_new_lead_accepted_and_old_lead_skipped():
    svc = TeleCRMSyncService()
    svc.page_size = 50  # Must still be clamped to effective max (10)
    now = datetime.now(tz=timezone.utc)
    since = now - timedelta(minutes=10)

    new_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    old_ms = int((now - timedelta(minutes=30)).timestamp() * 1000)

    payload = {
        "data": [
            _make_raw_lead("lead_new", new_ms),
            _make_raw_lead("lead_old", old_ms, modified_on=new_ms),
            {"id": "lead_missing_ts", "status": "Fresh Lead", "fields": {"name": "No TS"}},
        ],
        "total_count": 3,
        "skip": 0,
        "limit": 10,
    }
    with patch.object(svc, "_post", new_callable=AsyncMock, return_value=payload) as mock_post:
        leads = await svc.get_recent_leads(since_timestamp=since, page=1, limit=50)

    assert [l.lead_id for l in leads] == ["lead_new"]
    call_kwargs = mock_post.call_args
    assert call_kwargs.args[0] == {"fields": {}}
    assert call_kwargs.kwargs["params"] == {"skip": 0, "limit": EFFECTIVE_MAX_PAGE_SIZE}


# ── 2. Query pagination with effective batch size 10 & actual count advance ──

@pytest.mark.asyncio
async def test_query_pagination_effective_batch_size_10_and_actual_count_advance():
    """
    TeleCRM caps responses at 10 records even when limit=50 is configured.
    Pagination must send skip/limit in query params (limit clamped to 10) and
    advance skip using actual returned record counts (even for short pages).
    """
    svc = TeleCRMSyncService()
    svc.page_size = 50
    now = datetime.now(tz=timezone.utc)
    recent_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    old_ms = int((now - timedelta(days=30)).timestamp() * 1000)

    # Page 0 returns 10 recent leads, page 1 (skip=10) returns a short page of 6
    # recent leads, page 2 (skip=16) returns an old lead reaching the boundary.
    dataset = [_make_raw_lead(f"recent_{i}", recent_ms) for i in range(16)]
    dataset.extend([_make_raw_lead(f"old_{i}", old_ms) for i in range(5)])
    calls = []

    async def fake_post(body, retry_count=0, params=None):
        calls.append({"body": body, "params": params})
        skip = (params or {})["skip"]
        if skip == 10:
            chunk = dataset[10:16]  # Short page of 6 records
        else:
            chunk = dataset[skip : skip + 10]
        return {"data": chunk, "total_count": len(dataset), "skip": skip, "limit": 10}

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 5):
        await sched._sync_cycle_locked(now - timedelta(hours=1))

    assert [c["params"] for c in calls] == [
        {"skip": 0, "limit": 10},
        {"skip": 10, "limit": 10},
        {"skip": 16, "limit": 10},
    ]
    assert all(c["body"] == {"fields": {}} for c in calls)
    assert mock_proc.await_count == 16


@pytest.mark.asyncio
async def test_json_body_pagination_ignored_by_server_still_works():
    """
    Simulate the confirmed production server behavior:
    JSON-body skip/limit is completely ignored; only URL query params work.
    """
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    recent_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    old_ms = int((now - timedelta(days=30)).timestamp() * 1000)
    dataset = [_make_raw_lead(f"new_{i}", recent_ms) for i in range(12)]
    dataset.extend([_make_raw_lead(f"old_{i}", old_ms) for i in range(10)])

    async def fake_post(body, retry_count=0, params=None):
        # Strictly ignore body skip/limit — only read params!
        assert "skip" not in body and "limit" not in body
        skip = (params or {}).get("skip", 0)
        return {
            "data": dataset[skip : skip + 10],
            "total_count": len(dataset),
            "skip": skip,
            "limit": 10,
        }

    with patch.object(svc, "_post", side_effect=fake_post):
        page1 = await svc.get_recent_leads(since_timestamp=now - timedelta(hours=1), page=1)
        page2 = await svc.get_recent_leads(since_timestamp=now - timedelta(hours=1), page=2)
        assert await svc.verify_token() is True
        found = await svc.get_lead_by_phone("919876543210")

    assert [l.lead_id for l in page1] == [f"new_{i}" for i in range(10)]
    assert [l.lead_id for l in page2] == ["new_10", "new_11"]
    assert found is not None


# ── 3. Newest-first discovery & reaching index 15 ───────────────────────────

@pytest.mark.asyncio
async def test_pagination_must_not_skip_records_when_api_returns_10():
    """
    When TeleCRM returns only 10 records per request despite limit=50,
    a new lead sitting at index 15 must be reached without skipping indices 10..49.
    """
    svc = TeleCRMSyncService()
    svc.page_size = 50
    now = datetime.now(tz=timezone.utc)
    old_ms = int((now - timedelta(days=30)).timestamp() * 1000)
    new_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)

    # First 16 records are recent enough (index 15 is the target lead); rest are old.
    all_records = [_make_raw_lead(f"old_{i}", old_ms) for i in range(100)]
    for i in range(15):
        all_records[i] = _make_raw_lead(f"recent_{i}", new_ms)
    all_records[15] = _make_raw_lead("new_at_15", new_ms)

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        return {
            "data": all_records[skip : skip + 10],
            "total_count": len(all_records),
            "skip": skip,
            "limit": 10,
        }

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True):
        collected = []
        for page in range(1, 4):
            collected.extend(
                await svc.get_recent_leads(since_timestamp=now - timedelta(hours=1), page=page)
            )

    assert any(l.lead_id == "new_at_15" for l in collected)


@pytest.mark.asyncio
async def test_old_records_stop_scan_at_boundary_and_ignore_recent_modified_on():
    """
    Discovery starts at skip=0, processes newest-first, and stops as soon as the
    oldest valid creation timestamp on a page is older than lookback boundary.
    An old lead with a fresh modified_on timestamp must NOT be treated as new.
    """
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    recent_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    old_ms = int((now - timedelta(days=30)).timestamp() * 1000)

    dataset = [_make_raw_lead(f"new_{i}", recent_ms) for i in range(12)]
    # Old leads whose modified_on was just touched 2 minutes ago
    dataset.extend(
        [_make_raw_lead(f"old_modified_{i}", old_ms, modified_on=recent_ms) for i in range(20)]
    )
    requested_skips = []

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        requested_skips.append(skip)
        return {
            "data": dataset[skip : skip + 10],
            "total_count": 7225,
            "skip": skip,
            "limit": 10,
        }

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 10):
        await sched._sync_cycle_locked(now - timedelta(hours=1))

    # Stops after page 2 (skip=10 contains old_modified_* whose created_on < boundary)
    assert requested_skips == [0, 10]
    processed_ids = [call.args[0].lead_id for call in mock_proc.await_args_list]
    assert processed_ids == [f"new_{i}" for i in range(12)]


# ── 4. Timestamp parsing & UTC normalization helper ─────────────────────────

def test_timestamp_iso_utc_and_offset_and_unix_ms():
    svc = TeleCRMSyncService()
    now_utc = datetime.now(tz=timezone.utc).replace(microsecond=0)

    # Unix ms
    l_ms = svc._normalise_lead(_make_raw_lead("t_ms", int(now_utc.timestamp() * 1000)))
    assert l_ms.created_at == now_utc

    # ISO Z
    l_z = svc._normalise_lead(_make_raw_lead("t_z", now_utc.isoformat().replace("+00:00", "Z")))
    assert l_z.created_at == now_utc

    # ISO explicit IST (+05:30)
    ist = timezone(timedelta(hours=5, minutes=30))
    l_ist = svc._normalise_lead(_make_raw_lead("t_ist", now_utc.astimezone(ist).isoformat()))
    assert l_ist.created_at == now_utc
    assert l_ist.created_at.tzinfo == timezone.utc


def test_timestamp_unix_seconds_parsed_correctly():
    svc = TeleCRMSyncService()
    now_utc = datetime.now(tz=timezone.utc).replace(microsecond=0)
    now_sec = int(now_utc.timestamp())
    lead = svc._normalise_lead(_make_raw_lead("t_sec", now_sec))
    assert lead.created_at == now_utc
    assert lead.created_at.tzinfo == timezone.utc


def test_timestamp_numeric_string_ms_and_seconds_parsed_correctly():
    svc = TeleCRMSyncService()
    now_utc = datetime.now(tz=timezone.utc).replace(microsecond=0)

    now_ms_str = str(int(now_utc.timestamp() * 1000))
    lead_ms = svc._normalise_lead(_make_raw_lead("t_str_ms", now_ms_str))
    assert lead_ms.created_at == now_utc

    now_sec_str = str(int(now_utc.timestamp()))
    lead_sec = svc._normalise_lead(_make_raw_lead("t_str_sec", now_sec_str))
    assert lead_sec.created_at == now_utc

    # Invalid / boolean values must safely return None
    assert parse_telecrm_timestamp(True) is None
    assert parse_telecrm_timestamp("") is None
    assert parse_telecrm_timestamp("not-a-timestamp") is None
    assert parse_telecrm_timestamp(-100) is None
    assert parse_telecrm_timestamp(float("nan")) is None


@pytest.mark.asyncio
async def test_naive_iso_timestamp_compared_safely_without_type_error():
    svc = TeleCRMSyncService()
    now_utc = datetime.now(tz=timezone.utc).replace(microsecond=0)
    # Naive ISO strings are explicitly assumed UTC by parse_telecrm_timestamp.
    naive_recent = (now_utc - timedelta(minutes=2)).replace(tzinfo=None).isoformat()
    payload = {
        "data": [_make_raw_lead("t_naive", naive_recent)],
        "total_count": 1,
        "skip": 0,
        "limit": 10,
    }
    with patch.object(svc, "_post", new_callable=AsyncMock, return_value=payload):
        leads = await svc.get_recent_leads(
            since_timestamp=now_utc - timedelta(minutes=10), page=1, limit=50
        )
    assert [l.lead_id for l in leads] == ["t_naive"]
    assert leads[0].created_at.tzinfo == timezone.utc
    assert leads[0].created_at == (now_utc - timedelta(minutes=2))


# ── 5. Overlap window, duplicate suppression, and repeated-page protection ──

@pytest.mark.asyncio
async def test_duplicate_lead_id_across_overlapping_pages_deduped_and_loop_stopped():
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    new_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    dup_lead = _make_raw_lead("dup_001", new_ms)
    calls = 0

    async def fake_post(body, retry_count=0, params=None):
        nonlocal calls
        calls += 1
        # Simulate buggy server repeating the exact same page forever.
        return {"data": [dup_lead], "total_count": 100, "skip": 0, "limit": 10}

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 10):
        await sched._sync_cycle_locked(now - timedelta(minutes=10))

    assert mock_proc.await_count == 1
    # Repeated page detected on request 2 -> stopped well before max_pages=10
    assert calls == 2
    assert sched._sync_health["last_successful_sync"] is None


@pytest.mark.asyncio
async def test_overlap_window_retains_delayed_lead_within_5_minutes():
    """A lead created 3 min before cycle_start is still inside the 5 min overlap window."""
    svc = TeleCRMSyncService()
    cycle_start = datetime.now(tz=timezone.utc)
    since_after_overlap = cycle_start - timedelta(minutes=5)
    delayed_ms = int((cycle_start - timedelta(minutes=3)).timestamp() * 1000)
    stale_ms = int((cycle_start - timedelta(minutes=8)).timestamp() * 1000)

    payload = {
        "data": [
            _make_raw_lead("delayed_ok", delayed_ms),
            _make_raw_lead("older_than_overlap", stale_ms),
        ],
        "total_count": 2,
        "skip": 0,
        "limit": 10,
    }
    with patch.object(svc, "_post", new_callable=AsyncMock, return_value=payload):
        leads = await svc.get_recent_leads(since_timestamp=since_after_overlap, page=1, limit=50)
    assert [l.lead_id for l in leads] == ["delayed_ok"]


# ── 6. Checkpoint safety, empty polls, incomplete scans, restart continuation ─

@pytest.mark.asyncio
async def test_empty_poll_must_not_collapse_lookback_checkpoint():
    """
    When 0 eligible leads are found (either empty first page or only old records),
    last_successful_sync must NOT advance and collapse the lookback checkpoint.
    """
    svc = TeleCRMSyncService()
    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc
    assert sched._sync_health["last_successful_sync"] is None

    old_ms = int((datetime.now(tz=timezone.utc) - timedelta(days=30)).timestamp() * 1000)

    async def fake_post_old(body, retry_count=0, params=None):
        return {
            "data": [_make_raw_lead("old_0", old_ms)],
            "total_count": 7225,
            "skip": 0,
            "limit": 10,
        }

    with patch.object(svc, "_post", side_effect=fake_post_old), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True):
        await sched._sync_cycle_locked(datetime.now(tz=timezone.utc) - timedelta(hours=24))

    assert sched._sync_health["last_successful_sync"] is None
    db = TestingSession()
    state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
    assert state.last_successful_sync is None
    assert _decode_scan_cursor(state.last_error) is None
    db.close()

    # Empty data=[] at skip=0 must also preserve checkpoint
    async def fake_post_empty(body, retry_count=0, params=None):
        return {"data": [], "total_count": 7225, "skip": 0, "limit": 10}

    with patch.object(svc, "_post", side_effect=fake_post_empty), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True):
        await sched._sync_cycle_locked(datetime.now(tz=timezone.utc) - timedelta(hours=24))

    assert sched._sync_health["last_successful_sync"] is None


@pytest.mark.asyncio
async def test_incomplete_scan_preserves_checkpoint_and_initial_sync_flag():
    """
    If TELECRM_SYNC_MAX_PAGES is exhausted before reaching the lookback boundary,
    the scan must NOT advance last_successful_sync or mark initial_sync_completed=True,
    and must persist a continuation cursor.
    """
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    recent_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    old_ms = int((now - timedelta(days=30)).timestamp() * 1000)

    dataset = [_make_raw_lead(f"new_{i}", recent_ms) for i in range(35)]
    dataset.extend([_make_raw_lead(f"old_{i}", old_ms) for i in range(10)])

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        return {
            "data": dataset[skip : skip + 10],
            "total_count": len(dataset),
            "skip": skip,
            "limit": 10,
        }

    TestingSession = _make_sqlite_session(initial_sync_completed=False)
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 2):
        await sched._sync_cycle_locked(now - timedelta(hours=1))

    assert sched._sync_health["last_successful_sync"] is None
    db = TestingSession()
    state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
    assert state.last_successful_sync is None
    assert state.initial_sync_completed is False
    cursor = _decode_scan_cursor(state.last_error)
    assert cursor is not None
    assert cursor["next_skip"] == 20
    db.close()


@pytest.mark.asyncio
async def test_restart_resumes_incomplete_scan_and_handles_concurrent_new_records():
    """
    Simulate:
      - Cycle 1 with budget=2 scans skip=0..19, pauses with persisted cursor.
      - Process restarts (new LeadSyncScheduler instance).
      - Meanwhile 3 brand-new leads arrive at the top of TeleCRM (indices 0..2).
      - Cycle 2 probes skip=0 (captures the 3 new leads & detects anchor shift),
        jumps to continuation offset without skipping older recent leads, reaches
        the boundary, clears the cursor, and advances last_successful_sync.
    """
    now = datetime.now(tz=timezone.utc)
    recent_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    old_ms = int((now - timedelta(days=30)).timestamp() * 1000)

    dataset = [_make_raw_lead(f"new_{i}", recent_ms) for i in range(25)]
    dataset.extend([_make_raw_lead(f"old_{i}", old_ms) for i in range(15)])
    calls_cycle1 = []
    calls_cycle2 = []

    async def fake_post_c1(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        calls_cycle1.append(skip)
        return {
            "data": dataset[skip : skip + 10],
            "total_count": len(dataset),
            "skip": skip,
            "limit": 10,
        }

    TestingSession = _make_sqlite_session()
    processed_ids = []

    async def fake_process(lead, is_historical_mode=False):
        processed_ids.append(lead.lead_id)
        return True

    sched1 = LeadSyncScheduler()
    with patch.object(sched1._telecrm_service, "_post", side_effect=fake_post_c1), \
         patch.object(sched1, "_process_lead", side_effect=fake_process), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 2):
        await sched1._sync_cycle_locked(now - timedelta(hours=1))

    assert calls_cycle1 == [0, 10]
    assert sched1._sync_health["last_successful_sync"] is None

    # 3 brand-new leads arrive at the head while Cycle 1 is paused
    concurrent_arrivals = [_make_raw_lead(f"arrived_{i}", recent_ms) for i in range(3)]
    dataset_after = concurrent_arrivals + dataset

    async def fake_post_c2(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        calls_cycle2.append(skip)
        return {
            "data": dataset_after[skip : skip + 10],
            "total_count": len(dataset_after),
            "skip": skip,
            "limit": 10,
        }

    # Fresh scheduler instance simulates process restart/redeployment
    sched2 = LeadSyncScheduler()
    with patch.object(sched2._telecrm_service, "_post", side_effect=fake_post_c2), \
         patch.object(sched2, "_process_lead", side_effect=fake_process), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 3):
        await sched2._sync_cycle_locked(now - timedelta(minutes=5))

    # Resumed cycle probed skip=0, caught up on anchor, jumped to skip=20, where
    # dataset_after[20:30] = [new_17..new_24, old_0, old_1] immediately hits the boundary.
    assert calls_cycle2 == [0, 20]
    # All 3 concurrent arrivals AND all 25 original recent leads were seen (zero skipped!)
    seen_set = set(processed_ids)
    assert {f"arrived_{i}" for i in range(3)}.issubset(seen_set)
    assert {f"new_{i}" for i in range(25)}.issubset(seen_set)
    assert not any(lid.startswith("old_") for lid in seen_set)

    # Checkpoint is now safely advanced and cursor cleared
    assert sched2._sync_health["last_successful_sync"] is not None
    db = TestingSession()
    state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
    assert state.last_successful_sync is not None
    assert _decode_scan_cursor(state.last_error) is None
    db.close()


# ── 7. No historical bulk import & no outbound communications during sync ───

@pytest.mark.asyncio
async def test_no_historical_bulk_import_against_7225_records():
    """
    Against 7,225 historical records, a poll verifies ordering across page 0
    and page 1 (20 records) before safely stopping on the older boundary —
    never stopping on an unverified single page and never scanning 7,225.
    Even if all 7,225 records were falsely recent, page budget strictly caps requests.
    """
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    old_ms = int((now - timedelta(days=30)).timestamp() * 1000)
    calls = 0

    async def fake_post_old(body, retry_count=0, params=None):
        nonlocal calls
        calls += 1
        skip = (params or {})["skip"]
        return {
            "data": [_make_raw_lead(f"hist_{skip + i}", old_ms) for i in range(10)],
            "total_count": 7225,
            "skip": skip,
            "limit": 10,
        }

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post_old), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 5):
        await sched._sync_cycle_locked(now - timedelta(hours=24))

    assert calls == 2  # Cross-page ordering verified across 2 pages (20 records), never scans 7,225

    # Even if all 7,225 records were falsely recent, page budget strictly caps requests.
    recent_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    calls_all_recent = 0

    async def fake_post_recent(body, retry_count=0, params=None):
        nonlocal calls_all_recent
        calls_all_recent += 1
        skip = (params or {})["skip"]
        return {
            "data": [_make_raw_lead(f"r_{skip + i}", recent_ms) for i in range(10)],
            "total_count": 7225,
            "skip": skip,
            "limit": 10,
        }

    with patch.object(svc, "_post", side_effect=fake_post_recent), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 4):
        await sched._sync_cycle_locked(now - timedelta(hours=24))

    assert calls_all_recent == 4  # Strictly bounded by TELECRM_SYNC_MAX_PAGES


@pytest.mark.asyncio
async def test_no_outbound_communication_during_sync():
    """
    Synchronizing leads with OUTBOUND_AUTOMATION_ENABLED=false must not enqueue
    any candidate WhatsApp/Email outreach or trigger outbound sends.
    """
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    recent_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    old_ms = int((now - timedelta(days=30)).timestamp() * 1000)

    payload = {
        "data": [
            _make_raw_lead("safe_new_1", recent_ms),
            _make_raw_lead("safe_old_1", old_ms),
        ],
        "total_count": 2,
        "skip": 0,
        "limit": 10,
    }
    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", new_callable=AsyncMock, return_value=payload), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.SessionLocal", TestingSession), \
         patch("app.services.email_pacing_scheduler.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.SessionLocal", TestingSession), \
         patch("app.services.lead_notification_scheduler.get_lead_notification_scheduler") as mock_notif, \
         patch("app.services.outbound_queue.get_outbound_queue") as mock_outbound, \
         patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        mock_notif.return_value.dispatch_for_lead_now = AsyncMock()
        await sched._sync_cycle_locked(now - timedelta(hours=1))

    mock_outbound.assert_not_called()
    db = TestingSession()
    assert db.query(models.Lead).filter(models.Lead.lead_id == "safe_new_1").first() is not None
    assert db.query(models.Lead).filter(models.Lead.lead_id == "safe_old_1").first() is None
    assert db.query(models.CommunicationEvent).count() == 0
    assert db.query(models.EmailPacingQueue).count() == 0
    db.close()


# ── 8. Safe ordering validation & unverified pagination regressions ─────────

@pytest.mark.asyncio
async def test_old_first_page_must_not_skip_eligible_leads_on_second_page():
    """
    Regression for the production bug:
    Page 0 contains only old leads (even strictly decreasing).
    Page 1 contains eligible new leads.
    Scheduler must NOT stop after skip=0 and must discover page 1's new leads.
    """
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    target_since = now - timedelta(hours=1)

    # Strictly decreasing old timestamps on page 0
    page0 = [
        _make_raw_lead(f"old_{i}", int((now - timedelta(days=10, hours=i)).timestamp() * 1000))
        for i in range(10)
    ]
    # Page 1 has eligible new leads
    page1 = [
        _make_raw_lead(
            f"new_p1_{i}",
            int((now - timedelta(minutes=5 + i)).timestamp() * 1000),
        )
        for i in range(3)
    ] + [
        _make_raw_lead(f"old_p1_{i}", int((now - timedelta(days=11, hours=i)).timestamp() * 1000))
        for i in range(7)
    ]
    page2 = [
        _make_raw_lead(f"old_p2_{i}", int((now - timedelta(days=12, hours=i)).timestamp() * 1000))
        for i in range(10)
    ]
    dataset = page0 + page1 + page2
    requested_skips = []

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        requested_skips.append(skip)
        return {
            "data": dataset[skip : skip + 10],
            "total_count": len(dataset),
            "skip": skip,
            "limit": 10,
        }

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 5):
        await sched._sync_cycle_locked(target_since)

    assert requested_skips == [0, 10, 20]
    processed_ids = [call.args[0].lead_id for call in mock_proc.await_args_list]
    assert processed_ids == ["new_p1_0", "new_p1_1", "new_p1_2"]


@pytest.mark.asyncio
async def test_mixed_timestamp_ordering_within_page_continues_scanning():
    """Mixed ordering within a page disqualifies early-stop and scans subsequent pages."""
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    target_since = now - timedelta(hours=1)
    old_ms = int((now - timedelta(days=5)).timestamp() * 1000)
    new_ms = int((now - timedelta(minutes=3)).timestamp() * 1000)

    # Page 0: old BEFORE new -> mixed order within page
    page0 = [
        _make_raw_lead("p0_old_first", old_ms),
        _make_raw_lead("p0_new_after_old", new_ms),
    ] + [_make_raw_lead(f"p0_old_{i}", old_ms - i * 1000) for i in range(8)]
    # Page 1: locally descending and older, must still be scanned because ordering failed
    page1 = [
        _make_raw_lead("p1_new_lead", new_ms - 60_000),
    ] + [_make_raw_lead(f"p1_old_{i}", old_ms - (20 + i) * 1000) for i in range(9)]
    dataset = page0 + page1
    requested_skips = []

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        requested_skips.append(skip)
        return {
            "data": dataset[skip : skip + 10],
            "total_count": 7247,
            "skip": skip,
            "limit": 10,
        }

    with patch.object(svc, "_post", side_effect=fake_post):
        p0_result = await svc.fetch_leads_page(skip=0, limit=10)
    assert p0_result.is_newest_first is False
    requested_skips.clear()

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 3):
        await sched._sync_cycle_locked(target_since)

    assert requested_skips == [0, 10, 20]
    processed_ids = {call.args[0].lead_id for call in mock_proc.await_args_list}
    assert processed_ids == {"p0_new_after_old", "p1_new_lead"}


@pytest.mark.asyncio
async def test_non_monotonic_cross_page_boundary_prevents_early_stop():
    """
    Both page 0 and page 1 are internally descending, and page 1's oldest record
    is older than target_since, BUT page 1 starts NEWER than page 0 ended.
    Cross-page ordering check must catch this and keep scanning.
    """
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    target_since = now - timedelta(hours=1)

    # Page 0: t-10m down to t-19m (all valid, strictly decreasing)
    page0 = [
        _make_raw_lead(f"p0_{i}", int((now - timedelta(minutes=10 + i)).timestamp() * 1000))
        for i in range(10)
    ]
    # Page 1: starts at t-12m (> page 0's last t-19m!) and ends at t-5d (< target_since)
    page1 = [
        _make_raw_lead("p1_overlap_newer", int((now - timedelta(minutes=12)).timestamp() * 1000))
    ] + [
        _make_raw_lead(f"p1_old_{i}", int((now - timedelta(days=5, hours=i)).timestamp() * 1000))
        for i in range(9)
    ]
    # Page 2: contains an eligible lead discovered only because we didn't stop at page 1
    page2 = [
        _make_raw_lead("p2_new_discovered", int((now - timedelta(minutes=4)).timestamp() * 1000))
    ] + [
        _make_raw_lead(f"p2_old_{i}", int((now - timedelta(days=6, hours=i)).timestamp() * 1000))
        for i in range(9)
    ]
    dataset = page0 + page1 + page2
    requested_skips = []

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        requested_skips.append(skip)
        return {
            "data": dataset[skip : skip + 10],
            "total_count": len(dataset),
            "skip": skip,
            "limit": 10,
        }

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 5):
        await sched._sync_cycle_locked(target_since)

    assert requested_skips == [0, 10, 20]
    processed_ids = {call.args[0].lead_id for call in mock_proc.await_args_list}
    assert "p1_overlap_newer" in processed_ids
    assert "p2_new_discovered" in processed_ids


@pytest.mark.asyncio
async def test_missing_or_invalid_timestamps_prevent_verified_ordering():
    """
    Missing/invalid created_at timestamps (even when modified_on is recent) or
    unnormalisable entries must prevent ordering verification and early-stop.
    """
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    target_since = now - timedelta(hours=1)
    recent_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    old_ms = int((now - timedelta(days=20)).timestamp() * 1000)

    # Page 0: has valid descending timestamps EXCEPT one missing created_at (fresh modified_on!)
    page0 = [
        _make_raw_lead("p0_new", recent_ms),
        {"id": "p0_missing_ts", "status": "Fresh Lead", "fields": {"name": "No Created", "modified_on": recent_ms}},
        _make_raw_lead("p0_old_invalid_ts", "not-a-timestamp", modified_on=recent_ms),
    ] + [_make_raw_lead(f"p0_old_{i}", old_ms - i * 1000) for i in range(7)]
    # Page 1: completely valid descending & older, must still be visited
    page1 = [
        _make_raw_lead("p1_new", recent_ms - 30_000),
    ] + [_make_raw_lead(f"p1_old_{i}", old_ms - (100 + i) * 1000) for i in range(9)]
    # Page 2: valid descending & old, also visited because ordering_failed latched False
    page2 = [_make_raw_lead(f"p2_old_{i}", old_ms - (200 + i) * 1000) for i in range(10)]
    dataset = page0 + page1 + page2
    requested_skips = []

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        requested_skips.append(skip)
        return {
            "data": dataset[skip : skip + 10],
            "total_count": 7247,
            "skip": skip,
            "limit": 10,
        }

    with patch.object(svc, "_post", side_effect=fake_post):
        page_res = await svc.fetch_leads_page(skip=0, limit=10)
    assert page_res.is_newest_first is False
    assert page_res.skipped_missing_timestamp == 2
    requested_skips.clear()

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 3):
        await sched._sync_cycle_locked(target_since)

    assert requested_skips == [0, 10, 20]
    processed_ids = {call.args[0].lead_id for call in mock_proc.await_args_list}
    assert processed_ids == {"p0_new", "p1_new"}
    assert "p0_missing_ts" not in processed_ids
    assert "p0_old_invalid_ts" not in processed_ids


@pytest.mark.asyncio
async def test_verified_newest_first_ordering_stops_early_safely():
    """
    When intra-page and cross-page monotonic newest-first ordering are verified
    across page 0 and page 1 (no missing timestamps), the scan terminates early
    instead of walking all 7,247 records.
    """
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    target_since = now - timedelta(hours=1)

    page0 = [
        _make_raw_lead(f"recent_{i}", int((now - timedelta(minutes=2 + i * 5)).timestamp() * 1000))
        for i in range(10)
    ]
    page1 = [
        _make_raw_lead(f"older_{i}", int((now - timedelta(minutes=55 + i * 10)).timestamp() * 1000))
        for i in range(10)
    ]
    dataset = page0 + page1
    requested_skips = []

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        requested_skips.append(skip)
        return {
            "data": dataset[skip : skip + 10],
            "total_count": 7247,
            "skip": skip,
            "limit": 10,
        }

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 10):
        await sched._sync_cycle_locked(target_since)

    assert requested_skips == [0, 10]
    processed_ids = {call.args[0].lead_id for call in mock_proc.await_args_list}
    # recent_0..9 (2m..47m) + older_0 (55m) are >= 60m cutoff; older_1..9 (65m..145m) are < cutoff
    assert processed_ids == {f"recent_{i}" for i in range(10)} | {"older_0"}
    assert sched._sync_health["last_successful_sync"] is not None


@pytest.mark.asyncio
async def test_unverified_ordering_budget_exhaustion_saves_cursor_and_resumes():
    """
    When ordering fails on page 0 and max_pages is exhausted before dataset end:
      - Cycle 1 saves continuation cursor with next_skip=20 and ordering_failed=True,
        even when 0 eligible leads were found on pages 0..1.
      - Cycle 2 resumes from next_skip=20, keeps ordering_failed=True (so locally
        monotonic pages 2..3 do NOT prematurely stop), finds a new lead on page 4,
        and completes only upon dataset exhaustion.
    """
    now = datetime.now(tz=timezone.utc)
    target_since = now - timedelta(hours=1)
    old_base = now - timedelta(days=30)

    # Page 0: mixed order (old before slightly newer old) -> ordering_failed=True
    page0 = [
        _make_raw_lead("p0_0", int((old_base - timedelta(days=1)).timestamp() * 1000)),
        _make_raw_lead("p0_1", int((old_base).timestamp() * 1000)),
    ] + [
        _make_raw_lead(f"p0_{i}", int((old_base - timedelta(hours=i)).timestamp() * 1000))
        for i in range(2, 10)
    ]
    # Pages 1, 2, 3: locally descending old leads
    page1 = [
        _make_raw_lead(f"p1_{i}", int((old_base - timedelta(days=2, hours=i)).timestamp() * 1000))
        for i in range(10)
    ]
    page2 = [
        _make_raw_lead(f"p2_{i}", int((old_base - timedelta(days=3, hours=i)).timestamp() * 1000))
        for i in range(10)
    ]
    page3 = [
        _make_raw_lead(f"p3_{i}", int((old_base - timedelta(days=4, hours=i)).timestamp() * 1000))
        for i in range(10)
    ]
    # Page 4 (last page): contains the brand-new eligible lead!
    page4 = [
        _make_raw_lead("p4_new_found", int((now - timedelta(minutes=2)).timestamp() * 1000)),
        _make_raw_lead("p4_old_end", int((old_base - timedelta(days=5)).timestamp() * 1000)),
    ]
    dataset = page0 + page1 + page2 + page3 + page4

    TestingSession = _make_sqlite_session()
    calls_c1 = []
    calls_c2 = []
    processed = []

    async def fake_post_c1(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        calls_c1.append(skip)
        return {
            "data": dataset[skip : skip + 10],
            "total_count": len(dataset),
            "skip": skip,
            "limit": 10,
        }

    async def fake_post_c2(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        calls_c2.append(skip)
        return {
            "data": dataset[skip : skip + 10],
            "total_count": len(dataset),
            "skip": skip,
            "limit": 10,
        }

    async def fake_proc(lead, is_historical_mode=False):
        processed.append(lead.lead_id)
        return True

    sched1 = LeadSyncScheduler()
    with patch.object(sched1._telecrm_service, "_post", side_effect=fake_post_c1), \
         patch.object(sched1, "_process_lead", side_effect=fake_proc), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 2):
        await sched1._sync_cycle_locked(target_since)

    assert calls_c1 == [0, 10]
    assert sched1._sync_health["last_successful_sync"] is None
    db = TestingSession()
    state1 = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
    cursor1 = _decode_scan_cursor(state1.last_error)
    assert cursor1 is not None
    assert cursor1["next_skip"] == 20
    assert cursor1["ordering_failed"] is True
    assert state1.last_successful_sync is None
    db.close()

    # Cycle 2 (fresh instance simulating restart) resumes from cursor at skip=20
    sched2 = LeadSyncScheduler()
    with patch.object(sched2._telecrm_service, "_post", side_effect=fake_post_c2), \
         patch.object(sched2, "_process_lead", side_effect=fake_proc), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 5):
        await sched2._sync_cycle_locked(now - timedelta(minutes=5))

    # Probed skip=0, jumped to skip=20, did NOT early-stop at skip=30 despite locally
    # monotonic old pages, reached dataset exhaustion at skip=40 (42/42 records).
    assert calls_c2 == [0, 20, 30, 40]
    assert processed == ["p4_new_found"]
    assert sched2._sync_health["last_successful_sync"] is not None
    db = TestingSession()
    state2 = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
    assert _decode_scan_cursor(state2.last_error) is None
    assert state2.last_successful_sync is not None
    db.close()


@pytest.mark.asyncio
async def test_duplicate_ids_across_multiple_non_monotonic_pages_processed_once():
    """
    Eligible leads discovered across multiple unordered pages with duplicate lead IDs
    must be deduplicated and processed exactly once.
    """
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    target_since = now - timedelta(hours=1)
    old_ms = int((now - timedelta(days=10)).timestamp() * 1000)
    new_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)

    page0 = [_make_raw_lead(f"old_a_{i}", old_ms - i * 1000) for i in range(10)]
    page1 = [
        _make_raw_lead("dup_target", new_ms),
        _make_raw_lead("unique_p1", new_ms - 10_000),
    ] + [_make_raw_lead(f"old_b_{i}", old_ms - (20 + i) * 1000) for i in range(8)]
    page2 = [
        _make_raw_lead("dup_target", new_ms),
        _make_raw_lead("unique_p2", new_ms - 20_000),
    ] + [_make_raw_lead(f"old_c_{i}", old_ms - (40 + i) * 1000) for i in range(8)]
    dataset = page0 + page1 + page2

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        return {
            "data": dataset[skip : skip + 10],
            "total_count": len(dataset),
            "skip": skip,
            "limit": 10,
        }

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 5):
        await sched._sync_cycle_locked(target_since)

    processed_ids = [call.args[0].lead_id for call in mock_proc.await_args_list]
    assert processed_ids == ["dup_target", "unique_p1", "unique_p2"]


@pytest.mark.asyncio
async def test_repeated_page_stops_loop_even_when_ordering_unverified():
    """Repeated-page detection must still terminate an unverified scan safely."""
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    old_ms = int((now - timedelta(days=5)).timestamp() * 1000)
    new_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    # Mixed order page repeated on every request
    repeated_page = [
        _make_raw_lead("rp_old", old_ms),
        _make_raw_lead("rp_new", new_ms),
    ]
    calls = 0

    async def fake_post(body, retry_count=0, params=None):
        nonlocal calls
        calls += 1
        return {"data": repeated_page, "total_count": 7247, "skip": 0, "limit": 10}

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 10):
        await sched._sync_cycle_locked(now - timedelta(hours=1))

    assert calls == 2
    assert mock_proc.await_count == 1
    assert sched._sync_health["last_successful_sync"] is None


@pytest.mark.asyncio
async def test_dataset_exhaustion_empty_trailing_page_completes_unverified_scan():
    """When total_count is absent and ordering fails, an empty trailing page terminates cleanly."""
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    old_ms = int((now - timedelta(days=5)).timestamp() * 1000)
    new_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)

    dataset = [
        _make_raw_lead("ex_old", old_ms),
        _make_raw_lead("ex_new", new_ms),
    ]
    requested_skips = []

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        requested_skips.append(skip)
        return {"data": dataset[skip : skip + 10], "skip": skip, "limit": 10}

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 5):
        await sched._sync_cycle_locked(now - timedelta(hours=1))

    assert requested_skips == [0, 2]
    assert mock_proc.await_count == 1
    assert sched._sync_health["last_successful_sync"] is not None


@pytest.mark.asyncio
async def test_historical_import_protection_intact_across_unverified_pages():
    """
    During initial sync (initial_sync_completed=False) with unverified ordering:
      - Incomplete scan imports discovered leads as historical_import=True with NO
        outbound notifications/messages, and keeps initial_sync_completed=False.
      - Once dataset exhaustion completes, marks initial_sync_completed=True.
    """
    now = datetime.now(tz=timezone.utc)
    old_ms = int((now - timedelta(days=5)).timestamp() * 1000)
    new_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)

    dataset = [
        _make_raw_lead("hist_p0_old", old_ms),
        _make_raw_lead("hist_p0_new", new_ms),
    ] + [_make_raw_lead(f"hist_pad_{i}", old_ms - i * 1000) for i in range(8)] + [
        _make_raw_lead("hist_p1_new", new_ms - 60_000),
        _make_raw_lead("hist_p1_old", old_ms - 50_000),
    ]

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {})["skip"]
        return {
            "data": dataset[skip : skip + 10],
            "total_count": len(dataset),
            "skip": skip,
            "limit": 10,
        }

    TestingSession = _make_sqlite_session(initial_sync_completed=False, seed_lead=False)
    sched = LeadSyncScheduler()

    with patch.object(sched._telecrm_service, "_post", side_effect=fake_post), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.get_outbound_queue") as mock_outbound, \
         patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 1):
        await sched._sync_cycle_locked(now - timedelta(hours=1))

    mock_outbound.assert_not_called()
    db = TestingSession()
    lead0 = db.query(models.Lead).filter(models.Lead.lead_id == "hist_p0_new").first()
    assert lead0 is not None
    assert lead0.historical_import is True
    assert lead0.communication_pending is False
    state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
    assert state.initial_sync_completed is False
    assert _decode_scan_cursor(state.last_error) is not None
    db.close()

    # Second cycle completes dataset exhaustion -> initial_sync_completed becomes True
    with patch.object(sched._telecrm_service, "_post", side_effect=fake_post), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch("app.services.outbound_queue.get_outbound_queue") as mock_outbound2, \
         patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", new_callable=AsyncMock), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True), \
         patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", False), \
         patch.object(settings, "TELECRM_SYNC_MAX_PAGES", 5):
        await sched._sync_cycle_locked(now - timedelta(hours=1))

    mock_outbound2.assert_not_called()
    db = TestingSession()
    lead1 = db.query(models.Lead).filter(models.Lead.lead_id == "hist_p1_new").first()
    assert lead1 is not None
    assert lead1.historical_import is True
    assert lead1.communication_pending is False
    state_done = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
    assert state_done.initial_sync_completed is True
    assert _decode_scan_cursor(state_done.last_error) is None
    assert db.query(models.CommunicationEvent).count() == 0
    assert db.query(models.EmailPacingQueue).count() == 0
    db.close()
