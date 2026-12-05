"""
TeleCRM Sync API Router.

Endpoints:
  - GET /telecrm/status → Sync scheduler health and metrics
"""

from __future__ import annotations

from fastapi import APIRouter

from app.schemas import TeleCRMSyncStatus
from app.services.lead_sync_scheduler import get_scheduler

router = APIRouter(prefix="/telecrm", tags=["telecrm"])


@router.get(
    "/status",
    response_model=TeleCRMSyncStatus,
    summary="TeleCRM Sync Status",
    description=(
        "Returns health metrics and status of the TeleCRM polling scheduler. "
        "Shows last sync time, leads fetched, errors, and scheduler state."
    ),
)
async def get_telecrm_status() -> TeleCRMSyncStatus:
    """
    Get current TeleCRM sync scheduler status.

    Returns:
        TeleCRMSyncStatus: Health metrics including:
          - scheduler_running: Whether the scheduler is active
          - last_sync_time: ISO timestamp of last poll attempt
          - last_successful_sync: ISO timestamp of last successful poll
          - total_leads_fetched: Total leads retrieved from TeleCRM
          - new_leads_found: Number of new leads (not already in DB)
          - last_processed_lead: Lead ID of most recently processed lead
          - sync_errors: List of recent sync errors (last 10)
          - consecutive_errors: Number of consecutive failed polls
          - sync_interval_seconds: Poll interval configured in settings
    """
    scheduler = get_scheduler()
    status_dict = scheduler.get_sync_status()

    return TeleCRMSyncStatus(**status_dict)
