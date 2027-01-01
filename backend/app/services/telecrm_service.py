"""
TeleCRM Sync API Client — Polling / Sync Architecture.

Confirmed working endpoint (discovered 2026-06-18, pagination verified 2026-12):
  POST https://next.telecrm.in/autoupdate/v2/enterprise/{EID}/lead/search?skip=0&limit=10
  Authorization: Bearer <token>
  Body: {"fields": {}}
  Response: {"data": [...leads...], "total_count": N, "skip": 0, "limit": 10}

Pagination notes (confirmed by production probe):
  - TeleCRM returns at most 10 records per request even when limit=50 is requested.
  - Query-string pagination (`skip` & `limit`) works; JSON-body pagination is ignored.
  - Newest-first ordering is NOT assumed blindly; callers validate intra-page and
    cross-page monotonic creation-time ordering before stopping early.

The /api/b1/ endpoints on app.telecrm.in are the PUSH API (write-only).
The /autoupdate/v2/ endpoint on next.telecrm.in is the SYNC API (read/search).
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# Constants
MAX_RETRIES = 3
RETRY_DELAYS = [5, 10, 20]
REQUEST_TIMEOUT = 30.0
# Confirmed production TeleCRM Sync API maximum records returned per request.
EFFECTIVE_MAX_PAGE_SIZE = 10
# Numeric threshold distinguishing Unix milliseconds (>= 1e11) from Unix seconds (< 1e11).
_UNIX_MS_THRESHOLD = 1e11
_NUMERIC_STR_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")

# ── Correct Sync API URL ───────────────────────────────────────────────────────
# Discovered: POST https://next.telecrm.in/autoupdate/v2/enterprise/{EID}/lead/search
TELECRM_SYNC_BASE = "https://next.telecrm.in/autoupdate/v2"

EVENT_NAME_ALIASES = {
    "lead_created": ["lead_created", "leadcreated"],
    "lead_updated": ["lead_updated", "leadupdated"],
    "status_changed": ["status_changed", "statuschanged"],
}


def _build_sync_url(enterprise_id: str) -> str:
    """Return the canonical Sync API search URL."""
    return f"{TELECRM_SYNC_BASE}/enterprise/{enterprise_id}/lead/search"


def parse_telecrm_timestamp(
    value: Any,
    *,
    default_tz: timezone = timezone.utc,
) -> Optional[datetime]:
    """Normalize a TeleCRM timestamp into a timezone-aware UTC ``datetime``.

    Supported formats:
      - ``datetime`` objects (naive values assume ``default_tz``, which defaults to UTC)
      - Unix timestamps in milliseconds (numeric values >= 1e11)
      - Unix timestamps in seconds (numeric values < 1e11)
      - Numeric timestamp strings representing either seconds or milliseconds
      - ISO-8601 strings ending in ``Z``/``z``
      - ISO-8601 strings with explicit timezone offsets (converted to UTC)
      - Naive ISO-8601 strings (explicitly assumed to be in ``default_tz``, UTC by default)

    Returns ``None`` for missing, boolean, non-finite, non-positive, or unparseable values.
    """
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=default_tz)
        return dt.astimezone(timezone.utc)

    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num <= 0:
            return None
        seconds = num / 1000.0 if abs(num) >= _UNIX_MS_THRESHOLD else num
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if _NUMERIC_STR_RE.match(raw):
            try:
                num = float(raw)
            except ValueError:
                return None
            return parse_telecrm_timestamp(num, default_tz=default_tz)
        try:
            iso_norm = f"{raw[:-1]}+00:00" if raw[-1] in ("Z", "z") else raw
            dt = datetime.fromisoformat(iso_norm)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(timezone.utc)

    return None


@dataclass
class TeleCRMPageResult:
    """Structured result from a single TeleCRM Sync API page fetch."""

    leads: List["NormalisedLead"]
    raw_count: int
    skip: int
    limit: int
    total_count: Optional[int] = None
    oldest_created_at: Optional[datetime] = None
    newest_created_at: Optional[datetime] = None
    first_created_at: Optional[datetime] = None
    last_created_at: Optional[datetime] = None
    is_newest_first: Optional[bool] = None
    page_signature: Tuple[str, ...] = ()
    error: Optional[str] = None
    skipped_missing_timestamp: int = 0


class NormalisedLead:
    """Clean representation of a lead from TeleCRM Sync API."""

    def __init__(
        self,
        lead_id: str = "",
        name: str = "",
        phone: str = "",
        email: str = "",
        status: str = "",
        source: str = "",
        event_type: str = "lead_created",
        created_at: Optional[datetime] = None,
        updated_at: Optional[datetime] = None,
        raw_payload: Optional[Dict[str, Any]] = None,
        source_normalized: Optional[str] = None,
        fb_campaign_id: Optional[str] = None,
        fb_ad_id: Optional[str] = None,
        fb_form_id: Optional[str] = None,
        source_timestamp: Optional[datetime] = None,
        permission_evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.lead_id = lead_id
        self.name = name
        self.phone = phone
        self.email = email
        self.status = status
        self.source = source
        self.event_type = event_type
        self.created_at = created_at
        self.updated_at = updated_at
        self.raw_payload = raw_payload or {}
        self.source_normalized = source_normalized
        self.fb_campaign_id = fb_campaign_id
        self.fb_ad_id = fb_ad_id
        self.fb_form_id = fb_form_id
        self.source_timestamp = source_timestamp
        self.permission_evidence = permission_evidence

    def to_dict(self) -> Dict[str, Any]:
        return {
            "lead_id": self.lead_id,
            "name": self.name,
            "phone": self.phone,
            "email": self.email,
            "status": self.status,
            "source": self.source,
            "source_normalized": self.source_normalized,
            "fb_campaign_id": self.fb_campaign_id,
            "fb_ad_id": self.fb_ad_id,
            "fb_form_id": self.fb_form_id,
            "source_timestamp": self.source_timestamp.isoformat() if isinstance(self.source_timestamp, datetime) else self.source_timestamp,
            "permission_evidence": self.permission_evidence,
            "event_type": self.event_type,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "raw_payload": self.raw_payload,
        }


class TeleCRMSyncService:
    """
    HTTP client for TeleCRM Sync API.

    Confirmed working:
      POST https://next.telecrm.in/autoupdate/v2/enterprise/{EID}/lead/search?skip=0&limit=10
      Authorization: Bearer <token>
      Content-Type: application/json
      Body: {"fields": {}}
    """

    def __init__(self) -> None:
        self.access_token: str = settings.TELECRM_ACCESS_TOKEN
        self.enterprise_id: str = settings.TELECRM_ENTERPRISE_ID
        configured_size = max(1, int(settings.TELECRM_SYNC_PAGE_SIZE))
        self.page_size: int = min(configured_size, EFFECTIVE_MAX_PAGE_SIZE)
        self.timeout: float = REQUEST_TIMEOUT
        # Always use the confirmed sync URL
        self.sync_url: str = _build_sync_url(self.enterprise_id)
        self.last_error: Optional[str] = None
        self.last_status_code: Optional[int] = None

    def _effective_limit(self, limit: Optional[int] = None) -> int:
        """Clamp requested page limit to the confirmed TeleCRM API maximum (10)."""
        raw_limit = self.page_size if limit is None else int(limit)
        if raw_limit < 1:
            return 0
        return min(raw_limit, EFFECTIVE_MAX_PAGE_SIZE)

    def _headers(self) -> Dict[str, str]:
        """Return auth headers.

        The TeleCRM Sync API requires:
            Authorization: Bearer <token>
        NOT raw token. NOT x-access-token.
        """
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }

    async def _post(
        self,
        body: Dict[str, Any],
        retry_count: int = 0,
        params: Optional[Dict[str, int]] = None,
    ) -> Optional[Dict[str, Any]]:
        """POST to TeleCRM search API with pagination in URL query parameters."""
        if retry_count == 0:
            self.last_error = None
            self.last_status_code = None

        if not self.access_token:
            self.last_error = "no_access_token"
            logger.error("TELECRM_API_ERROR | reason=no_access_token")
            return None

        logger.info(
            f"TELECRM_REQUEST | pagination={params or {}} | "
            f"body_keys={list(body.keys())}"
        )

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    self.sync_url,
                    json=body,
                    params=params,
                    headers=self._headers(),
                )
                self.last_status_code = response.status_code

                if response.status_code == 200:
                    self.last_error = None
                    return response.json()

                if response.status_code in (401, 403):
                    self.last_error = f"auth_failed_http_{response.status_code}"
                    logger.error(
                        f"TELECRM_AUTH_FAILED | status={response.status_code}"
                    )
                    return None

                if response.status_code == 429:
                    self.last_error = "rate_limited_http_429"
                    logger.warning(
                        f"TELECRM_RATE_LIMITED | status=429 | "
                        f"retry={retry_count + 1}/{MAX_RETRIES}"
                    )
                elif response.status_code >= 500:
                    self.last_error = f"server_error_http_{response.status_code}"
                    logger.warning(
                        f"TELECRM_SERVER_ERROR | status={response.status_code} | "
                        f"retry={retry_count + 1}/{MAX_RETRIES}"
                    )
                else:
                    self.last_error = f"api_error_http_{response.status_code}"
                    logger.error(
                        f"TELECRM_API_ERROR | status={response.status_code} | "
                        f"body={response.text[:300]}"
                    )
                    return None

        except httpx.TimeoutException:
            self.last_error = "timeout"
            logger.warning(
                f"TELECRM_TIMEOUT | retry={retry_count + 1}/{MAX_RETRIES}"
            )
        except httpx.RequestError as req_err:
            self.last_error = f"request_error:{type(req_err).__name__}"
            logger.warning(
                f"TELECRM_REQUEST_ERROR | error={type(req_err).__name__} | "
                f"retry={retry_count + 1}/{MAX_RETRIES}"
            )
        except Exception:
            self.last_error = "unexpected_exception"
            logger.error(
                f"TELECRM_EXCEPTION | retry={retry_count + 1}/{MAX_RETRIES}\n"
                + traceback.format_exc()
            )

        if retry_count < MAX_RETRIES:
            await asyncio.sleep(
                RETRY_DELAYS[min(retry_count, len(RETRY_DELAYS) - 1)]
            )
            return await self._post(body, retry_count + 1, params=params)
        return None

    @staticmethod
    def _extract_field(data: Dict[str, Any], *keys: str, default: str = "") -> str:
        """Return the first non-empty string found among the given keys."""
        for key in keys:
            val = data.get(key)
            if val and str(val).strip():
                return str(val).strip()
        return default

    def _normalise_lead(self, lead_data: Dict[str, Any]) -> Optional[NormalisedLead]:
        """
        Convert a raw TeleCRM Sync API lead object to NormalisedLead.

        TeleCRM Sync API response structure:
        {
            "id": "6a310d27...",
            "version": 1,
            "employeeid": "agent@company.com",
            "status": "Fresh Lead",
            "fields": {
                "phone": "918888888888",
                "name": "John Doe",
                "email": "john@example.com",
                "created_on": 1781599527432,   # Unix ms
                "modified_on": 1781599527432,
                "source": "Website",
                ...custom fields...
            },
            "actions": [...],
            "rating": 0,
        }
        """
        try:
            # Lead ID — at top level ("id") in Sync API response
            lead_id = (
                lead_data.get("id")
                or lead_data.get("_id")
                or lead_data.get("leadId")
                or ""
            )
            lead_id = str(lead_id).strip()
            if not lead_id:
                logger.warning(
                    f"TELECRM_LEAD_SKIP | reason=no_lead_id | keys={list(lead_data.keys())}"
                )
                return None

            # Fields are nested under "fields" key in Sync API
            fields = lead_data.get("fields", {})
            if not isinstance(fields, dict) or not fields:
                fields = lead_data

            name = self._extract_field(
                fields, "name", "customer_name", "customerName", "full_name", "fullname",
                default=""
            )
            if not name and fields is not lead_data:
                name = self._extract_field(
                    lead_data, "name", "customer_name", "customerName", "full_name", "fullname",
                    default=""
                )
            if not name:
                first_name = self._extract_field(fields, "first_name", "firstName", default="")
                last_name = self._extract_field(fields, "last_name", "lastName", default="")
                if not first_name and fields is not lead_data:
                    first_name = self._extract_field(lead_data, "first_name", "firstName", default="")
                if not last_name and fields is not lead_data:
                    last_name = self._extract_field(lead_data, "last_name", "lastName", default="")
                if first_name or last_name:
                    name = f"{first_name} {last_name}".strip()

            phone = self._extract_field(
                fields, "phone", "mobile", "phoneNumber", "phone_number",
                "mobile_number", "whatsapp_number", "wa_number", "contact_number",
                default=""
            )
            if not phone and fields is not lead_data:
                phone = self._extract_field(
                    lead_data, "phone", "mobile", "phoneNumber", "phone_number",
                    "mobile_number", "whatsapp_number", "wa_number", "contact_number",
                    default=""
                )
            email = self._extract_field(
                fields, "email", "emailAddress", "email_address",
                "work_email", "user_email",
                default=""
            )
            if not email and fields is not lead_data:
                email = self._extract_field(
                    lead_data, "email", "emailAddress", "email_address",
                    "work_email", "user_email",
                    default=""
                )

            # Fallback extraction from Facebook Lead Ads field_data / form_fields arrays
            form_fields = (
                fields.get("field_data")
                or lead_data.get("field_data")
                or fields.get("form_fields")
                or lead_data.get("form_fields")
                or (lead_data.get("form_data", {}).get("field_data") if isinstance(lead_data.get("form_data"), dict) else None)
                or []
            )
            if isinstance(form_fields, list) and (not name or not phone or not email):
                fd_first = ""
                fd_last = ""
                for entry in form_fields:
                    if not isinstance(entry, dict):
                        continue
                    fname = str(entry.get("name") or entry.get("key") or entry.get("label") or "").strip().lower()
                    vals = entry.get("values")
                    if isinstance(vals, list):
                        fval = next((str(v).strip() for v in vals if v is not None and str(v).strip()), "")
                    else:
                        raw_v = entry.get("value")
                        fval = str(raw_v).strip() if raw_v is not None else ""
                    if not fname or not fval:
                        continue
                    if not name and fname in ("full_name", "fullname", "name", "customer_name", "your_name"):
                        name = fval
                    elif not name and fname in ("first_name", "firstname"):
                        fd_first = fval
                    elif not name and fname in ("last_name", "lastname"):
                        fd_last = fval
                    elif not phone and fname in ("phone_number", "phone", "mobile", "mobile_number", "whatsapp_number", "wa_number", "contact_number"):
                        phone = fval
                    elif not email and fname in ("email", "email_address", "emailaddress", "work_email", "user_email"):
                        email = fval
                if not name and (fd_first or fd_last):
                    name = f"{fd_first} {fd_last}".strip()

            if email:
                email = email.strip().lower()
            source = self._extract_field(
                fields, "source", "leadSource", "lead_source", "campaign",
                default=""
            )
            if not source and fields is not lead_data:
                source = self._extract_field(
                    lead_data, "source", "leadSource", "lead_source", "campaign",
                    default=""
                )
            if not source:
                for nested_key in ("form_data", "meta", "facebook"):
                    nested_obj = fields.get(nested_key) if isinstance(fields.get(nested_key), dict) else lead_data.get(nested_key)
                    if isinstance(nested_obj, dict):
                        source = self._extract_field(
                            nested_obj, "source", "leadSource", "lead_source", "campaign", "platform",
                            default=""
                        )
                        if source:
                            break
            if not source:
                source = "telecrm"

            # Status is at top level in Sync API
            status = (
                lead_data.get("status")
                or self._extract_field(fields, "status", "leadStatus", "lead_status", "stage", default="")
            )

            # Timestamps — normalized to timezone-aware UTC.
            # created_at is authoritative for new-lead eligibility; updated_at is
            # never substituted for created_at.
            created_at: Optional[datetime] = None
            updated_at: Optional[datetime] = None

            for ts_key in ("created_on", "captured_on", "createdAt", "created_at", "createDate"):
                val = fields.get(ts_key)
                if val is None or val == "":
                    val = lead_data.get(ts_key)
                parsed = parse_telecrm_timestamp(val)
                if parsed is not None:
                    created_at = parsed
                    break

            for ts_key in ("modified_on", "updatedAt", "updated_at", "updateDate", "modifiedDate"):
                val = fields.get(ts_key)
                if val is None or val == "":
                    val = lead_data.get(ts_key)
                parsed = parse_telecrm_timestamp(val)
                if parsed is not None:
                    updated_at = parsed
                    break

            from app.utils.comm_utils import extract_source_and_permission_metadata
            src_meta = extract_source_and_permission_metadata(source, lead_data)
            src_ts_dt: Optional[datetime] = parse_telecrm_timestamp(src_meta.get("source_timestamp"))
            if src_ts_dt is None:
                src_ts_dt = created_at

            return NormalisedLead(
                lead_id=lead_id,
                name=name,
                phone=phone,
                email=email,
                status=status,
                source=source,
                event_type="lead_created",
                created_at=created_at,
                updated_at=updated_at,
                raw_payload=lead_data,
                source_normalized=src_meta.get("source_normalized"),
                fb_campaign_id=src_meta.get("fb_campaign_id"),
                fb_ad_id=src_meta.get("fb_ad_id"),
                fb_form_id=src_meta.get("fb_form_id"),
                source_timestamp=src_ts_dt,
                permission_evidence=src_meta.get("permission_evidence"),
            )

        except Exception:
            logger.error("TELECRM_NORMALISATION_ERROR:\n" + traceback.format_exc())
            return None

    async def verify_token(self) -> bool:
        """Verify that the TeleCRM access token is valid."""
        logger.info(
            f"TELECRM_TOKEN_VERIFICATION | url={self.sync_url} | "
            f"token_configured={bool(self.access_token)}"
        )

        response = await self._post({"fields": {}}, params={"skip": 0, "limit": 1})
        is_valid = response is not None

        if is_valid:
            total = response.get("total_count", "?")
            logger.info(
                f"TELECRM_TOKEN_VERIFICATION | status=SUCCESS | total_leads={total}"
            )
        else:
            logger.error(
                "TELECRM_TOKEN_VERIFICATION | status=FAILED | "
                "Ensure TELECRM_ACCESS_TOKEN is the SYNC token from "
                "TeleCRM > Settings > Website and API integrations."
            )

        return is_valid

    async def fetch_leads_page(
        self,
        *,
        skip: int = 0,
        limit: Optional[int] = None,
    ) -> TeleCRMPageResult:
        """Fetch a single page from TeleCRM using query-string pagination.

        Always sends ``skip`` and ``limit`` as URL query parameters (never in the
        JSON body, which TeleCRM ignores) and clamps ``limit`` to the confirmed
        API maximum of 10 records per request. Records creation-time ordering
        diagnostics so callers never assume newest-first order without evidence.
        """
        raw_limit = self.page_size if limit is None else limit
        if skip < 0 or raw_limit < 1 or raw_limit > 100:
            logger.error(
                f"TELECRM_INVALID_PAGINATION | skip={skip} | limit={raw_limit}"
            )
            return TeleCRMPageResult(
                leads=[],
                raw_count=0,
                skip=skip,
                limit=0,
                error="invalid_pagination",
            )

        effective_limit = self._effective_limit(raw_limit)
        body: Dict[str, Any] = {"fields": {}}
        params = {"skip": skip, "limit": effective_limit}

        logger.info(
            f"TELECRM_FETCH_LEADS | skip={skip} | limit={effective_limit} | "
            f"requested_limit={raw_limit}"
        )

        response = await self._post(body, params=params)
        if not response:
            return TeleCRMPageResult(
                leads=[],
                raw_count=0,
                skip=skip,
                limit=effective_limit,
                error=self.last_error or "empty_response",
            )

        leads_data = response.get("data", [])
        if not isinstance(leads_data, list):
            logger.warning(
                f"TELECRM_UNEXPECTED_RESPONSE | expected list in 'data' | "
                f"got={type(leads_data).__name__} | keys={list(response.keys())}"
            )
            return TeleCRMPageResult(
                leads=[],
                raw_count=0,
                skip=skip,
                limit=effective_limit,
                error="unexpected_response_format",
            )

        total_count_raw = response.get("total_count")
        total_count: Optional[int] = None
        if isinstance(total_count_raw, int) and not isinstance(total_count_raw, bool):
            total_count = total_count_raw
        elif isinstance(total_count_raw, str) and total_count_raw.strip().isdigit():
            total_count = int(total_count_raw.strip())

        raw_count = len(leads_data)
        logger.info(
            f"TELECRM_FETCH_SUCCESS | returned={raw_count} | "
            f"total_in_crm={total_count if total_count is not None else '?'} | "
            f"api_skip={response.get('skip', '?')} | "
            f"api_limit={response.get('limit', '?')}"
        )

        normalised: List[NormalisedLead] = []
        sig_parts: List[str] = []
        oldest_created_at: Optional[datetime] = None
        newest_created_at: Optional[datetime] = None
        first_created_at: Optional[datetime] = None
        last_created_at: Optional[datetime] = None
        prev_created_at: Optional[datetime] = None
        skipped_missing_timestamp = 0
        unnormalised_count = 0
        is_newest_first = raw_count > 0

        for lead_data in leads_data:
            if not isinstance(lead_data, dict):
                unnormalised_count += 1
                is_newest_first = False
                continue

            raw_id = (
                lead_data.get("id")
                or lead_data.get("_id")
                or lead_data.get("leadId")
                or ""
            )
            sig_parts.append(str(raw_id).strip())
            lead = self._normalise_lead(lead_data)
            if not lead:
                unnormalised_count += 1
                is_newest_first = False
                continue

            # Ordering checks use creation timestamp strictly; never modified_on.
            created_at = parse_telecrm_timestamp(lead.created_at)
            if created_at is None:
                skipped_missing_timestamp += 1
                is_newest_first = False
            else:
                if first_created_at is None:
                    first_created_at = created_at
                last_created_at = created_at
                if oldest_created_at is None or created_at < oldest_created_at:
                    oldest_created_at = created_at
                if newest_created_at is None or created_at > newest_created_at:
                    newest_created_at = created_at
                if prev_created_at is not None and created_at > prev_created_at:
                    is_newest_first = False
                prev_created_at = created_at
            normalised.append(lead)

        if skipped_missing_timestamp > 0 or unnormalised_count > 0:
            is_newest_first = False

        return TeleCRMPageResult(
            leads=normalised,
            raw_count=raw_count,
            skip=skip,
            limit=effective_limit,
            total_count=total_count,
            oldest_created_at=oldest_created_at,
            newest_created_at=newest_created_at,
            first_created_at=first_created_at,
            last_created_at=last_created_at,
            is_newest_first=is_newest_first,
            page_signature=tuple(sig_parts),
            skipped_missing_timestamp=skipped_missing_timestamp,
        )

    async def get_recent_leads(
        self,
        since_timestamp: Optional[datetime] = None,
        page: int = 1,
        limit: Optional[int] = None,
        *,
        skip: Optional[int] = None,
    ) -> List[NormalisedLead]:
        """Fetch a TeleCRM page and apply the creation-time cutoff locally."""
        raw_limit = self.page_size if limit is None else limit
        if page < 1 or raw_limit < 1 or raw_limit > 100:
            logger.error(
                f"TELECRM_INVALID_PAGINATION | page={page} | limit={raw_limit}"
            )
            return []

        effective_limit = self._effective_limit(raw_limit)
        resolved_skip = (page - 1) * effective_limit if skip is None else skip
        since_utc = parse_telecrm_timestamp(since_timestamp) if since_timestamp is not None else None

        page_result = await self.fetch_leads_page(skip=resolved_skip, limit=effective_limit)
        if page_result.error or page_result.raw_count == 0:
            return []

        normalised: List[NormalisedLead] = []
        skipped_old = 0
        skipped_missing_timestamp = 0

        for lead in page_result.leads:
            if since_utc is not None:
                # Eligibility is strictly based on creation timestamp, never modified_on.
                created_at = parse_telecrm_timestamp(lead.created_at)
                if created_at is None:
                    skipped_missing_timestamp += 1
                    continue
                if created_at < since_utc:
                    skipped_old += 1
                    continue
            normalised.append(lead)

        logger.info(
            f"TELECRM_NORMALISED | eligible={len(normalised)} | "
            f"skipped_old={skipped_old} | "
            f"skipped_missing_timestamp={skipped_missing_timestamp}"
        )
        return normalised

    @staticmethod
    def _parse_retry_after_seconds(headers: Any, default_delay: float) -> float:
        """Parse numeric Retry-After header safely, capped at 5.0s."""
        try:
            raw = headers.get("retry-after") if headers is not None else None
            if raw is not None and str(raw).strip():
                val = float(str(raw).strip())
                if math.isfinite(val) and val >= 0:
                    return min(val, 5.0)
        except Exception:
            pass
        return default_delay

    async def _request_with_backoff(
        self,
        method: str,
        url: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        log_tag: str = "TELECRM_REQUEST",
        lead_id: str = "",
        max_retries: int = 2,
    ) -> Optional[Any]:
        """
        Execute a bounded-timeout read-only TeleCRM v2 request with retry/backoff
        on 429 (honoring Retry-After up to 5s), 5xx, timeouts, and transient errors.
        Fails closed immediately on 401/403/404 and other non-retryable 4xx responses.
        """
        if not self.access_token:
            return None
        req_timeout = min(float(self.timeout), 10.0)
        backoffs = (0.5, 1.5, 3.0)

        for attempt in range(max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=req_timeout) as client:
                    if method.upper() == "GET":
                        resp = await client.get(url, params=params, headers=self._headers())
                    else:
                        resp = await client.post(url, json=json_body or {}, params=params, headers=self._headers())

                if resp.status_code == 200:
                    return resp.json()

                if resp.status_code in (401, 403, 404):
                    logger.warning(
                        f"{log_tag}_FAILED | lead_id={lead_id} | status={resp.status_code} | retryable=False"
                    )
                    return None

                if resp.status_code == 429:
                    if attempt < max_retries:
                        wait_s = self._parse_retry_after_seconds(resp.headers, backoffs[min(attempt, len(backoffs) - 1)])
                        logger.warning(
                            f"{log_tag}_RATE_LIMITED | lead_id={lead_id} | status=429 | "
                            f"attempt={attempt + 1}/{max_retries + 1} | wait={wait_s}s"
                        )
                        await asyncio.sleep(wait_s)
                        continue
                    logger.warning(f"{log_tag}_RATE_LIMIT_EXHAUSTED | lead_id={lead_id} | status=429")
                    return None

                if resp.status_code >= 500:
                    if attempt < max_retries:
                        wait_s = backoffs[min(attempt, len(backoffs) - 1)]
                        logger.warning(
                            f"{log_tag}_SERVER_ERROR | lead_id={lead_id} | status={resp.status_code} | "
                            f"attempt={attempt + 1}/{max_retries + 1} | wait={wait_s}s"
                        )
                        await asyncio.sleep(wait_s)
                        continue
                    logger.warning(f"{log_tag}_SERVER_ERROR_EXHAUSTED | lead_id={lead_id} | status={resp.status_code}")
                    return None

                logger.warning(
                    f"{log_tag}_FAILED | lead_id={lead_id} | status={resp.status_code} | retryable=False"
                )
                return None

            except httpx.TimeoutException:
                if attempt < max_retries:
                    wait_s = backoffs[min(attempt, len(backoffs) - 1)]
                    logger.warning(
                        f"{log_tag}_TIMEOUT | lead_id={lead_id} | "
                        f"attempt={attempt + 1}/{max_retries + 1} | wait={wait_s}s"
                    )
                    await asyncio.sleep(wait_s)
                    continue
                logger.warning(f"{log_tag}_TIMEOUT_EXHAUSTED | lead_id={lead_id}")
                return None
            except httpx.RequestError as req_err:
                if attempt < max_retries:
                    wait_s = backoffs[min(attempt, len(backoffs) - 1)]
                    logger.warning(
                        f"{log_tag}_NETWORK_ERROR | lead_id={lead_id} | err={type(req_err).__name__} | "
                        f"attempt={attempt + 1}/{max_retries + 1} | wait={wait_s}s"
                    )
                    await asyncio.sleep(wait_s)
                    continue
                logger.warning(f"{log_tag}_NETWORK_ERROR_EXHAUSTED | lead_id={lead_id} | err={type(req_err).__name__}")
                return None
            except Exception as err:
                logger.warning(f"{log_tag}_ERROR | lead_id={lead_id} | error={err}")
                return None

        return None

    async def fetch_lead_detail(self, lead_id: str) -> Optional[Dict[str, Any]]:
        """
        Fetch full lead record from TeleCRM v2 Sync API:
          GET https://next.telecrm.in/autoupdate/v2/enterprise/{EID}/lead/{leadId}

        Bounded timeout with 429/5xx/timeout retry-backoff; fails closed on errors.
        """
        clean_id = str(lead_id or "").strip()
        if not clean_id or not self.access_token:
            return None
        url = f"{TELECRM_SYNC_BASE}/enterprise/{self.enterprise_id}/lead/{clean_id}"
        data = await self._request_with_backoff(
            "GET",
            url,
            log_tag="TELECRM_LEAD_DETAIL_FETCH",
            lead_id=clean_id,
        )
        return data if isinstance(data, dict) else None

    async def fetch_lead_actions(
        self,
        lead_id: str,
        *,
        skip: int = 0,
        limit: int = 50,
        max_pages: int = 5,
        action_types: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Fetch structured activity/action timeline records from TeleCRM v2 Sync API:
          POST https://next.telecrm.in/autoupdate/v2/enterprise/{EID}/lead/{leadId}/action/search

        Supports bounded pagination (skip/limit + repeated-page guard + max_pages cap),
        bounded timeouts, and 429/5xx/timeout retry-backoff.
        Used to recover documented communication preferences, affirmative contact
        requests, inbound WhatsApp messages, and explicit opt-outs/denials that
        TeleCRM does not inline in /lead/search responses.
        """
        clean_id = str(lead_id or "").strip()
        if not clean_id or not self.access_token:
            return []
        url = f"{TELECRM_SYNC_BASE}/enterprise/{self.enterprise_id}/lead/{clean_id}/action/search"
        body: Dict[str, Any] = {}
        if action_types:
            body["type"] = list(action_types)

        eff_limit = min(max(1, int(limit)), 100)
        eff_max_pages = max(1, int(max_pages))
        curr_skip = max(0, int(skip))
        collected: List[Dict[str, Any]] = []
        seen_signatures: set[Tuple[str, ...]] = set()
        seen_action_ids: set[str] = set()

        for _ in range(eff_max_pages):
            params = {"skip": curr_skip, "limit": eff_limit}
            data = await self._request_with_backoff(
                "POST",
                url,
                json_body=body,
                params=params,
                log_tag="TELECRM_ACTIONS_FETCH",
                lead_id=clean_id,
            )
            if data is None:
                break

            raw_items: Any = None
            total_count: Optional[int] = None
            if isinstance(data, list):
                raw_items = data
            elif isinstance(data, dict):
                raw_items = data.get("data") if "data" in data else data.get("actions")
                tc = data.get("total_count")
                if isinstance(tc, int) and not isinstance(tc, bool):
                    total_count = tc
                elif isinstance(tc, str) and tc.strip().isdigit():
                    total_count = int(tc.strip())

            if not isinstance(raw_items, list) or not raw_items:
                break

            page_dicts = [x for x in raw_items if isinstance(x, dict)]
            if not page_dicts:
                break

            # Detect repeated page signatures to prevent infinite pagination loops
            page_sig = tuple(
                str(x.get("id") or x.get("_id") or x.get("action_id") or "")
                for x in page_dicts
            )
            if any(page_sig) and page_sig in seen_signatures:
                logger.warning(
                    f"TELECRM_ACTIONS_REPEATED_PAGE | lead_id={clean_id} | skip={curr_skip}"
                )
                break
            if any(page_sig):
                seen_signatures.add(page_sig)

            for act in page_dicts:
                act_id = str(act.get("id") or act.get("_id") or act.get("action_id") or "").strip()
                if act_id:
                    if act_id in seen_action_ids:
                        continue
                    seen_action_ids.add(act_id)
                collected.append(act)

            # Stop when page is short or total_count has been satisfied
            if len(raw_items) < eff_limit:
                break
            curr_skip += len(raw_items)
            if total_count is not None and curr_skip >= total_count:
                break

        return collected

    async def get_lead_by_id(self, lead_id: str) -> Optional[NormalisedLead]:
        """Fetch a specific lead by ID."""
        body = {"fields": {"id": lead_id}}
        response = await self._post(body, params={"skip": 0, "limit": 1})

        if not response:
            return None

        leads_data = response.get("data", [])
        if not leads_data:
            logger.info("TELECRM_LEAD_NOT_FOUND")
            return None

        return self._normalise_lead(leads_data[0])

    async def get_lead_by_phone(self, phone: str) -> Optional[NormalisedLead]:
        """Fetch a specific lead by phone number from TeleCRM."""
        if not phone:
            return None

        candidates = [phone]
        if len(phone) == 12 and phone.startswith("91") and phone.isdigit():
            candidates.append(phone[2:])
        elif len(phone) == 10 and phone.isdigit():
            candidates.append("91" + phone)

        for val in candidates:
            body = {"fields": {"phone": val}}
            logger.info(f"TELECRM_FETCH_LEAD_BY_PHONE | phone={val}")
            response = await self._post(body, params={"skip": 0, "limit": 1})
            if response:
                leads_data = response.get("data", [])
                if leads_data:
                    logger.info(f"TELECRM_LEAD_FOUND_BY_PHONE | phone={val}")
                    return self._normalise_lead(leads_data[0])
        return None

    async def get_updated_leads(self, since_minutes: int = 5) -> List[NormalisedLead]:
        """Fetch leads updated in the last N minutes."""
        since_timestamp = datetime.now(tz=timezone.utc) - timedelta(minutes=since_minutes)
        return await self.get_recent_leads(since_timestamp=since_timestamp)

    def normalise_payload(self, payload: Dict[str, Any]) -> Optional[NormalisedLead]:
        """Convert a raw TeleCRM webhook payload to NormalisedLead."""
        if not payload:
            return None

        # Extract event name
        event_field = ""
        for field in ("eventName", "event", "eventType", "type"):
            if field in payload:
                event_field = str(payload[field])
                break

        # Map event name to canonical form
        event_type = "lead_created"
        if event_field:
            event_lower = event_field.lower()
            if "create" in event_lower:
                event_type = "lead_created"
            elif "update" in event_lower:
                event_type = "lead_updated"
            elif "status" in event_lower:
                event_type = "status_changed"
            else:
                event_type = event_field

        # Find lead data
        lead_data = None
        for key in ("lead", "leadData", "data", "contact"):
            if key in payload and isinstance(payload[key], dict):
                lead_data = payload[key]
                break

        if lead_data is None:
            # Fall back to root payload if no nested lead data
            lead_data = payload

        # Call the existing _normalise_lead
        normalised = self._normalise_lead(lead_data)
        if normalised:
            normalised.event_type = event_type
            return normalised

        return None

    def validate_webhook_token(self, headers: Dict[str, str]) -> bool:
        """Validate the inbound TeleCRM webhook token."""
        auth_header_name = settings.TELECRM_AUTH_HEADER_NAME.lower()
        received_token = headers.get(auth_header_name, "").strip()
        if not received_token:
            for alt in ("x-access-token", "authorization"):
                if alt in headers:
                    received_token = headers[alt].strip()
                    if received_token.lower().startswith("bearer "):
                        received_token = received_token[7:].strip()
                    break

        if not received_token:
            return False

        stored_token = settings.TELECRM_ACCESS_TOKEN.strip()
        if not stored_token:
            return False

        # Match full token or prefix
        stored_prefix = stored_token.split(":")[0]
        return received_token == stored_token or received_token == stored_prefix

    def validate_webhook_signature(self, headers: Dict[str, str], raw_body: bytes) -> bool:
        """Validate the inbound TeleCRM webhook HMAC signature."""
        signature = headers.get("x-telecrm-signature", "").strip()
        if not signature:
            return False

        secret = settings.TELECRM_WEBHOOK_SECRET.strip()
        if not secret:
            return False

        import hmac
        import hashlib
        expected = hmac.new(
            secret.encode("utf-8"),
            raw_body,
            hashlib.sha256
        ).hexdigest()

        return hmac.compare_digest(signature, expected)

    async def send_whatsapp_notification(self, lead: NormalisedLead, request_id: Optional[str] = None) -> bool:
        """
        Send a WhatsApp group notification for a lead event to the internal updates group.
        """
        # Build notification text
        # Format event type nicely (e.g. "lead_created" -> "Lead Created")
        event_title = lead.event_type.replace("_", " ").title()
        timestamp = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        
        preview = (
            f"👤 *Name:*    {lead.name or 'N/A'}\n"
            f"📱 *Phone:*   {lead.phone or 'N/A'}\n"
            f"🕐 *Time:*    {timestamp}\n"
            f"📊 *Status:*  {lead.status or 'N/A'}\n"
            f"📝 *Source:*  {lead.source or 'N/A'}"
        )
        
        message = f"🔔 *CRM EVENT: {event_title}*\n━━━━━━━━━━━━━━━━━━━━\n\n{preview}"
        
        try:
            from app.services.notification_router import (
                CRMNotificationType,
                resolve_crm_notification_group,
                get_notification_correlation_id,
                log_crm_routing,
            )
            if lead.event_type == "lead_created":
                notif_type = CRMNotificationType.NEW_LEAD
            else:
                notif_type = CRMNotificationType.LEAD_REPLY

            target_group = resolve_crm_notification_group(notif_type)
            cid = get_notification_correlation_id(notif_type, lead.lead_id, suffix=request_id)
            log_crm_routing(notif_type, target_group, lead.lead_id, cid)

            from app.services.outbound_queue import get_outbound_queue, QueuePriority
            queue = get_outbound_queue()
            
            group_payload = {
                "group_name": target_group,
                "message": message,
                "lead_id": None,
                "correlation_id": cid,
                "crm_notification": True,
                "message_type": "CRM_NOTIFICATION",
            }
            queue.push(
                task_type="whatsapp",
                payload=group_payload,
                request_id=request_id or cid,
                priority=QueuePriority.CONSULTATION,
            )
            return True
        except Exception as e:
            logger.error(f"Failed to enqueue CRM WhatsApp notification: {e}")
            return False


# Backwards compatibility alias
TeleCRMService = TeleCRMSyncService

