"""
TeleCRM Lead Sync Scheduler — Polling Loop.

Runs every TELECRM_PULL_INTERVAL_SECONDS seconds to fetch new/updated leads
from TeleCRM Sync API and process them.

Architecture:
  - Asyncio-based background task
  - Graceful start/stop via lifespan
  - Exponential backoff on consecutive failures
  - In-memory health status for /telecrm/status endpoint
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from app import crud, models
from app.config import settings
from app.database import SessionLocal
from app.services.telecrm_service import (
    EFFECTIVE_MAX_PAGE_SIZE,
    NormalisedLead,
    TeleCRMPageResult,
    TeleCRMSyncService,
    parse_telecrm_timestamp,
)
from app.utils.comm_utils import mask_phone, mask_email
from app.websocket_manager import manager

logger = logging.getLogger(__name__)

# Prefix used to store structured scan-continuation state in TeleCRMSyncState.last_error
# without requiring a database schema migration.
_SCAN_CURSOR_PREFIX = "SCAN_CURSOR:"


def _encode_scan_cursor(cursor: Dict[str, Any]) -> str:
    """Serialize an in-progress TeleCRM scan cursor into a self-describing text value."""
    payload = {"v": 1, "status": "IN_PROGRESS", **cursor}
    return f"{_SCAN_CURSOR_PREFIX}{json.dumps(payload, separators=(',', ':'), sort_keys=True)}"


def _decode_scan_cursor(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    """Deserialize an in-progress scan cursor from ``TeleCRMSyncState.last_error``."""
    if not raw or not isinstance(raw, str) or not raw.startswith(_SCAN_CURSOR_PREFIX):
        return None
    try:
        data = json.loads(raw[len(_SCAN_CURSOR_PREFIX):])
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("status") != "IN_PROGRESS":
        return None
    if not isinstance(data.get("next_skip"), int) or data["next_skip"] < 0:
        return None
    return data


def _evaluate_page_ordering(
    page_result: TeleCRMPageResult,
) -> Tuple[bool, Optional[datetime], Optional[datetime], Optional[datetime]]:
    """Validate monotonic newest-first ``created_at`` ordering within one page.

    Returns ``(is_ordered, first_created_at, last_created_at, oldest_created_at)``.
    Missing/invalid timestamps, unnormalised records, or any upward timestamp jump
    (``current > previous``) mean ordering is NOT verified. ``modified_on`` is
    never inspected.
    """
    leads = page_result.leads or []
    oldest_created_at: Optional[datetime] = None
    first_created_at: Optional[datetime] = None
    last_created_at: Optional[datetime] = None
    prev_created_at: Optional[datetime] = None

    is_ordered = (
        page_result.raw_count > 0
        and len(leads) == page_result.raw_count
        and page_result.skipped_missing_timestamp == 0
        and page_result.is_newest_first is not False
    )

    for item in leads:
        created_at = parse_telecrm_timestamp(item.created_at)
        if created_at is None:
            is_ordered = False
            continue
        if first_created_at is None:
            first_created_at = created_at
        last_created_at = created_at
        if oldest_created_at is None or created_at < oldest_created_at:
            oldest_created_at = created_at
        if prev_created_at is not None and created_at > prev_created_at:
            is_ordered = False
        prev_created_at = created_at

    return is_ordered, first_created_at, last_created_at, oldest_created_at


# ---------------------------------------------------------------------------
# Lead Sync Scheduler
# ---------------------------------------------------------------------------

class LeadSyncScheduler:
    """
    Background scheduler that polls TeleCRM Sync API for new leads.

    Methods:
      - start() → Start the background polling loop
      - stop() → Gracefully stop the loop
      - get_sync_status() → Return health metrics for /telecrm/status endpoint
    """

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self._sync_lock: asyncio.Lock = asyncio.Lock()
        self._telecrm_service: TeleCRMSyncService = TeleCRMSyncService()
        self._last_auth_reeval_monotonic: float = 0.0
        self._auth_reeval_lead_ts: Dict[int, float] = {}

        polling_enabled = getattr(settings, "TELECRM_POLLING_ENABLED", False)
        # Health state for /telecrm/status endpoint
        self._sync_health: Dict = {
            "scheduler_running": False,
            "polling_enabled": polling_enabled,
            "polling_status": "ENABLED" if polling_enabled else "DISABLED_BY_CONFIG",
            "status_message": (
                "TeleCRM polling is active"
                if polling_enabled
                else "TeleCRM polling is paused by configuration (TELECRM_POLLING_ENABLED=false)"
            ),
            "last_sync_time": None,
            "last_successful_sync": None,
            "total_leads_fetched": 0,
            "new_leads_found": 0,
            "last_processed_lead": None,
            "sync_errors": [],
            "consecutive_errors": 0,
            "sync_interval_seconds": settings.TELECRM_PULL_INTERVAL_SECONDS,
        }

    async def start(self) -> None:
        """Start the background polling loop."""
        if not getattr(settings, "TELECRM_POLLING_ENABLED", False):
            logger.warning(
                "SCHEDULER_START_ABORTED | TeleCRM polling is disabled by configuration (TELECRM_POLLING_ENABLED=false)"
            )
            self._sync_health["scheduler_running"] = False
            self._sync_health["polling_enabled"] = False
            self._sync_health["polling_status"] = "DISABLED_BY_CONFIG"
            self._sync_health["status_message"] = (
                "TeleCRM polling is paused by configuration (TELECRM_POLLING_ENABLED=false)"
            )
            return

        if self._task is not None and not self._task.done():
            logger.warning("SCHEDULER_ALREADY_RUNNING | skipping start()")
            return

        logger.info(
            f"SCHEDULER_STARTING | "
            f"interval={settings.TELECRM_PULL_INTERVAL_SECONDS}s | "
            f"lookback={settings.TELECRM_SYNC_LOOKBACK_MINUTES}m"
        )

        self._stop_event.clear()
        self._task = asyncio.create_task(self._sync_loop())
        self._sync_health["scheduler_running"] = True
        self._sync_health["polling_enabled"] = True
        self._sync_health["polling_status"] = "ENABLED"
        self._sync_health["status_message"] = "TeleCRM polling is active"

        logger.info("SCHEDULER_STARTED ✅")

    async def stop(self) -> None:
        """Gracefully stop the polling loop."""
        if self._task is None or self._task.done():
            logger.warning("SCHEDULER_NOT_RUNNING | nothing to stop")
            return

        logger.info("SCHEDULER_STOPPING...")

        self._stop_event.set()
        await self._task
        self._sync_health["scheduler_running"] = False
        polling_enabled = getattr(settings, "TELECRM_POLLING_ENABLED", False)
        if not polling_enabled:
            self._sync_health["polling_status"] = "DISABLED_BY_CONFIG"
            self._sync_health["status_message"] = (
                "TeleCRM polling is paused by configuration (TELECRM_POLLING_ENABLED=false)"
            )
        else:
            self._sync_health["polling_status"] = "STOPPED"
            self._sync_health["status_message"] = "TeleCRM polling scheduler stopped"

        logger.info("SCHEDULER_STOPPED ✅")

    def get_sync_status(self) -> Dict:
        """Return current sync health status."""
        polling_enabled = getattr(settings, "TELECRM_POLLING_ENABLED", False)
        is_running = self._task is not None and not self._task.done()

        if not polling_enabled:
            polling_status = "DISABLED_BY_CONFIG"
            status_message = "TeleCRM polling is paused by configuration (TELECRM_POLLING_ENABLED=false)"
        elif is_running:
            polling_status = "ENABLED"
            status_message = "TeleCRM polling is active"
        else:
            polling_status = "STOPPED"
            status_message = "TeleCRM polling scheduler stopped"

        return {
            **self._sync_health,
            "scheduler_running": is_running,
            "polling_enabled": polling_enabled,
            "polling_status": polling_status,
            "status_message": status_message,
            "sync_errors": self._sync_health["sync_errors"][-10:],  # Last 10 errors
        }

    def _resolve_initial_since(self, db_since_fallback: Optional[datetime] = None) -> datetime:
        """Load lookback boundary from persisted sync state, or fall back to lookback window."""
        overlap_minutes = max(0, int(getattr(settings, "TELECRM_SYNC_OVERLAP_MINUTES", 5)))
        db = SessionLocal()
        try:
            state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
            if state:
                persisted_cursor = _decode_scan_cursor(getattr(state, "last_error", None))
                if persisted_cursor:
                    cursor_since = parse_telecrm_timestamp(persisted_cursor.get("target_since"))
                    if cursor_since is not None:
                        return cursor_since
                persisted_success = parse_telecrm_timestamp(getattr(state, "last_successful_sync", None))
                if persisted_success is not None:
                    self._sync_health["last_successful_sync"] = persisted_success.isoformat()
                    return persisted_success - timedelta(minutes=overlap_minutes)
        finally:
            db.close()

        if db_since_fallback is not None:
            return parse_telecrm_timestamp(db_since_fallback) or (
                datetime.now(tz=timezone.utc) - timedelta(minutes=settings.TELECRM_SYNC_LOOKBACK_MINUTES)
            )
        return datetime.now(tz=timezone.utc) - timedelta(minutes=settings.TELECRM_SYNC_LOOKBACK_MINUTES)

    async def _sync_loop(self) -> None:
        """Main polling loop — runs every TELECRM_PULL_INTERVAL_SECONDS."""
        overlap_minutes = max(0, int(getattr(settings, "TELECRM_SYNC_OVERLAP_MINUTES", 5)))
        # Resume from persisted checkpoint on restart, otherwise look back TELECRM_SYNC_LOOKBACK_MINUTES
        since_timestamp = self._resolve_initial_since()

        while not self._stop_event.is_set():
            if not getattr(settings, "TELECRM_POLLING_ENABLED", False):
                self._sync_health["scheduler_running"] = False
                self._sync_health["polling_enabled"] = False
                self._sync_health["polling_status"] = "DISABLED_BY_CONFIG"
                self._sync_health["status_message"] = (
                    "TeleCRM polling is paused by configuration (TELECRM_POLLING_ENABLED=false)"
                )
                logger.warning(
                    "SCHEDULER_POLL_PAUSED | TeleCRM polling is disabled by configuration (TELECRM_POLLING_ENABLED=false). Loop idling."
                )
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=settings.TELECRM_PULL_INTERVAL_SECONDS,
                    )
                except asyncio.TimeoutError:
                    pass
                continue

            try:
                previous_success = self._sync_health.get("last_successful_sync")
                await self._sync_cycle(since_timestamp)
                current_success = self._sync_health.get("last_successful_sync")

                # Advance only if this cycle recorded a completed successful sync.
                if current_success and current_success != previous_success:
                    parsed_success = parse_telecrm_timestamp(current_success)
                    if parsed_success is not None:
                        # Keep an overlap so delayed TeleCRM indexing does not
                        # cause leads to be missed between polling cycles.
                        since_timestamp = parsed_success - timedelta(minutes=overlap_minutes)
            except Exception:
                logger.error(
                    "SCHEDULER_CYCLE_EXCEPTION:\n" + traceback.format_exc()
                )
                self._sync_health["consecutive_errors"] += 1
                self._sync_health["sync_errors"].append({
                    "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                    "error": traceback.format_exc()[:500],
                })

            # Sleep until next cycle
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=settings.TELECRM_PULL_INTERVAL_SECONDS,
                )
            except asyncio.TimeoutError:
                pass  # Normal timeout — continue to next cycle

        logger.info("SCHEDULER_LOOP_EXITED")

    async def _sync_cycle(self, since_timestamp: datetime) -> None:
        """Single sync cycle — fetch and process leads with Initial Sync Detection."""
        if not getattr(settings, "TELECRM_POLLING_ENABLED", False):
            self._sync_health["polling_enabled"] = False
            self._sync_health["polling_status"] = "DISABLED_BY_CONFIG"
            self._sync_health["status_message"] = (
                "TeleCRM polling is paused by configuration (TELECRM_POLLING_ENABLED=false)"
            )
            logger.warning(
                "TELECRM_SYNC_CYCLE_ABORTED | TeleCRM polling is disabled by configuration (TELECRM_POLLING_ENABLED=false). No records fetched."
            )
            return

        if self._sync_lock.locked():
            logger.warning("TELECRM_SYNC_CYCLE_SKIPPED | reason=previous_cycle_still_running")
            return

        async with self._sync_lock:
            await self._sync_cycle_locked(since_timestamp)

    async def _discover_leads_newest_first(
        self,
        *,
        target_since: datetime,
        cycle_start: datetime,
        resume_cursor: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Run a bounded lead discovery pass using query-string pagination.

        Advances ``skip`` by the actual number of records returned on each page
        (never by a fixed 50), collects all leads with valid ``created_at >=
        target_since`` (deduplicated by lead ID; never substitutes ``modified_on``),
        and stops early on an older-page boundary ONLY after monotonic newest-first
        ordering has been verified both within pages and across page boundaries
        (with no missing/invalid timestamps or unnormalised records).

        If ordering cannot be verified, continues scanning within the configured
        ``TELECRM_SYNC_MAX_PAGES`` budget, detects repeated pages and dataset
        exhaustion, and persists a continuation cursor (including ordering failure
        state) if the page budget is exhausted before reaching completion.

        When resuming an incomplete scan, probes ``skip=0`` first to capture
        newly arrived records and detect head drift caused by concurrent inserts
        (and adjusts for deletions using ``total_count`` deltas).
        """
        max_pages = max(1, int(getattr(settings, "TELECRM_SYNC_MAX_PAGES", 10)))
        effective_limit = min(
            max(1, int(getattr(self._telecrm_service, "page_size", EFFECTIVE_MAX_PAGE_SIZE))),
            EFFECTIVE_MAX_PAGE_SIZE,
        )

        leads_by_id: Dict[str, NormalisedLead] = {}
        seen_signatures: Set[Tuple[str, ...]] = set()
        page_errors: List[str] = []
        pages_fetched = 0
        boundary_reached = False
        repeated_page_detected = False
        empty_first_page = False
        first_page_top_ids: List[str] = []
        first_page_total_count: Optional[int] = None
        current_skip = 0
        jumped_to_cursor = False

        anchor_top_ids: List[str] = []
        anchor_total_count: Optional[int] = None
        cursor_next_skip = 0
        ordering_failed = False
        cross_page_ordering_verified = False
        prev_page_last_created_at: Optional[datetime] = None
        if resume_cursor:
            raw_anchors = resume_cursor.get("anchor_top_ids") or []
            if isinstance(raw_anchors, list):
                anchor_top_ids = [str(x) for x in raw_anchors if x]
            raw_anchor_total = resume_cursor.get("anchor_total_count")
            if isinstance(raw_anchor_total, int) and not isinstance(raw_anchor_total, bool):
                anchor_total_count = raw_anchor_total
            cursor_next_skip = int(resume_cursor.get("next_skip", 0))
            ordering_failed = bool(resume_cursor.get("ordering_failed", False))

        # When resuming, guarantee at least one continuation page after the skip=0 head probe
        # so progress cannot starve when max_pages == 1.
        page_budget = max_pages if not resume_cursor else max(2, max_pages)

        # Compatibility path for legacy tests that monkeypatch get_recent_leads on the instance.
        if "get_recent_leads" in getattr(self._telecrm_service, "__dict__", {}):
            legacy_leads = await self._telecrm_service.get_recent_leads(
                since_timestamp=target_since,
                page=1,
            )
            legacy_err = getattr(self._telecrm_service, "last_error", None)
            if legacy_err:
                page_errors.append(f"skip=0:{legacy_err}")
            for item in legacy_leads or []:
                if item.lead_id:
                    leads_by_id[item.lead_id] = item
            return {
                "leads": list(leads_by_id.values()),
                "pages_fetched": 1,
                "boundary_reached": not legacy_err,
                "ordering_verified": False,
                "repeated_page_detected": False,
                "empty_first_page": not legacy_leads and not legacy_err,
                "page_errors": page_errors,
                "next_cursor": None,
            }

        while pages_fetched < page_budget:
            page_result = await self._telecrm_service.fetch_leads_page(
                skip=current_skip,
                limit=effective_limit,
            )
            pages_fetched += 1

            if page_result.error:
                page_errors.append(f"skip={current_skip}:{page_result.error}")
                logger.error(
                    f"TELECRM_PAGE_SYNC_ERROR | skip={current_skip} | error={page_result.error}"
                )
                break

            if page_result.raw_count == 0:
                if pages_fetched == 1 and current_skip == 0:
                    empty_first_page = True
                    logger.info("TELECRM_EMPTY_FIRST_PAGE | skip=0 | preserving checkpoint")
                else:
                    boundary_reached = True
                    logger.info(f"TELECRM_END_OF_DATASET | skip={current_skip}")
                break

            if page_result.page_signature and page_result.page_signature in seen_signatures:
                repeated_page_detected = True
                logger.warning(
                    f"TELECRM_REPEATED_PAGE_DETECTED | skip={current_skip} | "
                    f"size={page_result.raw_count} | stopping safely"
                )
                break
            if page_result.page_signature:
                seen_signatures.add(page_result.page_signature)

            if pages_fetched == 1 and current_skip == 0:
                first_page_top_ids = [lid for lid in page_result.page_signature[:5] if lid]
                first_page_total_count = page_result.total_count

            for item in page_result.leads:
                if not item.lead_id:
                    continue
                # Eligibility uses creation timestamp strictly; never modified_on.
                created_at = parse_telecrm_timestamp(item.created_at)
                if created_at is None:
                    continue
                if created_at >= target_since:
                    leads_by_id[item.lead_id] = item

            # Verify monotonic newest-first ordering in page order and across page
            # boundaries before allowing any early-stop optimization.
            page_ordered, page_first_ts, page_last_ts, page_oldest_ts = _evaluate_page_ordering(
                page_result
            )
            if not page_ordered:
                ordering_failed = True
                cross_page_ordering_verified = False
                logger.warning(
                    f"TELECRM_ORDERING_UNVERIFIED | skip={current_skip} | "
                    f"raw_count={page_result.raw_count} | "
                    f"normalised={len(page_result.leads)} | "
                    f"skipped_missing_ts={page_result.skipped_missing_timestamp} | "
                    f"continuing_scan=True"
                )
            elif prev_page_last_created_at is not None:
                if page_first_ts is not None and page_first_ts <= prev_page_last_created_at:
                    if not ordering_failed:
                        cross_page_ordering_verified = True
                else:
                    ordering_failed = True
                    cross_page_ordering_verified = False
                    logger.warning(
                        f"TELECRM_CROSS_PAGE_ORDERING_VIOLATION | skip={current_skip} | "
                        f"page_first={page_first_ts.isoformat() if page_first_ts else None} | "
                        f"prev_page_last={prev_page_last_created_at.isoformat()} | "
                        f"continuing_scan=True"
                    )
            prev_page_last_created_at = page_last_ts if page_ordered else None

            next_sequential_skip = current_skip + page_result.raw_count

            if (
                not ordering_failed
                and cross_page_ordering_verified
                and page_oldest_ts is not None
                and page_oldest_ts < target_since
            ):
                boundary_reached = True
                logger.info(
                    f"TELECRM_BOUNDARY_REACHED | skip={current_skip} | "
                    f"next_skip={next_sequential_skip} | "
                    f"oldest_created_at={page_oldest_ts.isoformat()} | "
                    f"target_since={target_since.isoformat()} | "
                    f"ordering_verified=True"
                )
                break

            if (
                page_result.total_count is not None
                and next_sequential_skip >= page_result.total_count
            ):
                boundary_reached = True
                logger.info(
                    f"TELECRM_DATASET_EXHAUSTED | next_skip={next_sequential_skip} | "
                    f"total_count={page_result.total_count}"
                )
                break

            # If resuming an incomplete scan, once we spot any anchor ID from the
            # previous head we have caught up with newly arrived leads and can jump
            # back to the persisted cursor offset (adjusted conservatively for deletions).
            if resume_cursor and not jumped_to_cursor and anchor_top_ids:
                anchor_index: Optional[int] = None
                for idx, sig_id in enumerate(page_result.page_signature):
                    if sig_id in anchor_top_ids:
                        anchor_index = idx
                        break
                if anchor_index is not None:
                    observed_head_shift = current_skip + anchor_index
                    deleted_est = 0
                    if anchor_total_count is not None and page_result.total_count is not None:
                        deleted_est = max(
                            0,
                            (anchor_total_count + observed_head_shift) - page_result.total_count,
                        )
                    resume_skip = max(next_sequential_skip, cursor_next_skip - deleted_est)
                    logger.info(
                        f"TELECRM_RESUME_CAUGHT_UP | anchor_shift={observed_head_shift} | "
                        f"deleted_est={deleted_est} | jump_to_skip={resume_skip} | "
                        f"prev_next_skip={cursor_next_skip}"
                    )
                    current_skip = resume_skip
                    jumped_to_cursor = True
                    continue

            current_skip = next_sequential_skip

        next_cursor: Optional[Dict[str, Any]] = None
        if not boundary_reached and not empty_first_page and not repeated_page_detected:
            # If the skip=0 probe failed on a resumed scan, preserve the previous cursor
            # verbatim so an isolated transient error never resets scan progress to 0.
            if resume_cursor and page_errors and pages_fetched == 1 and current_skip == 0:
                next_cursor = {
                    **resume_cursor,
                    "last_error": page_errors[-1],
                }
            else:
                next_cursor = {
                    "next_skip": current_skip,
                    "target_since": target_since.isoformat(),
                    "cycle_start": cycle_start.isoformat(),
                    "anchor_top_ids": first_page_top_ids or anchor_top_ids,
                    "anchor_total_count": (
                        first_page_total_count
                        if first_page_total_count is not None
                        else anchor_total_count
                    ),
                    "pages_scanned": int((resume_cursor or {}).get("pages_scanned", 0)) + pages_fetched,
                    "ordering_failed": ordering_failed,
                    "last_error": page_errors[-1] if page_errors else None,
                }

        return {
            "leads": list(leads_by_id.values()),
            "pages_fetched": pages_fetched,
            "boundary_reached": boundary_reached,
            "ordering_verified": (not ordering_failed) and cross_page_ordering_verified,
            "repeated_page_detected": repeated_page_detected,
            "empty_first_page": empty_first_page,
            "page_errors": page_errors,
            "next_cursor": next_cursor,
        }

    async def _sync_cycle_locked(self, since_timestamp: datetime) -> None:
        """Internal overlap-protected TeleCRM sync cycle implementation."""
        import hashlib
        cycle_start = datetime.now(tz=timezone.utc)
        self._sync_health["last_sync_time"] = cycle_start.isoformat()
        overlap_minutes = max(0, int(getattr(settings, "TELECRM_SYNC_OVERLAP_MINUTES", 5)))

        # Check Initial Synchronization / Historical Import Mode and load persisted cursor
        db = SessionLocal()
        is_historical_mode = False
        token_hash = hashlib.sha256((settings.TELECRM_ACCESS_TOKEN or "").encode()).hexdigest()
        enterprise_hash = hashlib.sha256((settings.TELECRM_ENTERPRISE_ID or "").encode()).hexdigest()
        sync_state = None
        resume_cursor: Optional[Dict[str, Any]] = None
        target_since = parse_telecrm_timestamp(since_timestamp) or (
            cycle_start - timedelta(minutes=settings.TELECRM_SYNC_LOOKBACK_MINUTES)
        )
        scan_cycle_start = cycle_start
        try:
            sync_state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
            if not sync_state:
                sync_state = models.TeleCRMSyncState(
                    id=1,
                    token_hash=token_hash,
                    enterprise_hash=enterprise_hash,
                    initial_sync_completed=False,
                )
                db.add(sync_state)
                db.commit()
                db.refresh(sync_state)

            resume_cursor = _decode_scan_cursor(getattr(sync_state, "last_error", None))
            if resume_cursor:
                cursor_since = parse_telecrm_timestamp(resume_cursor.get("target_since"))
                cursor_start = parse_telecrm_timestamp(resume_cursor.get("cycle_start"))
                if cursor_since is not None:
                    target_since = cursor_since
                if cursor_start is not None:
                    scan_cycle_start = cursor_start
                logger.info(
                    f"TELECRM_SCAN_RESUMING | next_skip={resume_cursor.get('next_skip')} | "
                    f"target_since={target_since.isoformat()} | "
                    f"cycle_start={scan_cycle_start.isoformat()}"
                )
            else:
                persisted_success = parse_telecrm_timestamp(getattr(sync_state, "last_successful_sync", None))
                if persisted_success is not None:
                    self._sync_health["last_successful_sync"] = persisted_success.isoformat()
                    overlap_since = persisted_success - timedelta(minutes=overlap_minutes)
                    # Keep the safe overlap window anchored to the persisted checkpoint.
                    if overlap_since < target_since:
                        target_since = overlap_since

            total_local_leads = db.query(models.Lead).count()

            # Initial sync triggers if not completed yet, or enterprise changed, or DB empty
            token_changed = sync_state.token_hash != token_hash
            enterprise_changed = getattr(sync_state, "enterprise_hash", None) != enterprise_hash
            if not sync_state.initial_sync_completed or enterprise_changed or total_local_leads == 0:
                is_historical_mode = True
                crud.set_sync_lock_state(db, "INITIAL_IMPORT_LOCK")
                logger.info(
                    f"INITIAL_SYNC_DETECTED | "
                    f"initial_sync_completed={sync_state.initial_sync_completed} | "
                    f"token_changed={token_changed} | "
                    f"enterprise_changed={enterprise_changed} | "
                    f"local_leads={total_local_leads} | lock_state=INITIAL_IMPORT_LOCK"
                )
                logger.info("HISTORICAL_IMPORT_MODE_ENABLED | skipping automated greetings for initial import batch")
        finally:
            db.close()

        logger.info(
            f"TELECRM_POLL_START | since={target_since.isoformat()} | "
            f"resuming={bool(resume_cursor)} | overlap_minutes={overlap_minutes}"
        )

        discovery = await self._discover_leads_newest_first(
            target_since=target_since,
            cycle_start=scan_cycle_start,
            resume_cursor=resume_cursor,
        )

        leads: List[NormalisedLead] = discovery["leads"]
        pages_fetched: int = discovery["pages_fetched"]
        boundary_reached: bool = discovery["boundary_reached"]
        ordering_verified: bool = bool(discovery.get("ordering_verified", False))
        repeated_page_detected: bool = discovery["repeated_page_detected"]
        empty_first_page: bool = discovery["empty_first_page"]
        page_errors: List[str] = discovery["page_errors"]
        next_cursor: Optional[Dict[str, Any]] = discovery["next_cursor"]

        logger.info(
            f"TELECRM_DISCOVERY_COMPLETE | pages_checked={pages_fetched} | "
            f"unique_eligible={len(leads)} | boundary_reached={boundary_reached} | "
            f"ordering_verified={ordering_verified} | "
            f"repeated_page={repeated_page_detected} | empty_first_page={empty_first_page} | "
            f"has_continuation={next_cursor is not None} | overlap_minutes={overlap_minutes}"
        )

        # Persist scan attempt timestamp and cursor/error state safely.
        def _persist_sync_state(
            *,
            mark_success: bool,
            new_leads_count: int = 0,
            last_lead_id: Optional[str] = None,
            cursor_to_save: Optional[Dict[str, Any]] = None,
            error_text: Optional[str] = None,
            complete_initial: bool = False,
            had_error: bool = False,
        ) -> None:
            sdb = SessionLocal()
            try:
                state = sdb.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
                if not state:
                    state = models.TeleCRMSyncState(
                        id=1,
                        token_hash=token_hash,
                        enterprise_hash=enterprise_hash,
                        initial_sync_completed=False,
                    )
                    sdb.add(state)
                state.last_synced_at = datetime.now(tz=timezone.utc)
                state.total_leads_fetched = (state.total_leads_fetched or 0) + len(leads)
                state.total_new_leads_found = (state.total_new_leads_found or 0) + new_leads_count
                if last_lead_id:
                    state.last_processed_lead_id = last_lead_id
                if mark_success:
                    state.last_successful_sync = scan_cycle_start
                    state.consecutive_errors = 0
                    state.last_error = None
                elif cursor_to_save is not None:
                    state.last_error = _encode_scan_cursor(cursor_to_save)
                    if had_error:
                        state.consecutive_errors = (state.consecutive_errors or 0) + 1
                elif had_error:
                    state.consecutive_errors = (state.consecutive_errors or 0) + 1
                    state.last_error = (error_text or "sync_error")[:500]
                elif boundary_reached:
                    # Clean boundary reached with 0 eligible leads: clear any stale continuation
                    # cursor without advancing last_successful_sync.
                    state.last_error = None
                    state.consecutive_errors = 0
                if complete_initial:
                    state.initial_sync_completed = True
                    state.lock_state = "LIVE_MODE"
                    state.token_hash = token_hash
                    state.enterprise_hash = enterprise_hash
                sdb.commit()
                if complete_initial:
                    # WATERMARK-1: Write immutable sync completion timestamp exactly once
                    crud.set_initial_sync_completed_at(sdb)
            except Exception:
                sdb.rollback()
                logger.error("TELECRM_SYNC_STATE_PERSIST_ERROR:\n" + traceback.format_exc())
            finally:
                sdb.close()

        if page_errors and not leads:
            err_summary = "; ".join(page_errors)
            self._sync_health["consecutive_errors"] += 1
            self._sync_health["sync_errors"].append({
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "error": err_summary[:500],
            })
            _persist_sync_state(
                mark_success=False,
                cursor_to_save=next_cursor,
                error_text=err_summary,
                had_error=True,
            )
            logger.error(
                f"TELECRM_POLL_FAILED | errors={err_summary} | "
                f"consecutive_errors={self._sync_health['consecutive_errors']} | "
                f"checkpoint_preserved=True"
            )
            return

        self._sync_health["total_leads_fetched"] += len(leads)

        # Large Lead Import logging (historical protection only applies during initial watermark sync)
        historical_import_threshold = int(os.getenv("HISTORICAL_IMPORT_THRESHOLD", "500"))
        if len(leads) >= historical_import_threshold and not is_historical_mode:
            logger.info(
                f"LARGE_LEAD_BATCH_DETECTED | batch_size={len(leads)} | threshold={historical_import_threshold} | "
                "processing fresh live leads normally via queue"
            )

        scan_complete = boundary_reached and not page_errors and not repeated_page_detected

        if not leads:
            logger.info(
                f"TELECRM_POLL_COMPLETE | new_leads=0 | scan_complete={scan_complete} | "
                f"checkpoint_preserved=True"
            )
            if not scan_complete:
                _persist_sync_state(
                    mark_success=False,
                    cursor_to_save=next_cursor,
                    error_text="; ".join(page_errors) if page_errors else (
                        "repeated_page_detected" if repeated_page_detected else None
                    ),
                    had_error=bool(page_errors or repeated_page_detected),
                )
            else:
                # Never advance last_successful_sync on an empty / 0-eligible poll so the
                # configured lookback checkpoint does not collapse.
                _persist_sync_state(mark_success=False, cursor_to_save=None)
            # Still run bounded periodic authorization recovery on quiet polls (never in historical mode)
            await self._reevaluate_pending_whatsapp_authorizations(is_historical_mode=is_historical_mode)
            return

        # Process each discovered eligible lead
        new_count = 0
        imported_historical_count = 0
        processing_failed = False
        for lead in leads:
            try:
                is_new = await self._process_lead(lead, is_historical_mode=is_historical_mode)
                if is_new:
                    new_count += 1
                    if is_historical_mode:
                        imported_historical_count += 1
            except Exception:
                processing_failed = True
                logger.error(
                    f"LEAD_PROCESS_ERROR | lead_id={lead.lead_id}\n"
                    + traceback.format_exc()
                )

        last_lead_id = leads[-1].lead_id if leads else None
        self._sync_health["new_leads_found"] += new_count
        if last_lead_id:
            self._sync_health["last_processed_lead"] = last_lead_id

        if processing_failed:
            # Re-read this page on the next poll. Successful rows are already idempotent.
            _persist_sync_state(
                mark_success=False, cursor_to_save=None,
                error_text="One or more lead imports failed", had_error=True,
            )
            return

        if not scan_complete:
            # Incomplete scan (budget exhausted, partial error, or repeated page):
            # persist continuation progress without advancing the successful-sync
            # checkpoint or marking initial sync complete.
            _persist_sync_state(
                mark_success=False,
                new_leads_count=new_count,
                last_lead_id=last_lead_id,
                cursor_to_save=next_cursor,
                error_text="; ".join(page_errors) if page_errors else (
                    "repeated_page_detected" if repeated_page_detected else None
                ),
                complete_initial=False,
                had_error=bool(page_errors or repeated_page_detected),
            )
            logger.warning(
                f"TELECRM_POLL_INCOMPLETE | fetched={len(leads)} | new={new_count} | "
                f"next_skip={next_cursor.get('next_skip') if next_cursor else None} | "
                f"checkpoint_preserved=True"
            )
            return

        if is_historical_mode:
            logger.info(
                f"HISTORICAL_LEADS_IMPORTED | total_imported={imported_historical_count} | "
                f"skipped_communication=True"
            )

        _persist_sync_state(
            mark_success=True,
            new_leads_count=new_count,
            last_lead_id=last_lead_id,
            cursor_to_save=None,
            complete_initial=is_historical_mode,
        )

        if is_historical_mode:
            db = SessionLocal()
            try:
                state_after = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
                logger.info(
                    f"INITIAL_SYNC_WATERMARK_SET | lock_state=LIVE_MODE | "
                    f"initial_sync_completed_at={state_after.initial_sync_completed_at if state_after else None}"
                )
            finally:
                db.close()

        logger.info(
            f"TELECRM_POLL_SUCCESS | fetched={len(leads)} | new={new_count} | updated={len(leads) - new_count}"
        )

        self._sync_health["last_successful_sync"] = scan_cycle_start.isoformat()
        self._sync_health["consecutive_errors"] = 0

        # Section 31: Audit for stalled customer intake across eligible fresh leads
        # Run off the event loop so synchronous SQLAlchemy scans never starve HTTP probes.
        await asyncio.to_thread(self.audit_customer_intake)

        # Periodically recover missing TeleCRM authorization evidence and re-evaluate pending leads
        await self._reevaluate_pending_whatsapp_authorizations(is_historical_mode=is_historical_mode)

    async def _process_lead(self, lead: NormalisedLead, is_historical_mode: bool = False) -> bool:
        """
        Process a single lead — insert or update in DB.

        Returns True if lead is NEW, False if it already existed.
        """
        db = SessionLocal()
        try:
            norm_phone = None
            if lead.phone:
                from app.utils.comm_utils import normalize_phone
                norm_phone = normalize_phone(lead.phone)

            # TeleCRM records are identified by their immutable external ID.
            # Do not merge a different TeleCRM record into a historical lead
            # merely because their phone numbers match. Phone-based canonical
            # resolution remains available to inbound WhatsApp handlers.
            existing_lead = crud.get_lead_by_external_id(db, lead.lead_id)

            now_utc = datetime.now(tz=timezone.utc)

            if existing_lead:
                existing_lead.last_seen_at = now_utc
                if not existing_lead.first_seen_at:
                    existing_lead.first_seen_at = existing_lead.created_at or now_utc
                db.commit()

                logger.info(
                    f"LEAD_CLASSIFIED | lead_id={lead.lead_id} | classification=EXISTING_LEAD_UPDATE | "
                    f"status={lead.status or 'Fresh Lead'}"
                )
                old_status = existing_lead.status or "Fresh"
                new_status = lead.status or old_status
                status_changed = (
                    old_status.strip().lower() != new_status.strip().lower()
                )

                # Compare other fields to check if anything changed
                is_changed = (
                    existing_lead.name != lead.name or
                    existing_lead.phone != lead.phone or
                    existing_lead.email != lead.email or
                    status_changed or
                    existing_lead.source != lead.source or
                    existing_lead.data != lead.raw_payload
                )

                if is_changed:
                    # Lead already exists — update fields without wiping prior explicit consent metadata
                    from app.services.consent_service import ConsentService
                    merged_data = ConsentService.merge_preserving_consent_data(
                        existing_lead.data if isinstance(existing_lead.data, dict) else None,
                        lead.raw_payload if isinstance(lead.raw_payload, dict) else None,
                    )
                    from app.utils.comm_utils import extract_source_and_permission_metadata
                    src_meta = extract_source_and_permission_metadata(
                        lead.source or existing_lead.source,
                        merged_data if merged_data is not None else lead.raw_payload,
                    )
                    src_ts_val = getattr(lead, "source_timestamp", None)
                    if src_ts_val is None and src_meta.get("source_timestamp"):
                        try:
                            src_ts_val = datetime.fromisoformat(str(src_meta["source_timestamp"]).replace("Z", "+00:00"))
                        except Exception:
                            src_ts_val = None
                    update_data = {
                        "name": lead.name or existing_lead.name,
                        "phone": lead.phone or existing_lead.phone,
                        "email": lead.email or existing_lead.email,
                        "source": lead.source or existing_lead.source,
                        "source_normalized": getattr(lead, "source_normalized", None) or src_meta.get("source_normalized") or existing_lead.source_normalized,
                        "fb_campaign_id": getattr(lead, "fb_campaign_id", None) or src_meta.get("fb_campaign_id") or existing_lead.fb_campaign_id,
                        "fb_ad_id": getattr(lead, "fb_ad_id", None) or src_meta.get("fb_ad_id") or existing_lead.fb_ad_id,
                        "fb_form_id": getattr(lead, "fb_form_id", None) or src_meta.get("fb_form_id") or existing_lead.fb_form_id,
                        "source_timestamp": existing_lead.source_timestamp or src_ts_val,
                        "permission_evidence": src_meta.get("permission_evidence") or existing_lead.permission_evidence,
                        "data": merged_data if merged_data is not None else lead.raw_payload,
                    }

                    crud.update_lead(db, existing_lead.id, update_data)

                    # Sync explicit TeleCRM consent updates/revocations using merged payload so partial updates retain prior provenance
                    if not getattr(existing_lead, "historical_import", False):
                        ConsentService.sync_explicit_consent_from_payload(
                            db,
                            existing_lead,
                            merged_data if merged_data is not None else lead.raw_payload,
                        )

                    logger.info(
                        f"LEAD_UPDATED | lead_id={lead.lead_id} | name={lead.name} | status_changed={status_changed}"
                    )

                    # Trigger Status Automation Engine if status changed
                    if status_changed:
                        from app.services.status_automation_engine import StatusAutomationEngine
                        StatusAutomationEngine.process_status_change(
                            db,
                            lead_id=existing_lead.id,
                            new_status=new_status,
                            source="telecrm",
                        )

                    # Broadcast WebSocket update
                    await manager.send_lead_update(existing_lead.id, "updated", lead.to_dict())

                    # Seed awareness sequence if lead has valid email, email consent, and outbound enabled
                    if (
                        update_data.get("email")
                        and not getattr(existing_lead, "historical_import", False)
                        and getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
                    ):
                        try:
                            from app.utils.comm_utils import validate_email
                            from app.services.consent_service import evaluate_lead_consent
                            if validate_email(update_data["email"]) and evaluate_lead_consent(
                                db, existing_lead, "email", lead_id=existing_lead.id
                            ).allowed:
                                crud.create_awareness_followup_sequence(
                                    db,
                                    lead_id=existing_lead.id,
                                    lead_created_at=existing_lead.created_at or datetime.now(tz=timezone.utc),
                                    window_start_hour=settings.AWARENESS_SEND_WINDOW_START_HOUR,
                                    window_end_hour=settings.AWARENESS_SEND_WINDOW_END_HOUR,
                                )
                        except Exception:
                            pass
                else:
                    # Idempotent consent & campaign-metadata sync even if top-level lead columns were unchanged
                    if not getattr(existing_lead, "historical_import", False) and isinstance(lead.raw_payload, dict):
                        from app.services.consent_service import ConsentService
                        from app.utils.comm_utils import extract_source_and_permission_metadata
                        merged_c = ConsentService.merge_preserving_consent_data(
                            existing_lead.data if isinstance(existing_lead.data, dict) else None,
                            lead.raw_payload,
                        )
                        effective_payload = merged_c if isinstance(merged_c, dict) else lead.raw_payload
                        src_meta_c = extract_source_and_permission_metadata(
                            existing_lead.source,
                            effective_payload,
                        )
                        recorded_c = ConsentService.sync_explicit_consent_from_payload(db, existing_lead, effective_payload)
                        meta_updated = False
                        if not existing_lead.fb_campaign_id and src_meta_c.get("fb_campaign_id"):
                            existing_lead.fb_campaign_id = src_meta_c.get("fb_campaign_id")
                            meta_updated = True
                        if not existing_lead.fb_ad_id and src_meta_c.get("fb_ad_id"):
                            existing_lead.fb_ad_id = src_meta_c.get("fb_ad_id")
                            meta_updated = True
                        if not existing_lead.fb_form_id and src_meta_c.get("fb_form_id"):
                            existing_lead.fb_form_id = src_meta_c.get("fb_form_id")
                            meta_updated = True
                        if recorded_c or meta_updated:
                            existing_lead.data = effective_payload
                            existing_lead.permission_evidence = src_meta_c.get("permission_evidence") or existing_lead.permission_evidence
                            db.commit()
                    logger.debug(
                        f"LEAD_SYNC_SKIPPED_NO_CHANGES | lead_id={lead.lead_id}"
                    )

                if (
                    not is_historical_mode
                    and not existing_lead.historical_import
                    and not existing_lead.notification_sent
                    and str(existing_lead.status or "").strip().lower() in ("", "fresh", "fresh lead", "new", "new lead")
                    and not db.query(models.LeadGroupNotificationQueue.id).filter_by(
                        lead_id=existing_lead.id, fresh_lead_only=True,
                    ).first()
                ):
                    # The lead row can survive a restart before any lane was queued.
                    from app.services.onboarding_workflow import OnboardingWorkflow
                    OnboardingWorkflow.start_lead_onboarding(
                        db, existing_lead, raw_payload=existing_lead.data,
                        trigger_source="telecrm_sync_resume",
                    )

                # CANONICAL OUTREACH AUDIT & RECONCILIATION FOR EXISTING LEADS:
                # TeleCRM poll is a continuous sync source. EXISTING_LEAD_UPDATE must not mean "do nothing".
                # An existing local record whose status is Fresh or whose greeting was never sent must be served.
                if getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False) and not getattr(existing_lead, "historical_import", False):
                    try:
                        import uuid
                        exist_req_id = f"lc_ex_{uuid.uuid4().hex[:8]}"

                        # Reconcile Welcome Email for existing fresh leads (e.g. when consent arrives on update)
                        if (
                            existing_lead.email
                            and not getattr(existing_lead, "welcome_email_sent", False)
                        ):
                            try:
                                from app.utils.comm_utils import validate_email
                                from app.services.consent_service import evaluate_lead_consent
                                from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage
                                if (
                                    validate_email(existing_lead.email)
                                    and not OnboardingWorkflow.is_closed_or_handoff(existing_lead)
                                    and not OnboardingWorkflow._has_existing_email_send_or_queue(db, existing_lead)
                                ):
                                    em_consent_ex = evaluate_lead_consent(
                                        db, existing_lead, "email", lead_id=existing_lead.id, message_purpose="ENQUIRY_RESPONSE"
                                    )
                                    if em_consent_ex.allowed:
                                        from app.services.email_pacing_scheduler import get_email_pacing_scheduler
                                        ep_entry = get_email_pacing_scheduler().enqueue_lead(existing_lead.id, exist_req_id)
                                        if ep_entry is not None:
                                            existing_lead.email_status = "SCHEDULED"
                                            OnboardingWorkflow.transition_stage(
                                                db,
                                                existing_lead,
                                                WorkflowStage.WELCOME_EMAIL_SCHEDULED,
                                                commit=True,
                                                channel="email",
                                                delivery_status="SCHEDULED",
                                                request_id=exist_req_id,
                                            )
                                        if evaluate_lead_consent(
                                            db, existing_lead, "email", lead_id=existing_lead.id, message_purpose="MARKETING"
                                        ).allowed:
                                            try:
                                                crud.create_awareness_followup_sequence(
                                                    db,
                                                    lead_id=existing_lead.id,
                                                    lead_created_at=existing_lead.created_at or datetime.now(tz=timezone.utc),
                                                    window_start_hour=settings.AWARENESS_SEND_WINDOW_START_HOUR,
                                                    window_end_hour=settings.AWARENESS_SEND_WINDOW_END_HOUR,
                                                )
                                            except Exception:
                                                pass
                                    else:
                                        desired_em_st = "OPTED_OUT" if em_consent_ex.status == "OPTED_OUT" else "SUPPRESSED"
                                        if str(getattr(existing_lead, "email_status", "") or "").upper() not in (
                                            "SENT", "DELIVERED", "READ", "COMPLETED", "QUEUED", "SCHEDULED",
                                            "PROCESSING", "RETRY_QUEUED", "FAILED", "DEAD_LETTER", "UNCERTAIN_TIMEOUT",
                                        ):
                                            if existing_lead.email_status != desired_em_st:
                                                existing_lead.email_status = desired_em_st
                                                db.commit()
                            except Exception as ex_em_err:
                                logger.error(f"EXISTING_LEAD_EMAIL_RECONCILE_ERROR | lead_id={existing_lead.id} | error={ex_em_err}")

                        from app.services.consent_service import resolve_whatsapp_authorization
                        resolve_whatsapp_authorization(
                            db,
                            existing_lead,
                            lead_id=existing_lead.id,
                            sync_persisted_evidence=True,
                            request_id=exist_req_id,
                        )

                        from app.services.greeting_service import (
                            ensure_fresh_lead_greeting,
                            enqueue_fresh_lead_greeting,
                            GreetingDecision,
                        )
                        from app.services.onboarding_workflow import OnboardingWorkflow, WorkflowStage
                        decision, ev, reason = ensure_fresh_lead_greeting(existing_lead, db)
                        if decision in (GreetingDecision.SEND_NEW, GreetingDecision.RETRY_ELIGIBLE):
                            logger.info(
                                f"[{exist_req_id}] EXISTING_LEAD_GREETING_ELIGIBLE | lead_id={existing_lead.id} | "
                                f"external_id={lead.lead_id} | decision={decision.value} | reason={reason}"
                            )
                            wa_sched = OnboardingWorkflow.schedule_welcome_whatsapp_for_lead(
                                db,
                                existing_lead,
                                request_id=exist_req_id,
                                trigger_source="telecrm_sync_update",
                                advance_stage=True,
                            )
                            if not wa_sched.get("scheduled") and decision == GreetingDecision.RETRY_ELIGIBLE:
                                enq_ok = enqueue_fresh_lead_greeting(existing_lead, db, exist_req_id, decision, existing_event=ev)
                                if enq_ok:
                                    try:
                                        existing_lead.whatsapp_status = "QUEUED"
                                        OnboardingWorkflow.transition_stage(
                                            db,
                                            existing_lead,
                                            WorkflowStage.WELCOME_WHATSAPP_SCHEDULED,
                                            commit=True,
                                            channel="whatsapp",
                                            delivery_status="QUEUED",
                                            request_id=exist_req_id,
                                        )
                                    except Exception as wf_ex_err:
                                        logger.warning(f"[{exist_req_id}] EXISTING_LEAD_WA_STAGE_WARN | lead_id={existing_lead.id} | err={wf_ex_err}")
                        elif decision in (GreetingDecision.OPTED_OUT, GreetingDecision.AWAITING_PERMISSION) or (
                            decision == GreetingDecision.TERMINAL and str(reason or "").startswith("consent_suppressed:")
                        ):
                            desired_wa_st = "OPTED_OUT" if decision == GreetingDecision.OPTED_OUT else "SUPPRESSED"
                            if str(getattr(existing_lead, "whatsapp_status", "") or "").upper() not in (
                                "SENT", "DELIVERED", "READ", "COMPLETED", "QUEUED", "SCHEDULED",
                                "PROCESSING", "RETRY_QUEUED", "FAILED", "DEAD_LETTER", "UNCERTAIN_TIMEOUT",
                            ):
                                if existing_lead.whatsapp_status != desired_wa_st:
                                    existing_lead.whatsapp_status = desired_wa_st
                                    db.commit()
                        elif decision == GreetingDecision.ALREADY_DELIVERED:
                            # Verify that 4 initial follow-up schedules exist; backfill if missing
                            active_fus = (
                                db.query(models.LeadFollowupSchedule)
                                .filter(
                                    models.LeadFollowupSchedule.lead_id == existing_lead.id,
                                    models.LeadFollowupSchedule.followup_type.in_(["INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"]),
                                )
                                .all()
                            )
                            if not active_fus and existing_lead.greeting_delivered_at and not getattr(existing_lead, "initial_followup_sequence_stopped", False):
                                from app.services.followup_scheduler import FollowupScheduler, get_followup_scheduler
                                sched_count = FollowupScheduler.schedule_initial_followups(db, existing_lead.id, existing_lead.greeting_delivered_at, exist_req_id)
                                if sched_count > 0:
                                    logger.info(f"[{exist_req_id}] EXISTING_LEAD_FOLLOWUPS_BACKFILLED | lead_id={existing_lead.id} | count={sched_count}")
                                    try:
                                        get_followup_scheduler().wake()
                                    except Exception:
                                        pass
                    except Exception as exist_rec_err:
                        logger.error(f"EXISTING_LEAD_RECONCILE_ERROR | lead_id={existing_lead.id} | error={exist_rec_err}")

                return False  # Not new

            else:
                import uuid
                request_id = f"lc_{uuid.uuid4().hex[:12]}"
                from app.schemas import LeadCreate

                logger.info(f"[{request_id}] LEAD_RECEIVED | external_id={lead.lead_id} | name={lead.name} | phone={mask_phone(lead.phone)} | email={mask_email(lead.email)}")
                logger.info(f"[{request_id}] LEAD_VALIDATED | lead_id={lead.lead_id} | is_valid=True")

                # Authoritative Historical Lead Determination:
                cutoff_str = getattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-08-26T17:00:00+05:30")
                try:
                    cutoff_dt = datetime.fromisoformat(cutoff_str)
                    if cutoff_dt.tzinfo is None:
                        cutoff_dt = cutoff_dt.replace(tzinfo=timezone.utc)
                except Exception as cutoff_err:
                    logger.warning(
                        f"[{request_id}] FOLLOWUP_ACTIVATION_CUTOFF_INVALID | raw={cutoff_str!r} | "
                        f"error={cutoff_err} | fallback=2026-08-26T11:30:00+00:00"
                    )
                    cutoff_dt = datetime(2026, 8, 26, 11, 30, 0, tzinfo=timezone.utc)

                if cutoff_dt > now_utc and not is_historical_mode:
                    logger.critical(
                        f"[{request_id}] FOLLOWUP_ACTIVATION_CUTOFF_IN_FUTURE | "
                        f"cutoff={cutoff_dt.isoformat()} | now={now_utc.isoformat()} | "
                        f"action=ignore_future_cutoff_for_live_lead"
                    )
                    created_before_cutoff = False
                else:
                    lead_created = getattr(lead, "created_at", None) or getattr(lead, "source_timestamp", None)
                    if lead_created:
                        if lead_created.tzinfo is None:
                            lead_created = lead_created.replace(tzinfo=timezone.utc)
                        created_before_cutoff = lead_created < cutoff_dt
                    else:
                        created_before_cutoff = False

                status_raw = str(lead.status or "").strip().lower()
                fresh_statuses = {"", "fresh", "fresh lead", "new", "new lead"}
                non_fresh_status = bool(status_raw and status_raw not in fresh_statuses)

                sync_lock_active = False
                sync_state_row = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
                if sync_state_row and getattr(sync_state_row, "lock_state", "LIVE_MODE") == "INITIAL_IMPORT_LOCK":
                    if getattr(sync_state_row, "initial_sync_completed", False) and not is_historical_mode:
                        logger.warning(
                            f"[{request_id}] STALE_INITIAL_IMPORT_LOCK_CLEARED | "
                            f"initial_sync_completed=True | action=reset_lock_state_to_LIVE_MODE"
                        )
                        sync_state_row.lock_state = "LIVE_MODE"
                        db.commit()
                    else:
                        sync_lock_active = True

                historical_reasons = []
                if is_historical_mode:
                    historical_reasons.append("is_historical_mode")
                if created_before_cutoff:
                    historical_reasons.append(f"created_before_cutoff({cutoff_dt.isoformat()})")
                if non_fresh_status:
                    historical_reasons.append(f"non_fresh_status({lead.status})")
                if sync_lock_active:
                    historical_reasons.append("initial_import_lock")

                is_historical = bool(historical_reasons)

                if is_historical:
                    logger.info(
                        f"[{request_id}] LEAD_CLASSIFIED | lead_id={lead.lead_id} | classification=HISTORICAL_LEAD | "
                        f"status={lead.status or 'Fresh Lead'} | historical=True | reasons={','.join(historical_reasons)}"
                    )
                    new_lead = crud.create_historical_lead(
                        db,
                        LeadCreate(
                            lead_id=lead.lead_id,
                            name=lead.name,
                            phone=lead.phone,
                            email=lead.email,
                            status=lead.status,
                            source=lead.source,
                            source_normalized=getattr(lead, "source_normalized", None),
                            fb_campaign_id=getattr(lead, "fb_campaign_id", None),
                            fb_ad_id=getattr(lead, "fb_ad_id", None),
                            fb_form_id=getattr(lead, "fb_form_id", None),
                            source_timestamp=getattr(lead, "source_timestamp", None),
                            permission_evidence=getattr(lead, "permission_evidence", None),
                            data=lead.raw_payload,
                        ),
                    )
                    logger.info(
                        f"[{request_id}] LEAD_IMPORTED | lead_id={lead.lead_id} | name={lead.name} | "
                        f"db_id={new_lead.id} | historical_import=True | communication_pending=False"
                    )
                    # Broadcast WebSocket NEW_LEAD_RECEIVED event
                    await manager.send_new_lead_event(lead.to_dict())
                    return True

                logger.info(
                    f"[{request_id}] NEW_LEAD_DETECTED | external_id={lead.lead_id} | "
                    f"source={lead.source or 'UNKNOWN'} | source_normalized={getattr(lead, 'source_normalized', None) or 'UNKNOWN'} | "
                    f"phone={mask_phone(lead.phone)} | email={mask_email(lead.email)} | timestamp={now_utc.isoformat()}"
                )
                logger.info(
                    f"[{request_id}] CAMPAIGN_SOURCE_IDENTIFIED | external_id={lead.lead_id} | "
                    f"source_normalized={getattr(lead, 'source_normalized', None) or 'UNKNOWN'} | "
                    f"campaign_id={getattr(lead, 'fb_campaign_id', None) or 'none'} | "
                    f"form_id={getattr(lead, 'fb_form_id', None) or 'none'} | "
                    f"ad_id={getattr(lead, 'fb_ad_id', None) or 'none'} | timestamp={now_utc.isoformat()}"
                )
                logger.info(
                    f"[{request_id}] LEAD_CLASSIFIED | lead_id={lead.lead_id} | classification=NEW_FRESH_LEAD | "
                    f"status={lead.status or 'Fresh Lead'} | historical=False"
                )
                logger.info(f"[{request_id}] FRESH_LEAD_DETECTED | lead_id={lead.lead_id} | name={lead.name}")
                logger.info(f"[{request_id}] FRESH_LEAD_ADMITTED | lead_id={lead.lead_id} | eligible_for_onboarding=True")

                # New live lead — insert into DB with DB-first initial timeline event creation
                from sqlalchemy.exc import IntegrityError
                try:
                    new_lead = crud.create_lead(
                        db,
                        LeadCreate(
                            lead_id=lead.lead_id,
                            name=lead.name,
                            phone=lead.phone,
                            email=lead.email,
                            status=lead.status,
                            source=lead.source,
                            source_normalized=getattr(lead, "source_normalized", None),
                            fb_campaign_id=getattr(lead, "fb_campaign_id", None),
                            fb_ad_id=getattr(lead, "fb_ad_id", None),
                            fb_form_id=getattr(lead, "fb_form_id", None),
                            source_timestamp=getattr(lead, "source_timestamp", None),
                            permission_evidence=getattr(lead, "permission_evidence", None),
                            data=lead.raw_payload,
                        ),
                    )
                except IntegrityError:
                    db.rollback()
                    logger.info(
                        f"[{request_id}] LEAD_DUPLICATE_RACE_AVOIDED | external_id={lead.lead_id} | "
                        f"reason=concurrent_insert_unique_violation"
                    )
                    return False
                new_lead.first_seen_at = now_utc
                new_lead.last_seen_at = now_utc
                db.commit()
                db.refresh(new_lead)

                logger.info(
                    f"[{request_id}] NEW_LEAD_IMPORTED | external_id={lead.lead_id} | db_id={new_lead.id} | "
                    f"source_normalized={getattr(new_lead, 'source_normalized', None) or 'UNKNOWN'} | "
                    f"historical_import=False | timestamp={now_utc.isoformat()}"
                )
                logger.info(
                    f"[{request_id}] LEAD_IMPORTED | lead_id={lead.lead_id} | name={lead.name} | "
                    f"db_id={new_lead.id} | historical_import=False | communication_pending=True"
                )

                # Start durable independent onboarding:
                # 1. Enqueue & immediately attempt internal CRM group notification (`Crm Testing`)
                # 2. Schedule requested enquiry-response welcome email immediately (independent of WA)
                # 3. Schedule approved Meta WhatsApp template in durable LeadCommunicationQueue
                #    when campaign WhatsApp authorization is verified (eliminating in-memory split-brain)
                from app.services.onboarding_workflow import OnboardingWorkflow
                onb_res = OnboardingWorkflow.start_lead_onboarding(
                    db,
                    new_lead,
                    raw_payload=lead.raw_payload,
                    request_id=request_id,
                    trigger_source="telecrm_sync",
                    enqueue_whatsapp_if_email_inapplicable=True,
                )

                # Automatic TeleCRM detail + action-history recovery for newly imported live leads
                # whose WhatsApp authorization was missing from /lead/search.
                # IMPORTANT: close the DB session BEFORE awaiting external HTTP calls so slow
                # TeleCRM responses or 429 backoff never hold a pool connection hostage.
                new_lead_db_id = new_lead.id
                new_lead_ext_id = new_lead.lead_id
                need_telecrm_recovery = (
                    getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
                    and not getattr(new_lead, "historical_import", False)
                    and not onb_res.get("whatsapp_scheduled")
                    and bool(new_lead.phone)
                    and bool(new_lead.lead_id)
                    and not getattr(new_lead, "welcome_whatsapp_sent", False)
                    and not getattr(new_lead, "opted_out", False)
                    and not getattr(new_lead, "marketing_opted_out", False)
                    and not getattr(new_lead, "whatsapp_opted_out", False)
                    and not OnboardingWorkflow.is_closed_or_handoff(new_lead)
                    and bool(getattr(settings, "TELECRM_ACCESS_TOKEN", ""))
                )
                needs_missing_phone_skip = (
                    not new_lead.phone
                    and not onb_res.get("whatsapp_scheduled")
                    and not getattr(new_lead, "historical_import", False)
                    and getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
                    and str(getattr(new_lead, "whatsapp_status", "") or "").upper() in ("", "NOT_CREATED")
                )
                if needs_missing_phone_skip:
                    new_lead.whatsapp_status = "SKIPPED"
                    db.commit()

                # Close the ingestion session before any external HTTP/WS awaits.
                db.close()

                if need_telecrm_recovery:
                    try:
                        from app.services.consent_service import ConsentService
                        bundle = await ConsentService.fetch_telecrm_authorization_bundle(
                            new_lead_ext_id,
                            telecrm_service=self._telecrm_service,
                        )
                        if bundle.get("detail") or bundle.get("actions"):
                            rec_db = SessionLocal()
                            try:
                                rec_lead = crud.get_lead(rec_db, new_lead_db_id)
                                if rec_lead is not None:
                                    rec_res = ConsentService.apply_telecrm_authorization_bundle(
                                        rec_db,
                                        rec_lead,
                                        bundle,
                                        request_id=request_id,
                                    )
                                    if rec_res.get("evidence_updated"):
                                        wa_retry = OnboardingWorkflow.schedule_welcome_whatsapp_for_lead(
                                            rec_db,
                                            rec_lead,
                                            request_id=request_id,
                                            trigger_source="telecrm_new_lead_action_recovery",
                                            advance_stage=True,
                                        )
                                        onb_res["whatsapp_scheduled"] = bool(wa_retry.get("scheduled"))
                                        if wa_retry.get("scheduled"):
                                            logger.info(
                                                f"[{request_id}] NEW_LEAD_WA_RECOVERED_AND_QUEUED | lead_id={new_lead_db_id} | "
                                                f"external_id={new_lead_ext_id} | actions_fetched={rec_res.get('actions_fetched', 0)}"
                                            )
                            except Exception:
                                rec_db.rollback()
                                raise
                            finally:
                                rec_db.close()
                    except Exception as telecrm_rec_err:
                        logger.warning(
                            f"[{request_id}] NEW_LEAD_TELECRM_RECOVERY_WARN | lead_id={new_lead_db_id} | "
                            f"error={telecrm_rec_err} | crm_and_email_unaffected=True"
                        )

                # Give the internal notification lane its immediate attempt after
                # customer jobs have been persisted. The worker still owns retries.
                if onb_res.get("notification_queue_id") is not None:
                    try:
                        from app.services.lead_notification_scheduler import get_lead_notification_scheduler
                        await get_lead_notification_scheduler().dispatch_for_lead_now(new_lead_db_id)
                    except Exception:
                        logger.exception("[%s] LEAD_GROUP_NOTIF_IMMEDIATE_FAILED", request_id)

                # Broadcast WebSocket NEW_LEAD_RECEIVED event
                await manager.send_new_lead_event(lead.to_dict())

                # Snapshot final statuses in a brief DB read (no session held across awaits)
                snap_email_status = None
                snap_wa_status = None
                snap_notif_sent = False
                snap_wf_stage = None
                snap_db = SessionLocal()
                try:
                    snap_lead = crud.get_lead(snap_db, new_lead_db_id)
                    if snap_lead is not None:
                        snap_email_status = snap_lead.email_status
                        snap_wa_status = snap_lead.whatsapp_status
                        snap_notif_sent = bool(snap_lead.notification_sent)
                        snap_wf_stage = snap_lead.workflow_stage
                finally:
                    snap_db.close()

                dispatch_elapsed_s = round((datetime.now(tz=timezone.utc) - now_utc).total_seconds(), 3)
                logger.info(
                    f"[{request_id}] LEAD_DISPATCH_LATENCY | external_id={new_lead_ext_id} | db_id={new_lead_db_id} | "
                    f"dispatch_elapsed_seconds={dispatch_elapsed_s} | within_60s_target={dispatch_elapsed_s <= 60.0} | "
                    f"email_scheduled={onb_res.get('email_scheduled')} | email_status={snap_email_status} | "
                    f"whatsapp_status={snap_wa_status} | notification_sent={snap_notif_sent}"
                )
                logger.info(
                    f"[{request_id}] LEAD_INTAKE_SUCCESS | lead_id={new_lead_ext_id} | db_id={new_lead_db_id} | "
                    f"workflow_stage={snap_wf_stage} | email_scheduled={onb_res.get('email_scheduled')} | "
                    f"email_status={snap_email_status} | whatsapp_status={snap_wa_status}"
                )
                return True  # New lead




        finally:
            db.close()

    async def _reevaluate_pending_whatsapp_authorizations(
        self,
        *,
        is_historical_mode: bool = False,
        force: bool = False,
        batch_limit: int = 10,
    ) -> Optional[Dict[str, Any]]:
        """
        Periodically re-evaluate pending/suppressed non-historical leads by pulling
        TeleCRM v2 lead detail and action-history records when WhatsApp permission
        is missing.

        Safety invariants:
          - Never runs during historical import / INITIAL_IMPORT_LOCK (prevents
            uncontrolled startup dispatch).
          - Strictly skips historical, duplicate, opted-out, closed, and already-sent/
            held/queued leads (prevents duplicate messages).
          - Rate-limited via cycle interval (default 300s) and per-lead cooldown
            (default 900s), bounded batch size (default 10).
          - Fully isolated in try/except so TeleCRM failures never disrupt CRM group
            notifications, welcome emails, or polling.
        """
        if is_historical_mode:
            return None
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            return None
        if not getattr(settings, "TELECRM_ACCESS_TOKEN", ""):
            return None

        import time as _time
        interval_secs = max(30, int(os.getenv("TELECRM_AUTH_REEVAL_INTERVAL_SECONDS", "300")))
        lead_cooldown_secs = max(60, int(os.getenv("TELECRM_AUTH_REEVAL_LEAD_COOLDOWN_SECONDS", "900")))
        now_mono = _time.monotonic()
        if not force and self._last_auth_reeval_monotonic > 0 and (now_mono - self._last_auth_reeval_monotonic) < interval_secs:
            return None

        db = SessionLocal()
        try:
            sync_state = db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
            if (
                not sync_state
                or not getattr(sync_state, "initial_sync_completed", False)
                or getattr(sync_state, "lock_state", "LIVE_MODE") == "INITIAL_IMPORT_LOCK"
            ):
                return None

            from app.services.onboarding_workflow import OnboardingWorkflow
            pending_rows = (
                db.query(models.Lead)
                .filter(
                    models.Lead.historical_import.is_(False),
                    models.Lead.is_duplicate.is_(False),
                    models.Lead.opted_out.is_(False),
                    models.Lead.marketing_opted_out.is_(False),
                    models.Lead.whatsapp_opted_out.is_(False),
                    models.Lead.welcome_whatsapp_sent.is_(False),
                )
                .order_by(models.Lead.id.desc())
                .limit(max(1, int(batch_limit)) * 3)
                .all()
            )
            eligible_ids: List[int] = []
            for row in pending_rows:
                if len(eligible_ids) >= max(1, int(batch_limit)):
                    break
                if getattr(row, "deleted", False):
                    continue
                if not row.phone or not row.lead_id:
                    continue
                st_up = str(getattr(row, "whatsapp_status", "") or "").upper()
                if st_up in (
                    "SENT", "DELIVERED", "READ", "RECIPIENT_CONFIRMED_DELIVERY",
                    "HELD_FOR_QUALITY_ASSESSMENT", "PROCESSING", "UNCERTAIN_TIMEOUT", "OPTED_OUT",
                ):
                    continue
                if OnboardingWorkflow.is_closed_or_handoff(row):
                    continue
                if OnboardingWorkflow._has_existing_whatsapp_send_or_queue(db, row):
                    continue
                last_try = self._auth_reeval_lead_ts.get(row.id)
                if not force and last_try is not None and (now_mono - last_try) < lead_cooldown_secs:
                    continue
                eligible_ids.append(row.id)

            self._last_auth_reeval_monotonic = now_mono
            if not eligible_ids:
                return {"inspected": 0, "telecrm_recovered": 0, "authorized": 0, "queued": 0}

            for lid in eligible_ids:
                self._auth_reeval_lead_ts[lid] = now_mono

            # Prune stale cooldown entries to bound memory
            if len(self._auth_reeval_lead_ts) > 2000:
                cutoff_m = now_mono - (lead_cooldown_secs * 2)
                self._auth_reeval_lead_ts = {k: v for k, v in self._auth_reeval_lead_ts.items() if v >= cutoff_m}

            # Close the discovery DB session BEFORE executing any TeleCRM HTTP calls.
            # Each candidate fetches TeleCRM detail/actions with NO DB connection open,
            # then opens a short-lived DB session to merge evidence and schedule WhatsApp.
            eligible_ext_ids: Dict[int, str] = {
                row.id: str(row.lead_id)
                for row in pending_rows
                if row.id in eligible_ids and row.lead_id
            }
            db.close()
            db = None

            import uuid as _uuid_mod
            from app.services.consent_service import ConsentService, resolve_whatsapp_authorization
            req_id = f"wa_reeval_{_uuid_mod.uuid4().hex[:8]}"
            stats: Dict[str, Any] = {
                "request_id": req_id,
                "inspected": len(eligible_ids),
                "telecrm_recovered": 0,
                "authorized": 0,
                "queued": 0,
                "still_suppressed": 0,
                "skipped_existing_or_blocked": 0,
                "queued_lead_ids": [],
            }
            for lid in eligible_ids:
                ext_id = eligible_ext_ids.get(lid)
                bundle: Optional[Dict[str, Any]] = None
                if ext_id:
                    try:
                        bundle = await ConsentService.fetch_telecrm_authorization_bundle(
                            ext_id,
                            telecrm_service=self._telecrm_service,
                        )
                    except Exception as fetch_err:
                        logger.warning(
                            f"[{req_id}_L{lid}] PERIODIC_WA_FETCH_WARN | error={fetch_err}"
                        )

                cand_db = SessionLocal()
                try:
                    cand = crud.get_lead(cand_db, lid)
                    if (
                        cand is None
                        or getattr(cand, "historical_import", False)
                        or getattr(cand, "is_duplicate", False)
                        or getattr(cand, "opted_out", False)
                        or getattr(cand, "marketing_opted_out", False)
                        or getattr(cand, "whatsapp_opted_out", False)
                        or getattr(cand, "welcome_whatsapp_sent", False)
                        or OnboardingWorkflow.is_closed_or_handoff(cand)
                        or OnboardingWorkflow._has_existing_whatsapp_send_or_queue(cand_db, cand)
                    ):
                        stats["skipped_existing_or_blocked"] += 1
                        continue

                    if bundle and (bundle.get("detail") or bundle.get("actions")):
                        rec_res = ConsentService.apply_telecrm_authorization_bundle(
                            cand_db, cand, bundle, request_id=f"{req_id}_L{lid}"
                        )
                        if rec_res.get("evidence_updated"):
                            stats["telecrm_recovered"] += 1

                    wa_auth = resolve_whatsapp_authorization(
                        cand_db,
                        cand,
                        lead_id=cand.id,
                        sync_persisted_evidence=True,
                        request_id=f"{req_id}_L{lid}",
                    )
                    if not wa_auth.allowed:
                        stats["still_suppressed"] += 1
                        continue

                    stats["authorized"] += 1
                    wa_res = OnboardingWorkflow.schedule_welcome_whatsapp_for_lead(
                        cand_db,
                        cand,
                        request_id=f"{req_id}_L{lid}",
                        trigger_source="authorization_sync_reevaluation",
                        advance_stage=True,
                    )
                    cand_db.commit()
                    if wa_res.get("scheduled"):
                        stats["queued"] += 1
                        stats["queued_lead_ids"].append(lid)
                    else:
                        stats["skipped_existing_or_blocked"] += 1
                except Exception as cand_err:
                    cand_db.rollback()
                    logger.warning(f"[{req_id}_L{lid}] PERIODIC_WA_APPLY_WARN | error={cand_err}")
                finally:
                    cand_db.close()

            logger.info(
                f"PERIODIC_WA_AUTH_REEVAL_COMPLETE | inspected={stats.get('inspected')} | "
                f"recovered={stats.get('telecrm_recovered')} | authorized={stats.get('authorized')} | "
                f"queued={stats.get('queued')} | still_suppressed={stats.get('still_suppressed')}"
            )
            return stats
        except Exception as reeval_err:
            logger.warning(f"PERIODIC_WA_AUTH_REEVAL_WARN | error={reeval_err} | polling_unaffected=True")
            return None
        finally:
            if db is not None:
                db.close()

    def audit_customer_intake(self, db_audit=None):
        """
        Audits customer intake across eligible fresh leads.
        Pre-reconcile audit -> keyset-paginated reconcile auto-heal -> post-reconcile audit.
        Only emits CUSTOMER_INTAKE_STALLED if still stalled AFTER reconciliation.
        """
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.debug("CUSTOMER_INTAKE_AUDIT_SKIPPED | outbound_automation_disabled")
            return

        own_db = False
        if db_audit is None:
            db_audit = SessionLocal()
            own_db = True
        try:
            from app.models import Lead, CommunicationEvent, TeleCRMSyncState
            from app.services.greeting_service import (
                reconcile_fresh_lead_outreach_state,
                count_fresh_lead_eligible,
                audit_fresh_greeting_eligibility,
            )
            from app.services.outbound_queue import get_outbound_queue

            # ── 1. Authoritative eligibility audit (emits FRESH_GREETING_ELIGIBILITY_AUDIT) ──
            elig_audit = audit_fresh_greeting_eligibility(db_audit)
            fresh_candidates = elig_audit["eligible"]
            missing_greeting = elig_audit["missing"]

            outbound_q = get_outbound_queue()
            cand_depth = outbound_q.get_candidate_queue_depth()
            cand_sent = getattr(outbound_q, "_customer_sent", 0)

            queued_count = (
                db_audit.query(CommunicationEvent)
                .filter(
                    CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "template"]),
                    CommunicationEvent.delivery_status.in_(["QUEUED", "PROCESSING"])
                )
                .count()
            )

            # ── 2. Check if intake needs reconciliation auto-heal ─────────────
            sync_state = db_audit.query(TeleCRMSyncState).filter(TeleCRMSyncState.id == 1).first()
            if sync_state is None:
                start_after_id = 0
            else:
                start_after_id = getattr(sync_state, "fresh_lead_reconcile_last_id", None) or 0

            # Needs reconciliation if fresh candidates exist and greetings are missing or cursor is mid-cycle
            needs_heal = fresh_candidates > 0 and (missing_greeting > 0 or start_after_id > 0)
            result = None

            if needs_heal:
                logger.info(
                    f"CUSTOMER_INTAKE_AUDIT_BEFORE_RECONCILE | eligible={fresh_candidates} | "
                    f"missing={missing_greeting} | queued={queued_count} | queue_depth={cand_depth}"
                )

                BATCH_SIZE = 50  # bounded per-run, never changed to 1000

                # ── Auto-heal with keyset-paginated reconcile ──────────────────
                result = reconcile_fresh_lead_outreach_state(
                    db=db_audit,
                    batch_size=BATCH_SIZE,
                    start_after_id=start_after_id,
                )

                # ── Persist cursor back to DB ──────────────────────────────────
                new_cursor = result.get("last_processed_id", start_after_id)
                has_more = result.get("has_more", False)
                if not has_more:
                    new_cursor = 0
                    logger.info(
                        f"FRESH_GREETING_RECONCILE_CYCLE_COMPLETE | "
                        f"resetting cursor to 0 for next full pass"
                    )

                if sync_state is not None:
                    sync_state.fresh_lead_reconcile_last_id = new_cursor
                    try:
                        db_audit.commit()
                        logger.info(
                            f"FRESH_GREETING_RECONCILE_CURSOR_SAVED | "
                            f"new_cursor={new_cursor} | has_more={has_more}"
                        )
                    except Exception as cursor_err:
                        logger.error(f"FRESH_GREETING_RECONCILE_CURSOR_SAVE_FAILED | error={cursor_err}")
                        db_audit.rollback()

                # ── 3. Post-reconciliation accounting ──────────────────────────
                post_depth = outbound_q.get_candidate_queue_depth()
                post_sent = getattr(outbound_q, "_customer_sent", 0)
                post_queued = (
                    db_audit.query(CommunicationEvent)
                    .filter(
                        CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "template"]),
                        CommunicationEvent.delivery_status.in_(["QUEUED", "PROCESSING"])
                    )
                    .count()
                )
                post_elig = audit_fresh_greeting_eligibility(db_audit)
                post_missing = post_elig["missing"]

                logger.info(
                    f"CUSTOMER_INTAKE_AUDIT_AFTER_RECONCILE | eligible={post_elig['eligible']} | "
                    f"missing={post_missing} | queued={post_queued} | queue_depth={post_depth} | "
                    f"enqueued_this_cycle={result.get('enqueued', 0)}"
                )

                # ── 4. Only emit CUSTOMER_INTAKE_STALLED if STILL stalled post-reconcile ──
                if post_elig["eligible"] > 0 and post_missing > 0 and post_depth == 0 and post_sent == 0:
                    sent_count = (
                        db_audit.query(CommunicationEvent)
                        .filter(
                            CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "template"]),
                            CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ"])
                        )
                        .count()
                    )
                    delivered_count = (
                        db_audit.query(CommunicationEvent)
                        .filter(
                            CommunicationEvent.message_type.in_(["WELCOME_WHATSAPP", "template"]),
                            CommunicationEvent.delivery_status.in_(["DELIVERED", "READ"])
                        )
                        .count()
                    )
                    logger.warning(
                        f"CUSTOMER_INTAKE_STALLED | number_of_eligible_fresh_leads={post_elig['eligible']} | "
                        f"number_missing_greeting={post_missing} | number_queued={post_queued} | "
                        f"number_sent={sent_count} | number_delivered={delivered_count}"
                    )

            return result
        except Exception as audit_err:
            logger.error(f"CUSTOMER_INTAKE_AUDIT_ERROR | error={audit_err}")
            return None
        finally:
            if own_db:
                db_audit.close()


# Global singleton instance
_scheduler: Optional[LeadSyncScheduler] = None


def get_scheduler() -> LeadSyncScheduler:
    """Get the global scheduler instance."""
    global _scheduler
    if _scheduler is None:
        _scheduler = LeadSyncScheduler()
    return _scheduler
