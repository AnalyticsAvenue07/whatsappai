"""
catchup.py — Operator API Endpoints for Catch-Up Campaign.

Provides:
- GET & POST /catchup-campaign/dry-run : Non-mutating evaluation of eligible leads with template previews.
- POST /catchup-campaign/execute : Controlled batch execution requiring confirm=True and CATCHUP_CAMPAIGN_ENABLED=True.
- GET /catchup-campaign/status : Health and switch configuration status.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.services.business_hours import IST
from app.services.catchup_campaign_service import (
    CAMPAIGN_START_DATE_IST,
    DEFAULT_CAMPAIGN_ID,
    CatchupCampaignService,
)
from app.services.outbound_queue import get_outbound_queue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/catchup-campaign", tags=["catchup-campaign"])


class DryRunRequest(BaseModel):
    campaign_id: str = Field(default=DEFAULT_CAMPAIGN_ID)
    limit: Optional[int] = Field(default=None, description="Optional cap on leads evaluated")


class ExecuteRequest(BaseModel):
    campaign_id: str = Field(default=DEFAULT_CAMPAIGN_ID)
    batch_size: int = Field(default=10, ge=1, le=100, description="Number of eligible leads to enqueue")
    confirm: bool = Field(default=False, description="Must be explicitly set to True by operator")


@router.get("/status")
def get_campaign_status() -> Dict[str, Any]:
    """Inspect current switch states, start date, and queue stats."""
    q = get_outbound_queue()
    q_stats = q.get_stats() if hasattr(q, "get_stats") else {}
    return {
        "campaign_start_date_ist": CAMPAIGN_START_DATE_IST.strftime("%Y-%m-%d %H:%M:%S IST"),
        "CATCHUP_CAMPAIGN_ENABLED": settings.CATCHUP_CAMPAIGN_ENABLED,
        "OUTBOUND_AUTOMATION_ENABLED": settings.OUTBOUND_AUTOMATION_ENABLED,
        "COMMUNICATION_INTERVAL_MINUTES": getattr(settings, "COMMUNICATION_INTERVAL_MINUTES", 5),
        "queue_stats": q_stats,
    }


@router.get("/dry-run")
def run_dry_run_get(
    campaign_id: str = Query(default=DEFAULT_CAMPAIGN_ID),
    limit: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Execute non-mutating dry run evaluation via GET."""
    summary = CatchupCampaignService.run_dry_run(db, campaign_id=campaign_id, limit=limit)
    return summary.to_dict()


@router.post("/dry-run")
def run_dry_run_post(
    req: DryRunRequest,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Execute non-mutating dry run evaluation via POST."""
    summary = CatchupCampaignService.run_dry_run(db, campaign_id=req.campaign_id, limit=req.limit)
    return summary.to_dict()


@router.post("/execute")
def execute_campaign_endpoint(
    req: ExecuteRequest,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Execute catch-up campaign for a controlled batch.
    Fails closed if confirm != True or CATCHUP_CAMPAIGN_ENABLED != True.
    """
    if not req.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Operator confirmation required: 'confirm' must be explicitly True.",
        )

    if not settings.CATCHUP_CAMPAIGN_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Execution blocked: CATCHUP_CAMPAIGN_ENABLED is false in configuration. "
                "Set CATCHUP_CAMPAIGN_ENABLED=true in backend environment before executing."
            ),
        )

    try:
        result = CatchupCampaignService.execute_campaign(
            db=db,
            campaign_id=req.campaign_id,
            batch_size=req.batch_size,
            confirm=req.confirm,
        )
        return result
    except ValueError as val_err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(val_err))
    except Exception as exc:
        logger.error(f"CATCHUP_EXECUTION_ERROR | error={exc}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


@router.get("/recovery-audit")
def recovery_audit_endpoint(
    campaign_id: Optional[str] = Query(default=None, description="Optional campaign ID filter"),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Read-only audit of queued catch-up events in communication_events table.
    Reports eligible queued event IDs and exclusion reasons without sending anything.
    """
    try:
        audit_result = CatchupCampaignService.audit_recovery(db=db, campaign_id=campaign_id)
        return audit_result
    except Exception as exc:
        logger.error(f"CATCHUP_RECOVERY_AUDIT_ERROR | error={exc}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


@router.post("/recover")
async def recover_campaign_endpoint(
    req: ExecuteRequest,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Recover queued catch-up tasks from PostgreSQL into backend OutboundQueue.
    Requires confirm=True and CATCHUP_CAMPAIGN_ENABLED=True.
    """
    if not req.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Operator confirmation required: 'confirm' must be explicitly True.",
        )

    if not settings.CATCHUP_CAMPAIGN_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Recovery blocked: CATCHUP_CAMPAIGN_ENABLED is false in configuration. "
                "Set CATCHUP_CAMPAIGN_ENABLED=true in backend environment before recovering."
            ),
        )

    try:
        outbound_q = get_outbound_queue()
        result = await outbound_q.recover_catchup_campaign_tasks(
            campaign_id=req.campaign_id,
            limit=req.batch_size,
        )
        return result
    except ValueError as val_err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(val_err))
    except Exception as exc:
        logger.error(f"CATCHUP_RECOVERY_ERROR | error={exc}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))
