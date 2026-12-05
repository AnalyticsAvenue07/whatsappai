"""
historical_telecrm_campaign.py — Authenticated Admin API Router for the
Historical TeleCRM Outreach Campaign (`telecrm_historical_20261106_20261128`).

All endpoints fail closed unless valid admin credentials are provided via
`X-Admin-Secret` or `Authorization: Bearer <secret>`.
"""

from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.services.historical_telecrm_campaign_service import (
    DEFAULT_HISTORICAL_CAMPAIGN_ID,
    HistoricalTeleCRMCampaignService,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/historical-telecrm-campaign",
    tags=["historical-telecrm-campaign"],
)

_DEFAULT_ADMIN_PLACEHOLDER = "change-me-admin-secret"
_DEFAULT_SECRET_PLACEHOLDER = "change-me-in-production"


def _resolve_configured_admin_secret() -> Optional[str]:
    """
    Resolve the active admin secret from ADMIN_SECRET or SECRET_KEY.
    Never accepts insecure placeholder defaults.
    """
    admin_secret = (os.getenv("ADMIN_SECRET") or getattr(settings, "ADMIN_SECRET", "") or "").strip()
    if admin_secret and admin_secret != _DEFAULT_ADMIN_PLACEHOLDER:
        return admin_secret

    secret_key = (os.getenv("SECRET_KEY") or getattr(settings, "SECRET_KEY", "") or "").strip()
    if secret_key and secret_key != _DEFAULT_SECRET_PLACEHOLDER:
        return secret_key

    return None


def require_historical_campaign_admin(
    x_admin_secret: Optional[str] = Header(None, alias="X-Admin-Secret"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
) -> str:
    """
    Enforce authentication and authorization for all historical campaign admin routes.
    """
    expected = _resolve_configured_admin_secret()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin authentication secret is not configured; endpoint access denied.",
        )

    provided = (x_admin_secret or "").strip()
    if not provided and authorization:
        auth_parts = authorization.strip().split(" ", 1)
        if len(auth_parts) == 2 and auth_parts[0].lower() == "bearer":
            provided = auth_parts[1].strip()

    if not provided:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin authentication required via X-Admin-Secret or Bearer token.",
        )

    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid admin credentials.",
        )

    return "admin"


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------

class DryRunRequest(BaseModel):
    campaign_id: Optional[str] = Field(default=None)
    include_lead_details: bool = Field(default=True)


class StartCampaignRequest(BaseModel):
    campaign_id: Optional[str] = Field(default=None)
    confirm: bool = Field(default=False, description="Must be explicitly True to start campaign.")
    channels: Optional[List[str]] = Field(
        default=None,
        description="Optional subset of ['crm_group', 'email', 'whatsapp']. Defaults to all 3.",
    )


class CampaignControlRequest(BaseModel):
    campaign_id: Optional[str] = Field(default=None)
    confirm: bool = Field(default=False)


class OptOutRequest(BaseModel):
    lead_id: int
    opt_out_type: str = Field(default="marketing", description="'marketing' or 'all'")
    reason: Optional[str] = Field(default=None)


class RecordConsentRequest(BaseModel):
    lead_id: int
    channel: str = Field(..., description="'email' or 'whatsapp'")
    consent_granted: bool
    consent_source: str = Field(..., min_length=1)
    consent_timestamp: datetime
    evidence_reference: Optional[str] = Field(default=None)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/status")
def get_campaign_status(
    campaign_id: Optional[str] = Query(default=None),
    _admin: str = Depends(require_historical_campaign_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    return HistoricalTeleCRMCampaignService.get_status_summary(db=db, campaign_id=campaign_id)


@router.get("/dry-run")
async def dry_run_get(
    campaign_id: Optional[str] = Query(default=None),
    include_lead_details: bool = Query(default=True),
    _admin: str = Depends(require_historical_campaign_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    return await HistoricalTeleCRMCampaignService.run_dry_run(
        db=db,
        campaign_id=campaign_id,
        include_lead_details=include_lead_details,
    )


@router.post("/dry-run")
async def dry_run_post(
    req: DryRunRequest = DryRunRequest(),
    _admin: str = Depends(require_historical_campaign_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    return await HistoricalTeleCRMCampaignService.run_dry_run(
        db=db,
        campaign_id=req.campaign_id,
        include_lead_details=req.include_lead_details,
    )


@router.get("/preview")
def get_message_previews(
    _admin: str = Depends(require_historical_campaign_admin),
) -> Dict[str, Any]:
    return HistoricalTeleCRMCampaignService.build_message_previews()


@router.post("/start")
async def start_campaign(
    req: StartCampaignRequest,
    admin_id: str = Depends(require_historical_campaign_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    if not req.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation required: set confirm=true.",
        )
    if not getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Campaign execution blocked: HISTORICAL_TELECRM_CAMPAIGN_ENABLED is false.",
        )

    try:
        return await HistoricalTeleCRMCampaignService.start_campaign(
            db=db,
            campaign_id=req.campaign_id,
            confirm=req.confirm,
            started_by=admin_id,
            channels=req.channels,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_412_PRECONDITION_FAILED, detail=str(exc))


@router.post("/pause")
def pause_campaign(
    req: CampaignControlRequest = CampaignControlRequest(),
    _admin: str = Depends(require_historical_campaign_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    return HistoricalTeleCRMCampaignService.pause_campaign(db=db, campaign_id=req.campaign_id)


@router.post("/resume")
def resume_campaign(
    req: CampaignControlRequest,
    _admin: str = Depends(require_historical_campaign_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    if not req.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation required: set confirm=true.",
        )
    if not getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Campaign resume blocked: HISTORICAL_TELECRM_CAMPAIGN_ENABLED is false.",
        )
    try:
        return HistoricalTeleCRMCampaignService.resume_campaign(
            db=db,
            campaign_id=req.campaign_id,
            confirm=req.confirm,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/cancel")
def cancel_campaign(
    req: CampaignControlRequest = CampaignControlRequest(),
    _admin: str = Depends(require_historical_campaign_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    return HistoricalTeleCRMCampaignService.cancel_campaign(db=db, campaign_id=req.campaign_id)


@router.get("/events")
def list_campaign_events(
    campaign_id: Optional[str] = Query(default=None),
    channel: Optional[str] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    lead_id: Optional[int] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _admin: str = Depends(require_historical_campaign_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    return HistoricalTeleCRMCampaignService.list_events(
        db=db,
        campaign_id=campaign_id,
        channel=channel,
        status_filter=status_filter,
        lead_id=lead_id,
        limit=limit,
        offset=offset,
    )


@router.get("/audit")
def audit_campaign(
    campaign_id: Optional[str] = Query(default=None),
    _admin: str = Depends(require_historical_campaign_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    return HistoricalTeleCRMCampaignService.get_recovery_audit(db=db, campaign_id=campaign_id)


@router.post("/opt-out")
def opt_out_lead(
    req: OptOutRequest,
    _admin: str = Depends(require_historical_campaign_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    try:
        return HistoricalTeleCRMCampaignService.record_opt_out(
            db=db,
            lead_id=req.lead_id,
            opt_out_type=req.opt_out_type,
            reason=req.reason,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/consent")
def record_lead_consent(
    req: RecordConsentRequest,
    admin_id: str = Depends(require_historical_campaign_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    try:
        rec = HistoricalTeleCRMCampaignService.record_consent(
            db=db,
            lead_id=req.lead_id,
            channel=req.channel,
            consent_granted=req.consent_granted,
            consent_source=req.consent_source,
            consent_timestamp=req.consent_timestamp,
            evidence_reference=req.evidence_reference,
            recorded_by=admin_id,
        )
        return {
            "id": rec.id,
            "lead_id": rec.lead_id,
            "channel": rec.channel,
            "consent_granted": rec.consent_granted,
            "consent_source": rec.consent_source,
            "consent_timestamp": rec.consent_timestamp.isoformat(),
            "evidence_reference": rec.evidence_reference,
        }
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
