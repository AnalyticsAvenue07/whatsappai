"""
whatsapp_failures.py — WhatsApp Message Failure Analytics API.

Provides paginated, searchable endpoints for monitoring leads whose WhatsApp
messages were rejected or blocked by Meta's Cloud API.

Classification is based on the existing provider_error_classifier.py
ProviderErrorCategory enum and the data already stored in communication_events
by _dispatch_status_update() in whatsapp_cloud.py.

Categories shown on the Failures page (confirmed Meta/WhatsApp rejections):
  RECIPIENT_SPECIFIC      — 131026, 131030, 131049, 133010, etc.
  PERMANENT               — 131047 (24h window), 131051
  TEMPLATE_CONFIGURATION  — 132000, 132001, 132005, 132007, 132012
  AUTH_CONFIGURATION      — 131031, 131057, 401, 403
  RATE_LIMIT              — 131056, 132015, 429

Categories NOT shown as "confirmed Meta failures" (technical/transient):
  RETRYABLE               — Transient network/server errors (retryable)
  UNKNOWN_PROVIDER_ERROR  — Ambiguous; no confirmed Meta rejection evidence

A record is included in the failures list when ALL of the following hold:
  1. channel = 'whatsapp'
  2. delivery_status = 'FAILED'
  3. provider_error_code IS NOT NULL  (Meta sent a real error code)
  4. provider_error_code maps to a non-retryable Meta category

Routes (dual-registered in main.py with and without /api prefix):
  GET /whatsapp/failures/summary
  GET /whatsapp/failures/leads
  GET /whatsapp/failures/messages
  GET /whatsapp/failures/{message_id}
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone, date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy import func, text, and_, or_

from app.database import get_db
from app import models

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/whatsapp/failures", tags=["whatsapp-failures"])

# ---------------------------------------------------------------------------
# Meta failure category constants
# These match ProviderErrorCategory values stored in failure_reason / derived
# from provider_error_code. We classify at query time using error codes.
# ---------------------------------------------------------------------------

# Error codes confirmed as non-retryable Meta/WhatsApp rejections
# (from provider_error_classifier.py META_ERROR_CODE_MAP — non-retryable only)
META_REJECTION_CODES = {
    # RECIPIENT_SPECIFIC (permanent)
    130472, 131026, 131030, 131049, 133010,
    # PERMANENT policy failures
    131047, 131051,
    # TEMPLATE_CONFIGURATION (permanent)
    132000, 132001, 132005, 132007, 132012,
    # AUTH_CONFIGURATION (permanent)
    190, 131031, 131057, 401, 403,
    # RATE_LIMIT (these ARE retryable but still Meta-caused)
    131056, 132015, 429,
}

# Friendly category label mapping for UI
def _categorize_error_code(code: Optional[int]) -> str:
    """Map a provider error code to a human-readable failure category."""
    if code is None:
        return "UNKNOWN_FAILURE"
    if code in (130472, 131026, 131030, 131049, 133010):
        return "RECIPIENT_ERROR"
    if code in (131047, 131051):
        return "POLICY_RESTRICTION"
    if code in (132000, 132001, 132005, 132007, 132012):
        return "TEMPLATE_ERROR"
    if code in (190, 131031, 131057, 401, 403):
        return "AUTH_ERROR"
    if code in (131056, 132015, 429):
        return "RATE_LIMIT"
    if code in (500, 502, 503, 504, 131052, 131053):
        return "TRANSIENT_ERROR"
    return "UNKNOWN_FAILURE"


def _friendly_category(code: Optional[int]) -> str:
    """Return a user-friendly display label for the failure category."""
    mapping = {
        "RECIPIENT_ERROR": "Recipient Unreachable",
        "POLICY_RESTRICTION": "Policy / Window Restriction",
        "TEMPLATE_ERROR": "Template Rejected",
        "AUTH_ERROR": "Account / Auth Error",
        "RATE_LIMIT": "Rate Limit",
        "TRANSIENT_ERROR": "Transient Error",
        "UNKNOWN_FAILURE": "Unknown",
    }
    return mapping.get(_categorize_error_code(code), "Unknown")


def _is_meta_rejection(code: Optional[int]) -> bool:
    """
    Returns True only when there is sufficient evidence that this failure
    was caused by a Meta/WhatsApp rejection (non-retryable confirmed code).
    """
    if code is None:
        return False
    # Rate-limit codes are Meta-caused but retryable; we still show them as
    # Meta failures since they are provider-side rejections.
    return code in META_REJECTION_CODES


# ---------------------------------------------------------------------------
# Base query helper — returns a filtered SQLAlchemy query
# ---------------------------------------------------------------------------

def _base_failure_query(db: Session):
    """
    Base query for WhatsApp failures: channel=whatsapp, delivery_status=FAILED,
    provider_error_code is not null, code maps to a known Meta rejection code.
    """
    return (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.channel == "whatsapp",
            models.CommunicationEvent.delivery_status == "FAILED",
            models.CommunicationEvent.provider_error_code.isnot(None),
            models.CommunicationEvent.provider_error_code.in_(META_REJECTION_CODES),
        )
    )


# ---------------------------------------------------------------------------
# GET /whatsapp/failures/summary
# ---------------------------------------------------------------------------

@router.get("/summary", summary="WhatsApp Failure Summary Cards")
def get_failure_summary(db: Session = Depends(get_db)) -> Dict[str, Any]:
    """
    Returns aggregate counts for the failures dashboard summary cards:
      - total_failed_leads: unique leads with at least one qualifying failure
      - total_failed_messages: total qualifying failed message attempts
      - failures_today: qualifying failures recorded today (IST / Asia/Kolkata)
      - most_recent_failure: ISO timestamp of most recent failure (or null)
    """
    try:
        base_q = _base_failure_query(db)

        # Total failed messages
        total_failed_messages: int = base_q.count()

        # Total unique failed leads
        total_failed_leads: int = (
            db.query(func.count(func.distinct(models.CommunicationEvent.lead_id)))
            .filter(
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.delivery_status == "FAILED",
                models.CommunicationEvent.provider_error_code.isnot(None),
                models.CommunicationEvent.provider_error_code.in_(META_REJECTION_CODES),
            )
            .scalar()
        ) or 0

        # Failures today (using failure_timestamp or created_at, IST = UTC+5:30)
        # We use DATE() comparison at database level using UTC and offset
        from datetime import timedelta
        now_utc = datetime.now(tz=timezone.utc)
        ist_offset = timedelta(hours=5, minutes=30)
        today_ist = (now_utc + ist_offset).date()
        # Start/end of today in UTC (IST today → UTC range)
        start_of_today_utc = datetime(today_ist.year, today_ist.month, today_ist.day,
                                       tzinfo=timezone.utc) - ist_offset
        end_of_today_utc = start_of_today_utc + timedelta(days=1)

        failures_today: int = (
            db.query(func.count(models.CommunicationEvent.id))
            .filter(
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.delivery_status == "FAILED",
                models.CommunicationEvent.provider_error_code.isnot(None),
                models.CommunicationEvent.provider_error_code.in_(META_REJECTION_CODES),
                or_(
                    and_(
                        models.CommunicationEvent.failure_timestamp.isnot(None),
                        models.CommunicationEvent.failure_timestamp >= start_of_today_utc,
                        models.CommunicationEvent.failure_timestamp < end_of_today_utc,
                    ),
                    and_(
                        models.CommunicationEvent.failure_timestamp.is_(None),
                        models.CommunicationEvent.created_at >= start_of_today_utc,
                        models.CommunicationEvent.created_at < end_of_today_utc,
                    ),
                ),
            )
            .scalar()
        ) or 0

        # Most recent failure timestamp
        most_recent_row = (
            base_q
            .order_by(
                models.CommunicationEvent.failure_timestamp.desc().nullslast(),
                models.CommunicationEvent.created_at.desc(),
            )
            .first()
        )
        most_recent_failure: Optional[str] = None
        if most_recent_row:
            ts = most_recent_row.failure_timestamp or most_recent_row.created_at
            if ts:
                if hasattr(ts, "isoformat"):
                    most_recent_failure = ts.isoformat()

        return {
            "total_failed_leads": total_failed_leads,
            "total_failed_messages": total_failed_messages,
            "failures_today": failures_today,
            "most_recent_failure": most_recent_failure,
        }
    except Exception as e:
        logger.error(f"Error in get_failure_summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to fetch failure summary: {e}")


# ---------------------------------------------------------------------------
# GET /whatsapp/failures/leads
# ---------------------------------------------------------------------------

@router.get("/leads", summary="Paginated Failed Leads List")
def get_failed_leads(
    page: int = Query(1, ge=1, description="1-indexed page number"),
    page_size: int = Query(10, ge=1, le=200, description="Records per page"),
    search: Optional[str] = Query(None, description="Search by name, phone, or error code"),
    failure_category: Optional[str] = Query(None, description="Filter by failure category"),
    message_type: Optional[str] = Query(None, description="Filter by message type"),
    start_date: Optional[str] = Query(None, description="ISO date filter start (YYYY-MM-DD)"),
    end_date: Optional[str] = Query(None, description="ISO date filter end (YYYY-MM-DD)"),
    sort_by: str = Query("failed_at", description="Sort field"),
    sort_order: str = Query("desc", description="asc or desc"),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Returns a paginated list of unique leads with qualifying WhatsApp failures.
    One row per lead (showing their most recent failure details).

    Supports search by lead name, phone, and provider error code.
    Supports filtering by failure category, message type, and date range.
    Default sort: most recent failure first.
    """
    try:
        # Join CommunicationEvent → Lead for name/phone/email
        base = (
            db.query(models.CommunicationEvent, models.Lead)
            .join(models.Lead, models.CommunicationEvent.lead_id == models.Lead.id)
            .filter(
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.delivery_status == "FAILED",
                models.CommunicationEvent.provider_error_code.isnot(None),
                models.CommunicationEvent.provider_error_code.in_(META_REJECTION_CODES),
            )
        )

        # Search filter
        if search and search.strip():
            term = f"%{search.strip()}%"
            try:
                code_int = int(search.strip())
                base = base.filter(
                    or_(
                        models.Lead.name.ilike(term),
                        models.Lead.phone.ilike(term),
                        models.Lead.email.ilike(term),
                        models.CommunicationEvent.provider_error_code == code_int,
                        models.CommunicationEvent.recipient.ilike(term),
                    )
                )
            except ValueError:
                base = base.filter(
                    or_(
                        models.Lead.name.ilike(term),
                        models.Lead.phone.ilike(term),
                        models.Lead.email.ilike(term),
                        models.CommunicationEvent.recipient.ilike(term),
                    )
                )

        # Message type filter
        if message_type and message_type.strip():
            base = base.filter(
                models.CommunicationEvent.message_type.ilike(f"%{message_type.strip()}%")
            )

        # Failure category filter (maps to error codes)
        if failure_category and failure_category.strip():
            cat_upper = failure_category.strip().upper()
            cat_code_map = {
                "RECIPIENT_ERROR": [131026, 131030, 131049, 133010],
                "POLICY_RESTRICTION": [131047, 131051],
                "TEMPLATE_ERROR": [132000, 132001, 132005, 132007, 132012],
                "AUTH_ERROR": [131031, 131057, 401, 403],
                "RATE_LIMIT": [131056, 132015, 429],
            }
            if cat_upper in cat_code_map:
                base = base.filter(
                    models.CommunicationEvent.provider_error_code.in_(cat_code_map[cat_upper])
                )

        # Date range filter
        if start_date:
            try:
                sd = datetime.fromisoformat(start_date).replace(tzinfo=timezone.utc)
                base = base.filter(
                    or_(
                        models.CommunicationEvent.failure_timestamp >= sd,
                        and_(
                            models.CommunicationEvent.failure_timestamp.is_(None),
                            models.CommunicationEvent.created_at >= sd,
                        ),
                    )
                )
            except Exception:
                pass
        if end_date:
            try:
                ed = datetime.fromisoformat(end_date).replace(tzinfo=timezone.utc)
                from datetime import timedelta
                ed = ed + timedelta(days=1)
                base = base.filter(
                    or_(
                        models.CommunicationEvent.failure_timestamp < ed,
                        and_(
                            models.CommunicationEvent.failure_timestamp.is_(None),
                            models.CommunicationEvent.created_at < ed,
                        ),
                    )
                )
            except Exception:
                pass

        # Get all rows first, then deduplicate per lead (showing most recent failure)
        # We use a subquery approach: for each lead_id, pick the row with the latest
        # failure_timestamp / created_at.
        all_rows = base.all()

        # Deduplicate: one row per lead, keeping the most recent failure event
        lead_latest: Dict[int, Any] = {}
        lead_failure_count: Dict[int, int] = {}
        for comm_event, lead in all_rows:
            lid = lead.id
            lead_failure_count[lid] = lead_failure_count.get(lid, 0) + 1
            existing = lead_latest.get(lid)
            if existing is None:
                lead_latest[lid] = (comm_event, lead)
            else:
                existing_comm, _ = existing
                # Compare timestamps
                existing_ts = existing_comm.failure_timestamp or existing_comm.created_at
                new_ts = comm_event.failure_timestamp or comm_event.created_at
                if new_ts and (existing_ts is None or new_ts > existing_ts):
                    lead_latest[lid] = (comm_event, lead)

        # Sort the deduplicated results
        def _sort_key(item):
            comm_event, lead = item
            if sort_by == "lead_name":
                return (lead.name or "").lower()
            if sort_by == "phone":
                return lead.phone or ""
            if sort_by == "error_code":
                return comm_event.provider_error_code or 0
            if sort_by == "message_type":
                return comm_event.message_type or ""
            # Default: failed_at
            ts = comm_event.failure_timestamp or comm_event.created_at
            return ts or datetime.min.replace(tzinfo=timezone.utc)

        sorted_items = sorted(
            lead_latest.values(),
            key=_sort_key,
            reverse=(sort_order.lower() != "asc"),
        )

        total_count = len(sorted_items)
        total_pages = max(1, (total_count + page_size - 1) // page_size)
        page = min(page, total_pages)
        offset = (page - 1) * page_size
        page_items = sorted_items[offset: offset + page_size]

        # Serialize
        records = []
        for comm_event, lead in page_items:
            ts = comm_event.failure_timestamp or comm_event.created_at
            records.append({
                "lead_id": lead.id,
                "crm_lead_id": lead.lead_id,
                "lead_name": lead.name or "Anonymous Lead",
                "phone": lead.phone,
                "email": lead.email,
                "lead_status": lead.status,
                "message_event_id": comm_event.id,
                "wamid": comm_event.wamid,
                "message_type": comm_event.message_type,
                "template_name": comm_event.template_name,
                "failure_reason": comm_event.failure_reason,
                "provider_error_code": comm_event.provider_error_code,
                "provider_error_title": comm_event.provider_error_title,
                "provider_error_message": comm_event.provider_error_message,
                "provider_error_details": comm_event.provider_error_details,
                "delivery_status": comm_event.delivery_status,
                "whatsapp_status": comm_event.whatsapp_status,
                "failure_category": _categorize_error_code(comm_event.provider_error_code),
                "failure_category_label": _friendly_category(comm_event.provider_error_code),
                "is_meta_rejection": _is_meta_rejection(comm_event.provider_error_code),
                "failed_at": ts.isoformat() if ts else None,
                "failed_count": lead_failure_count.get(lead.id, 1),
            })

        return {
            "records": records,
            "total": total_count,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }
    except Exception as e:
        logger.error(f"Error in get_failed_leads: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to fetch failed leads: {e}")


# ---------------------------------------------------------------------------
# GET /whatsapp/failures/messages
# ---------------------------------------------------------------------------

@router.get("/messages", summary="Paginated Failed Messages List (Message View)")
def get_failed_messages(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=200),
    search: Optional[str] = Query(None),
    failure_category: Optional[str] = Query(None),
    message_type: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    sort_by: str = Query("failed_at"),
    sort_order: str = Query("desc"),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Returns a paginated list of individual failed WhatsApp messages.
    One row per failed message attempt (multiple rows possible per lead).
    """
    try:
        base = (
            db.query(models.CommunicationEvent, models.Lead)
            .join(models.Lead, models.CommunicationEvent.lead_id == models.Lead.id)
            .filter(
                models.CommunicationEvent.channel == "whatsapp",
                models.CommunicationEvent.delivery_status == "FAILED",
                models.CommunicationEvent.provider_error_code.isnot(None),
                models.CommunicationEvent.provider_error_code.in_(META_REJECTION_CODES),
            )
        )

        if search and search.strip():
            term = f"%{search.strip()}%"
            try:
                code_int = int(search.strip())
                base = base.filter(
                    or_(
                        models.Lead.name.ilike(term),
                        models.Lead.phone.ilike(term),
                        models.CommunicationEvent.provider_error_code == code_int,
                        models.CommunicationEvent.wamid.ilike(term),
                    )
                )
            except ValueError:
                base = base.filter(
                    or_(
                        models.Lead.name.ilike(term),
                        models.Lead.phone.ilike(term),
                        models.CommunicationEvent.wamid.ilike(term),
                    )
                )

        if message_type and message_type.strip():
            base = base.filter(
                models.CommunicationEvent.message_type.ilike(f"%{message_type.strip()}%")
            )

        if failure_category and failure_category.strip():
            cat_upper = failure_category.strip().upper()
            cat_code_map = {
                "RECIPIENT_ERROR": [131026, 131030, 131049, 133010],
                "POLICY_RESTRICTION": [131047, 131051],
                "TEMPLATE_ERROR": [132000, 132001, 132005, 132007, 132012],
                "AUTH_ERROR": [131031, 131057, 401, 403],
                "RATE_LIMIT": [131056, 132015, 429],
            }
            if cat_upper in cat_code_map:
                base = base.filter(
                    models.CommunicationEvent.provider_error_code.in_(cat_code_map[cat_upper])
                )

        if start_date:
            try:
                sd = datetime.fromisoformat(start_date).replace(tzinfo=timezone.utc)
                base = base.filter(
                    or_(
                        models.CommunicationEvent.failure_timestamp >= sd,
                        and_(
                            models.CommunicationEvent.failure_timestamp.is_(None),
                            models.CommunicationEvent.created_at >= sd,
                        ),
                    )
                )
            except Exception:
                pass
        if end_date:
            try:
                from datetime import timedelta
                ed = datetime.fromisoformat(end_date).replace(tzinfo=timezone.utc) + timedelta(days=1)
                base = base.filter(
                    or_(
                        models.CommunicationEvent.failure_timestamp < ed,
                        and_(
                            models.CommunicationEvent.failure_timestamp.is_(None),
                            models.CommunicationEvent.created_at < ed,
                        ),
                    )
                )
            except Exception:
                pass

        # Sort
        sort_col = models.CommunicationEvent.failure_timestamp if sort_by == "failed_at" else models.CommunicationEvent.created_at
        if sort_order.lower() == "asc":
            base = base.order_by(sort_col.asc().nullslast(), models.CommunicationEvent.created_at.asc())
        else:
            base = base.order_by(sort_col.desc().nullslast(), models.CommunicationEvent.created_at.desc())

        total_count: int = base.count()
        total_pages = max(1, (total_count + page_size - 1) // page_size)
        page = min(page, total_pages)
        offset = (page - 1) * page_size

        rows = base.offset(offset).limit(page_size).all()

        records = []
        for comm_event, lead in rows:
            ts = comm_event.failure_timestamp or comm_event.created_at
            records.append({
                "lead_id": lead.id,
                "crm_lead_id": lead.lead_id,
                "lead_name": lead.name or "Anonymous Lead",
                "phone": lead.phone,
                "email": lead.email,
                "lead_status": lead.status,
                "message_event_id": comm_event.id,
                "wamid": comm_event.wamid,
                "message_type": comm_event.message_type,
                "template_name": comm_event.template_name,
                "failure_reason": comm_event.failure_reason,
                "provider_error_code": comm_event.provider_error_code,
                "provider_error_title": comm_event.provider_error_title,
                "provider_error_message": comm_event.provider_error_message,
                "provider_error_details": comm_event.provider_error_details,
                "delivery_status": comm_event.delivery_status,
                "whatsapp_status": comm_event.whatsapp_status,
                "failure_category": _categorize_error_code(comm_event.provider_error_code),
                "failure_category_label": _friendly_category(comm_event.provider_error_code),
                "is_meta_rejection": _is_meta_rejection(comm_event.provider_error_code),
                "failed_at": ts.isoformat() if ts else None,
            })

        return {
            "records": records,
            "total": total_count,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }
    except Exception as e:
        logger.error(f"Error in get_failed_messages: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to fetch failed messages: {e}")


# ---------------------------------------------------------------------------
# GET /whatsapp/failures/{message_id}
# ---------------------------------------------------------------------------

@router.get("/{message_id}", summary="WhatsApp Failure Message Detail")
def get_failure_detail(
    message_id: int,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Returns full diagnostic detail for a specific failed WhatsApp message
    identified by its CommunicationEvent.id.
    """
    try:
        comm_event = db.query(models.CommunicationEvent).filter(
            models.CommunicationEvent.id == message_id,
        ).first()

        if not comm_event:
            raise HTTPException(status_code=404, detail=f"Message event {message_id} not found")

        lead = db.query(models.Lead).filter(models.Lead.id == comm_event.lead_id).first()

        ts = comm_event.failure_timestamp or comm_event.created_at
        return {
            "message_event_id": comm_event.id,
            "lead_id": lead.id if lead else None,
            "crm_lead_id": lead.lead_id if lead else None,
            "lead_name": (lead.name if lead else None) or "Anonymous Lead",
            "phone": lead.phone if lead else comm_event.recipient,
            "email": lead.email if lead else None,
            "lead_status": lead.status if lead else None,
            "wamid": comm_event.wamid,
            "channel": comm_event.channel,
            "message_type": comm_event.message_type,
            "template_name": comm_event.template_name,
            "message_preview": (comm_event.message or "")[:500] if comm_event.message else None,
            "failure_reason": comm_event.failure_reason,
            "delivery_status": comm_event.delivery_status,
            "whatsapp_status": comm_event.whatsapp_status,
            "provider_status": comm_event.provider_status,
            "provider_error_code": comm_event.provider_error_code,
            "provider_error_title": comm_event.provider_error_title,
            "provider_error_message": comm_event.provider_error_message,
            "provider_error_details": comm_event.provider_error_details,
            "provider_error_raw_sanitized": comm_event.provider_error_raw_sanitized,
            "provider_recipient_id": comm_event.provider_recipient_id,
            "failure_category": _categorize_error_code(comm_event.provider_error_code),
            "failure_category_label": _friendly_category(comm_event.provider_error_code),
            "is_meta_rejection": _is_meta_rejection(comm_event.provider_error_code),
            "failed_at": ts.isoformat() if ts else None,
            "provider_timestamp": comm_event.provider_timestamp.isoformat() if comm_event.provider_timestamp else None,
            "created_at": comm_event.created_at.isoformat() if comm_event.created_at else None,
            "sent_at": comm_event.sent_at.isoformat() if comm_event.sent_at else None,
            "retry_count": comm_event.retry_count,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in get_failure_detail: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to fetch failure detail: {e}")
