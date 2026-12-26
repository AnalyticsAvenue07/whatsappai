"""
Diagnostic regression tests for TeleCRM polling, pagination, timestamp parsing,
overlap windows, and duplicate suppression.

NOTE: No production code changes were made prior to review.
Tests asserting currently-broken behaviors (to be fixed after review) are marked
strict=False xfail so the suite passes cleanly today and documents each exact bug.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.config import settings
from app.database import Base
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.telecrm_service import TeleCRMSyncService


def _make_raw_lead(lead_id: str, created_on, *, status: str = "Fresh Lead", name: str = "Test Lead") -> dict:
    return {
        "id": lead_id,
        "status": status,
        "fields": {
            "name": name,
            "phone": "919876543210",
            "email": f"{lead_id}@example.com",
            "source": "Facebook Lead Ads",
            "created_on": created_on,
        },
    }


def _make_sqlite_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = Session()
    db.add(models.TeleCRMSyncState(id=1, initial_sync_completed=True, lock_state="LIVE_MODE"))
    db.add(models.Lead(lead_id="seed_existing", name="Seed", phone="919000000001", status="Fresh Lead"))
    db.commit()
    db.close()
    return Session


# ── 1. New lead & old lead classification ────────────────────────────────────

@pytest.mark.asyncio
async def test_new_lead_accepted_and_old_lead_skipped():
    svc = TeleCRMSyncService()
    svc.page_size = 50
    now = datetime.now(tz=timezone.utc)
    since = now - timedelta(minutes=10)

    new_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    old_ms = int((now - timedelta(minutes=30)).timestamp() * 1000)

    payload = {
        "data": [
            _make_raw_lead("lead_new", new_ms),
            _make_raw_lead("lead_old", old_ms),
            {"id": "lead_missing_ts", "status": "Fresh Lead", "fields": {"name": "No TS"}},
        ],
        "total_count": 3,
        "skip": 0,
        "limit": 50,
    }
    with patch.object(svc, "_post", new_callable=AsyncMock, return_value=payload):
        leads = await svc.get_recent_leads(since_timestamp=since, page=1, limit=50)

    assert [l.lead_id for l in leads] == ["lead_new"]


# ── 2. Pagination offset behavior when API returns 10 records for limit=50 ───

@pytest.mark.asyncio
async def test_current_pagination_sends_skip_limit_only_in_query_and_steps_by_50():
    """Documents the exact current production behavior observed in logs."""
    svc = TeleCRMSyncService()
    svc.page_size = 50
    calls = []

    async def fake_post(body, retry_count=0, params=None):
        calls.append({"body": body, "params": params})
        return {"data": [], "total_count": 7225, "skip": (params or {}).get("skip", 0), "limit": 10}

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True):
        await sched._sync_cycle_locked(datetime.now(tz=timezone.utc) - timedelta(hours=24))

    assert len(calls) == 3
    assert [c["params"] for c in calls] == [
        {"skip": 0, "limit": 50},
        {"skip": 50, "limit": 50},
        {"skip": 100, "limit": 50},
    ]
    # Neither skip, limit, sort, nor since is currently sent in the JSON body.
    assert all(c["body"] == {"fields": {}} for c in calls)


@pytest.mark.xfail(reason="Pre-fix bug: fixed skip=(page-1)*50 skips indices 10..49 when API caps response at 10")
@pytest.mark.asyncio
async def test_pagination_must_not_skip_records_when_api_returns_10():
    """
    When TeleCRM returns only 10 records per request despite limit=50,
    a new lead sitting at index 15 (or at the tail index 7220) must be reached.
    """
    svc = TeleCRMSyncService()
    svc.page_size = 50
    now = datetime.now(tz=timezone.utc)
    old_ms = int((now - timedelta(days=30)).timestamp() * 1000)
    new_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)

    # Simulate 100 records, newest at index 15 (skipped by offsets 0, 50, 100).
    all_records = [_make_raw_lead(f"old_{i}", old_ms) for i in range(100)]
    all_records[15] = _make_raw_lead("new_at_15", new_ms)

    async def fake_post(body, retry_count=0, params=None):
        skip = (params or {}).get("skip", body.get("skip", 0))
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
            collected.extend(await svc.get_recent_leads(since_timestamp=now - timedelta(hours=1), page=page))

    assert any(l.lead_id == "new_at_15" for l in collected)


# ── 3. Timestamp parsing & timezone consistency ──────────────────────────────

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
    assert l_ist.created_at.astimezone(timezone.utc) == now_utc


@pytest.mark.xfail(reason="Pre-fix bug: telecrm_service blindly divides numeric created_on by 1000 (breaks Unix seconds)")
def test_timestamp_unix_seconds_parsed_correctly():
    svc = TeleCRMSyncService()
    now_sec = int(datetime.now(tz=timezone.utc).timestamp())
    lead = svc._normalise_lead(_make_raw_lead("t_sec", now_sec))
    assert lead.created_at is not None
    assert lead.created_at.year >= 2026


@pytest.mark.xfail(reason="Pre-fix bug: numeric string timestamp fails fromisoformat() and returns None")
def test_timestamp_numeric_string_ms_parsed_correctly():
    svc = TeleCRMSyncService()
    now_ms_str = str(int(datetime.now(tz=timezone.utc).timestamp() * 1000))
    lead = svc._normalise_lead(_make_raw_lead("t_str_ms", now_ms_str))
    assert lead.created_at is not None
    assert lead.created_at.year >= 2026


@pytest.mark.asyncio
async def test_naive_iso_timestamp_compared_safely_without_type_error():
    svc = TeleCRMSyncService()
    now_utc = datetime.now(tz=timezone.utc)
    naive_recent = (now_utc - timedelta(minutes=2)).replace(tzinfo=None).isoformat()
    payload = {"data": [_make_raw_lead("t_naive", naive_recent)], "total_count": 1, "skip": 0, "limit": 50}
    with patch.object(svc, "_post", new_callable=AsyncMock, return_value=payload):
        leads = await svc.get_recent_leads(since_timestamp=now_utc - timedelta(minutes=10), page=1, limit=50)
    assert [l.lead_id for l in leads] == ["t_naive"]


# ── 4. Overlap window, duplicate suppression, and checkpoint advancement ─────

@pytest.mark.asyncio
async def test_duplicate_lead_id_across_overlapping_pages_deduped():
    svc = TeleCRMSyncService()
    now = datetime.now(tz=timezone.utc)
    new_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
    dup_lead = _make_raw_lead("dup_001", new_ms)

    async def fake_post(body, retry_count=0, params=None):
        return {"data": [dup_lead], "total_count": 1, "skip": 0, "limit": 10}

    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch.object(sched, "_process_lead", new_callable=AsyncMock, return_value=True) as mock_proc, \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True):
        await sched._sync_cycle_locked(now - timedelta(minutes=10))

    assert mock_proc.await_count == 1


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
        "limit": 50,
    }
    with patch.object(svc, "_post", new_callable=AsyncMock, return_value=payload):
        leads = await svc.get_recent_leads(since_timestamp=since_after_overlap, page=1, limit=50)
    assert [l.lead_id for l in leads] == ["delayed_ok"]


@pytest.mark.xfail(reason="Pre-fix bug: empty poll still advances last_successful_sync, collapsing 24h lookback to 5m")
@pytest.mark.asyncio
async def test_empty_poll_must_not_collapse_lookback_checkpoint():
    """
    Documents that when 0 eligible leads are found across all pages because of
    pagination/ordering mismatch, _sync_cycle_locked still updates last_successful_sync,
    causing _sync_loop to replace the 24h lookback with cycle_start - 5m.
    """
    svc = TeleCRMSyncService()
    TestingSession = _make_sqlite_session()
    sched = LeadSyncScheduler()
    sched._telecrm_service = svc
    assert sched._sync_health["last_successful_sync"] is None

    old_ms = int((datetime.now(tz=timezone.utc) - timedelta(days=30)).timestamp() * 1000)
    async def fake_post(body, retry_count=0, params=None):
        return {"data": [_make_raw_lead("old_0", old_ms)], "total_count": 7225, "skip": 0, "limit": 10}

    with patch.object(svc, "_post", side_effect=fake_post), \
         patch("app.services.lead_sync_scheduler.SessionLocal", TestingSession), \
         patch.object(settings, "TELECRM_POLLING_ENABLED", True):
        await sched._sync_cycle_locked(datetime.now(tz=timezone.utc) - timedelta(hours=24))

    assert sched._sync_health["last_successful_sync"] is None
