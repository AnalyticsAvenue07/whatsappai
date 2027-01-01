"""
historical_telecrm_campaign_service.py — Production Historical TeleCRM Outreach Campaign Service.

Implements a dedicated, restart-safe, auditable, database-backed campaign for
historical TeleCRM leads imported from 6 November 2026 through 28 November 2026 (IST):
  - Window: 2026-11-06 00:00:00 IST .. 2026-11-29 00:00:00 IST (exclusive)
            2026-11-05T18:30:00Z   .. 2026-11-28T18:30:00Z (exclusive)
  - Campaign ID: telecrm_historical_20261106_20261128

Supports three independent, DB-paced communication channels:
  1. crm_group : Internal Baileys group notification to "Crm Testing" via
                 WhatsAppService.send_to_group_safe(..., MessageType.CRM_NOTIFICATION),
                 300s interval between successful sends.
  2. email     : Branded welcome email via EmailService + existing welcome builder,
                 180s interval between successful sends, explicit consent required.
  3. whatsapp  : Approved Meta template `aa_freshlead_welcome_v1` (en_US, 2 params)
                 via WhatsAppClient.send_template() + MetaTemplateRegistry,
                 180s interval between successful sends, explicit consent required.

Safety invariants:
  - Never modifies historical_import=True to False.
  - Never enables OUTBOUND_AUTOMATION_ENABLED or CATCHUP_CAMPAIGN_ENABLED.
  - Never treats absence of opt-out as affirmative marketing consent.
  - Never invents consent sources or timestamps.
  - Never holds database transactions open during network I/O.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import socket
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models
from app.config import settings
from app.database import SessionLocal
from app.services.business_hours import IST
from app.services.email_service import (
    MESSAGE_VERSION as WELCOME_EMAIL_VERSION,
    TEMPLATE_NAME as WELCOME_EMAIL_TEMPLATE,
    EmailService,
    _build_welcome_email,
)
from app.services.message_types import MessageType
from app.services.meta_template_registry import MetaTemplateRegistry
from app.services.provider_error_classifier import MetaErrorClassifier
from app.services.status_automation_engine import normalize_status_key
from app.services.whatsapp_client import (
    MetaCloudAPIError,
    MetaTemplateNotFoundError,
    MetaTemplateParamCountMismatchError,
    WhatsAppClient,
)
from app.services.whatsapp_service import WhatsAppService
from app.utils.comm_utils import (
    mask_email,
    mask_phone,
    normalize_name,
    normalize_phone,
    validate_email,
    validate_phone_number,
)
from app.utils.lock_manager import DBLockManager

logger = logging.getLogger(__name__)

# Canonical Campaign Identifier & Window
DEFAULT_HISTORICAL_CAMPAIGN_ID = "telecrm_historical_20261106_20261128"
WINDOW_START_IST = datetime(2026, 11, 6, 0, 0, 0, tzinfo=IST)
WINDOW_END_EXCLUSIVE_IST = datetime(2026, 11, 29, 0, 0, 0, tzinfo=IST)
WINDOW_START_UTC = datetime(2026, 11, 5, 18, 30, 0, tzinfo=timezone.utc)
WINDOW_END_EXCLUSIVE_UTC = datetime(2026, 11, 28, 18, 30, 0, tzinfo=timezone.utc)

EXCLUDED_STATUSES = {
    "not interested",
    "wrong number",
    "dead lead",
}

CHANNELS = ("crm_group", "email", "whatsapp")
MARKETING_CHANNELS = ("email", "whatsapp")

CHANNEL_MESSAGE_TYPES = {
    "crm_group": MessageType.CRM_NOTIFICATION.value,
    "email": "WELCOME_EMAIL",
    "whatsapp": "WELCOME_WHATSAPP",
}

CHANNEL_MESSAGE_VERSIONS = {
    "crm_group": "v1",
    "email": WELCOME_EMAIL_VERSION,
    "whatsapp": "aa_freshlead_welcome_v1",
}

ACTIVE_OR_SENT_EVENT_STATUSES = {
    "PENDING",
    "PROCESSING",
    "RETRY_PENDING",
    "SENT",
    "DELIVERED",
    "READ",
    "UNCERTAIN_TIMEOUT",
}

ACTIVE_OR_SENT_COMM_STATUSES = {
    "queued",
    "QUEUED",
    "processing",
    "PROCESSING",
    "accepted",
    "ACCEPTED",
    "sent",
    "SENT",
    "delivered",
    "DELIVERED",
    "read",
    "READ",
    "uncertain_timeout",
    "UNCERTAIN_TIMEOUT",
}

_AFFIRMATIVE_VALUES = {
    "true", "yes", "1", "opted_in", "granted", "consented", "approved",
    "agree", "agreed", "checked", "i agree", "i consent",
    "yes, i agree", "yes i agree", "yes, i consent", "yes i consent",
    "yes_i_agree", "yes_i_consent", "yes, please", "yes, send me updates",
    "yes, contact me", "yes, contact me on whatsapp", "yes, email me",
}
_NEGATIVE_VALUES = {
    "false", "no", "0", "opted_out", "denied", "unsubscribed", "revoked",
    "disagree", "declined", "no, thanks", "no thanks", "no, do not contact",
    "no do not contact", "i disagree", "do not contact", "opt out",
}


def _to_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize naive (assumed UTC) or tz-aware datetime to UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_ist(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize naive (assumed UTC) or tz-aware datetime to IST."""
    utc_dt = _to_utc(dt)
    return utc_dt.astimezone(IST) if utc_dt else None


def _parse_optional_timestamp(val: Any) -> Optional[str]:
    """Parse an existing timestamp without ever inventing one."""
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return _to_utc(val).isoformat()
    if isinstance(val, (int, float)):
        try:
            # Handle Unix ms vs s
            sec = val / 1000.0 if val > 1e12 else float(val)
            return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat()
        except Exception:
            return None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if s.replace(".", "", 1).isdigit():
            try:
                num = float(s)
                sec = num / 1000.0 if num > 1e12 else num
                return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat()
            except Exception:
                return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return _to_utc(dt).isoformat()
        except Exception:
            return None
    return None


def _hash_recipient(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    return hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()


def _parse_bool_consent(val: Any) -> Optional[bool]:
    """Return True if explicitly affirmative, False if explicitly negative, None if unknown/absent.

    Safely handles booleans, 0/1 flags, strings, single/uniform checkbox arrays
    (e.g. ['Yes'] / ['No']), and nested checkbox dicts (e.g. {'value': True}, {'checked': False}).
    Empty arrays, mixed/conflicting arrays, and ambiguous strings return None (fail closed).
    """
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        clean = val.strip().lower()
        if clean in _AFFIRMATIVE_VALUES:
            return True
        if clean in _NEGATIVE_VALUES:
            return False
        return None
    if isinstance(val, (list, tuple, set)):
        if not val:
            return None
        parsed_items = [_parse_bool_consent(x) for x in val]
        if any(p is None for p in parsed_items):
            return None
        if True in parsed_items and False in parsed_items:
            return None
        return parsed_items[0]
    if isinstance(val, dict):
        for k in ("granted", "opt_in", "checked", "selected", "selection", "value", "status"):
            if k in val and val[k] is not None:
                return _parse_bool_consent(val[k])
        return None
    return None


@dataclass
class ConsentEvaluation:
    channel: str
    status: str  # OPERATIONAL_EXEMPT | GRANTED | DENIED | OPTED_OUT | UNAVAILABLE_PENDING_REVIEW
    granted: bool
    consent_source: Optional[str] = None
    consent_timestamp: Optional[str] = None
    evidence_ref: Optional[str] = None
    exclusion_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ChannelDryRunEligibility:
    channel: str
    eligible: bool
    consent: ConsentEvaluation
    template_name: Optional[str] = None
    template_params_count: Optional[int] = None
    exclusion_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def render_historical_group_notification(
    lead: models.Lead,
    mask_pii: bool = False,
) -> str:
    """
    Format the individual CRM notification for the protected "Crm Testing" group.
    Includes lead name, phone, email, CRM lead ID, status, and safe CRM details,
    while avoiding exposure of unnecessary raw payload blobs or secrets.
    """
    raw = lead.data if isinstance(getattr(lead, "data", None), dict) else {}
    fields = raw.get("fields", {}) if isinstance(raw.get("fields"), dict) else {}

    def _get_val(*keys: str) -> str:
        for k in keys:
            val = fields.get(k) if k in fields else raw.get(k)
            if val is not None and str(val).strip():
                return str(val).strip()
        return ""

    designation = _get_val("designation", "job_title", "jobTitle", "role")
    current_status = _get_val("current_status", "currentStatus", "employment_status", "work_status")
    course = _get_val("interested_course", "course", "program", "interestedCourse", "course_name")
    city = _get_val("city", "location", "town")

    created_ist = _to_ist(getattr(lead, "created_at", None))
    time_str = created_ist.strftime("%d %b %Y, %H:%M IST").lstrip("0") if created_ist else "N/A"

    raw_phone = lead.phone or ""
    if mask_pii:
        display_phone = mask_phone(raw_phone) if raw_phone else "N/A"
        display_email = mask_email(lead.email) if lead.email else "N/A"
    else:
        clean_digits = "".join(filter(str.isdigit, raw_phone))
        if len(clean_digits) == 12 and clean_digits.startswith("91"):
            display_phone = f"+91 {clean_digits[2:7]} {clean_digits[7:]}"
        elif clean_digits:
            display_phone = f"+{clean_digits}" if not raw_phone.startswith("+") else raw_phone
        else:
            display_phone = "N/A"
        display_email = lead.email or "N/A"

    lines = [
        "📋 *HISTORICAL TELECRM LEAD*",
        "━━━━━━━━━━━━━━━━━━━━",
        f"👤 *Name:*    {normalize_name(lead.name) if lead.name else 'N/A'}",
        f"📱 *Phone:*   {display_phone}",
        f"📧 *Email:*   {display_email}",
        f"🌐 *Source:*  {lead.source or 'TeleCRM'}",
    ]
    if designation:
        lines.append(f"💼 *Designation:* {designation}")
    if current_status:
        lines.append(f"🎯 *Profile:* {current_status}")
    if course:
        lines.append(f"📚 *Course:*  {course}")
    if city:
        lines.append(f"🏙️ *City:*    {city}")

    lines.extend([
        f"📌 *Lead Status:* {lead.status or 'N/A'}",
        f"🆔 *CRM ID:*  {lead.lead_id or 'N/A'}",
        f"🕐 *TeleCRM Date:* {time_str}",
    ])
    return "\n".join(lines)


def sync_historical_campaign_webhook_status(
    db: Session,
    wamid: str,
    comm_event_id: Optional[int],
    status_val: str,
    provider_dt: datetime,
    error_summary: Optional[str] = None,
    is_retryable: Optional[bool] = None,
) -> None:
    """
    Mirror Meta Cloud API delivery status webhook updates onto HistoricalCampaignEvent rows.
    """
    if not wamid and not comm_event_id:
        return
    try:
        query = db.query(models.HistoricalCampaignEvent).filter(
            models.HistoricalCampaignEvent.channel == "whatsapp"
        )
        if wamid and comm_event_id:
            from sqlalchemy import or_
            query = query.filter(
                or_(
                    models.HistoricalCampaignEvent.provider_message_id == wamid,
                    models.HistoricalCampaignEvent.communication_event_id == comm_event_id,
                )
            )
        elif wamid:
            query = query.filter(models.HistoricalCampaignEvent.provider_message_id == wamid)
        else:
            query = query.filter(models.HistoricalCampaignEvent.communication_event_id == comm_event_id)

        hist_event = query.first()
        if not hist_event:
            return

        hist_event.provider_response_status = status_val
        if status_val == "sent":
            if hist_event.status not in ("DELIVERED",):
                hist_event.status = "SENT"
            if not hist_event.sent_at:
                hist_event.sent_at = provider_dt
        elif status_val in ("delivered", "read"):
            hist_event.status = "DELIVERED"
            hist_event.delivered_at = provider_dt
            if not hist_event.sent_at:
                hist_event.sent_at = provider_dt
        elif status_val == "failed":
            hist_event.status = "FAILED"
            hist_event.error_reason = error_summary or "Meta webhook reported delivery failure"
        logger.info(
            f"HIST_CAMPAIGN_WEBHOOK_SYNC | hist_event_id={hist_event.id} | "
            f"wamid={wamid} | status={hist_event.status}"
        )
    except Exception as exc:
        logger.warning(f"HIST_CAMPAIGN_WEBHOOK_SYNC_ERROR | wamid={wamid} | error={exc}")


class HistoricalTeleCRMCampaignService:
    """
    Dedicated orchestrator and background worker for the Historical TeleCRM Outreach Campaign.
    """

    def __init__(self) -> None:
        self._worker_task: Optional[asyncio.Task] = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self._wake_event: asyncio.Event = asyncio.Event()
        self._worker_id: str = f"hist_telecrm_{socket.gethostname()}_{uuid.uuid4().hex[:6]}"

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start_worker(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._stop_event.clear()
        self._worker_task = asyncio.create_task(self._worker_loop())
        logger.info(
            f"HIST_TELECRM_WORKER_STARTED | worker_id={self._worker_id} | "
            f"campaign_enabled={getattr(settings, 'HISTORICAL_TELECRM_CAMPAIGN_ENABLED', False)}"
        )

    async def stop_worker(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            return
        self._stop_event.set()
        self._wake_event.set()
        try:
            await self._worker_task
        except asyncio.CancelledError:
            pass
        logger.info(f"HIST_TELECRM_WORKER_STOPPED | worker_id={self._worker_id}")

    def wake_worker(self) -> None:
        self._wake_event.set()

    def get_worker_status(self) -> Dict[str, Any]:
        running = self._worker_task is not None and not self._worker_task.done()
        return {
            "worker_id": self._worker_id,
            "task_running": running,
            "campaign_enabled": bool(getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False)),
            "outbound_automation_enabled": bool(getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)),
            "catchup_campaign_enabled": bool(getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False)),
        }

    # ------------------------------------------------------------------
    # Explicit Consent Validation Layer (Section 6)
    # ------------------------------------------------------------------

    @classmethod
    def evaluate_channel_consent(
        cls,
        db: Optional[Session],
        lead: Optional[models.Lead],
        channel: str,
        *,
        require_provenance: bool = False,
    ) -> ConsentEvaluation:
        """
        Explicit consent check per lead and per channel.
        NEVER interprets absence of opt-out as affirmative marketing consent.
        NEVER invents consent timestamps or consent sources.
        """
        norm_channel = str(channel or "").strip().lower()
        if norm_channel in ("crm_group", "internal_group", "operational_group"):
            return ConsentEvaluation(
                channel="crm_group",
                status="OPERATIONAL_EXEMPT",
                granted=True,
                consent_source="internal_operational_notification",
                consent_timestamp=None,
                evidence_ref="operational_internal_crm_notification",
            )

        if lead is None:
            return ConsentEvaluation(
                channel=norm_channel or channel,
                status="DENIED",
                granted=False,
                exclusion_reason="LEAD_NOT_FOUND",
            )

        if norm_channel not in MARKETING_CHANNELS:
            return ConsentEvaluation(
                channel=norm_channel,
                status="DENIED",
                granted=False,
                exclusion_reason=f"UNSUPPORTED_CHANNEL_{norm_channel}",
            )

        channel = norm_channel

        # 1. Recipient-level opt-out always overrides any prior consent
        if getattr(lead, "opted_out", False):
            return ConsentEvaluation(
                channel=channel,
                status="OPTED_OUT",
                granted=False,
                consent_timestamp=_parse_optional_timestamp(getattr(lead, "opted_out_at", None)),
                exclusion_reason="RECIPIENT_OPTED_OUT",
            )
        if getattr(lead, "marketing_opted_out", False):
            return ConsentEvaluation(
                channel=channel,
                status="OPTED_OUT",
                granted=False,
                consent_timestamp=_parse_optional_timestamp(getattr(lead, "marketing_opted_out_at", None)),
                exclusion_reason="MARKETING_OPTED_OUT",
            )
        if channel == "email" and getattr(lead, "email_opted_out", False):
            return ConsentEvaluation(
                channel=channel,
                status="OPTED_OUT",
                granted=False,
                consent_timestamp=_parse_optional_timestamp(getattr(lead, "email_opted_out_at", None)),
                exclusion_reason="EMAIL_UNSUBSCRIBED",
            )
        if channel == "whatsapp" and getattr(lead, "whatsapp_opted_out", False):
            return ConsentEvaluation(
                channel=channel,
                status="OPTED_OUT",
                granted=False,
                consent_timestamp=_parse_optional_timestamp(getattr(lead, "whatsapp_opted_out_at", None)),
                exclusion_reason="WHATSAPP_OPTED_OUT",
            )

        # 2. Explicit LeadConsentRecord in DB
        if db is not None and getattr(lead, "id", None) is not None:
            rec = (
                db.query(models.LeadConsentRecord)
                .filter(
                    models.LeadConsentRecord.lead_id == lead.id,
                    models.LeadConsentRecord.channel == channel,
                )
                .order_by(models.LeadConsentRecord.id.desc())
                .first()
            )
            if isinstance(rec, models.LeadConsentRecord):
                ts_iso = _parse_optional_timestamp(rec.consent_timestamp)
                src_clean = str(rec.consent_source).strip() if rec.consent_source else ""
                if rec.revoked_at is not None or not rec.consent_granted:
                    sub_reason = "revoked" if rec.revoked_at is not None else "denied"
                    return ConsentEvaluation(
                        channel=channel,
                        status="DENIED",
                        granted=False,
                        consent_source=src_clean or None,
                        consent_timestamp=ts_iso,
                        evidence_ref=f"lead_consent_records:{rec.id}:{sub_reason}",
                        exclusion_reason="CONSENT_REVOKED_OR_DENIED",
                    )
                if not src_clean or not ts_iso:
                    reason = (
                        "MISSING_CONSENT_SOURCE"
                        if not src_clean
                        else "MISSING_CONSENT_TIMESTAMP"
                    )
                    return ConsentEvaluation(
                        channel=channel,
                        status="UNAVAILABLE_PENDING_REVIEW",
                        granted=False,
                        consent_source=src_clean or None,
                        consent_timestamp=ts_iso,
                        evidence_ref=f"lead_consent_records:{rec.id}:incomplete_provenance",
                        exclusion_reason=reason,
                    )
                return ConsentEvaluation(
                    channel=channel,
                    status="GRANTED",
                    granted=True,
                    consent_source=src_clean,
                    consent_timestamp=ts_iso,
                    evidence_ref=rec.evidence_reference or None,
                )

        # 3. Inspect imported TeleCRM lead.data / fields for documented channel consent
        from app.utils.comm_utils import (
            collect_nested_consent_entries,
            collect_payload_containers,
            get_channel_consent_field_keys,
            is_disallowed_consent_marker,
            is_generated_fallback_evidence_ref,
            resolve_campaign_provenance_source,
        )
        raw_data = lead.data if isinstance(getattr(lead, "data", None), dict) else {}
        named_containers, _ = collect_payload_containers(raw_data)
        containers = tuple(named_containers)
        plain_containers = [c for _, c in containers]
        nested_consent_entries = collect_nested_consent_entries(named_containers, channel)

        def _first_in_containers(*keys: str) -> Any:
            for _, c in containers:
                if not isinstance(c, dict):
                    continue
                for k in keys:
                    v = c.get(k)
                    if v is not None and (not isinstance(v, str) or v.strip() != ""):
                        return v
            return None

        def _extract_meta(prefix: str) -> Tuple[Optional[str], Optional[str], Any]:
            aliases = [prefix] + (["wa"] if prefix == "whatsapp" else [])
            src = _first_in_containers(*(f"{pfx}_consent_source" for pfx in aliases))
            if src is None or not str(src).strip():
                src = _first_in_containers("consent_source", "opt_in_source")
            if src is None or not str(src).strip():
                src = resolve_campaign_provenance_source(getattr(lead, "source", None), raw_data, plain_containers)
            ts_raw = _first_in_containers(
                *(f"{pfx}_consent_timestamp" for pfx in aliases),
                *(f"{pfx}_consent_at" for pfx in aliases),
            )
            if ts_raw is None or str(ts_raw).strip() == "":
                ts_raw = _first_in_containers(
                    "consent_timestamp",
                    "consent_at",
                    "opt_in_timestamp",
                    "consent_given_at",
                    "leadgen_created_time",
                    "form_submitted_at",
                    "source_timestamp",
                    "created_on",
                    "createdAt",
                    "created_at",
                    "submitted_at",
                )
            src_str = str(src).strip() if src is not None and str(src).strip() else None
            return src_str, _parse_optional_timestamp(ts_raw), ts_raw

        def _extract_evidence_ref(prefix: str, default_ref: Optional[str] = None) -> Optional[str]:
            aliases = [prefix] + (["wa"] if prefix == "whatsapp" else [])
            ev_val = _first_in_containers(
                *(f"{pfx}_consent_evidence_reference" for pfx in aliases),
                *(f"{pfx}_consent_evidence_ref" for pfx in aliases),
                *(f"{pfx}_consent_evidence" for pfx in aliases),
                *(f"{pfx}_evidence_reference" for pfx in aliases),
                *(f"{pfx}_evidence_ref" for pfx in aliases),
                "consent_evidence_reference",
                "consent_evidence_ref",
                "consent_evidence",
                "evidence_reference",
                "evidence_ref",
            )
            if ev_val is not None and str(ev_val).strip():
                return str(ev_val).strip()
            return default_ref

        def _extract_revoked_at(prefix: str) -> Optional[str]:
            aliases = [prefix] + (["wa"] if prefix == "whatsapp" else [])
            rev_val = _first_in_containers(*(f"{pfx}_revoked_at" for pfx in aliases))
            if rev_val is None or str(rev_val).strip() == "":
                rev_val = _first_in_containers("revoked_at")
            return _parse_optional_timestamp(rev_val)

        def _validate_data_grant(
            src_val: Optional[str],
            ts_iso_val: Optional[str],
            ts_raw_val: Any,
            evidence_ref: Optional[str],
        ) -> ConsentEvaluation:
            # Reject invalid non-empty timestamp even when provenance is optional
            if ts_raw_val is not None and str(ts_raw_val).strip() != "" and not ts_iso_val:
                return ConsentEvaluation(
                    channel=channel,
                    status="UNAVAILABLE_PENDING_REVIEW",
                    granted=False,
                    consent_source=src_val,
                    consent_timestamp=None,
                    evidence_ref=evidence_ref,
                    exclusion_reason="INVALID_CONSENT_TIMESTAMP",
                )
            if ts_iso_val:
                try:
                    ts_dt = datetime.fromisoformat(ts_iso_val)
                    if ts_dt > datetime.now(tz=timezone.utc) + timedelta(minutes=5):
                        return ConsentEvaluation(
                            channel=channel,
                            status="UNAVAILABLE_PENDING_REVIEW",
                            granted=False,
                            consent_source=src_val,
                            consent_timestamp=ts_iso_val,
                            evidence_ref=evidence_ref,
                            exclusion_reason="FUTURE_CONSENT_TIMESTAMP",
                        )
                except ValueError:
                    return ConsentEvaluation(
                        channel=channel,
                        status="UNAVAILABLE_PENDING_REVIEW",
                        granted=False,
                        consent_source=src_val,
                        consent_timestamp=None,
                        evidence_ref=evidence_ref,
                        exclusion_reason="INVALID_CONSENT_TIMESTAMP",
                    )
            if src_val and is_disallowed_consent_marker(src_val):
                return ConsentEvaluation(
                    channel=channel,
                    status="UNAVAILABLE_PENDING_REVIEW",
                    granted=False,
                    consent_source=src_val,
                    consent_timestamp=ts_iso_val,
                    evidence_ref=evidence_ref,
                    exclusion_reason="INVALID_CONSENT_SOURCE",
                )
            if evidence_ref and (
                is_disallowed_consent_marker(evidence_ref)
                or is_generated_fallback_evidence_ref(evidence_ref)
            ):
                return ConsentEvaluation(
                    channel=channel,
                    status="UNAVAILABLE_PENDING_REVIEW",
                    granted=False,
                    consent_source=src_val,
                    consent_timestamp=ts_iso_val,
                    evidence_ref=None,
                    exclusion_reason="INVALID_EVIDENCE_REFERENCE",
                )
            if require_provenance:
                if not src_val:
                    return ConsentEvaluation(
                        channel=channel,
                        status="UNAVAILABLE_PENDING_REVIEW",
                        granted=False,
                        consent_source=None,
                        consent_timestamp=ts_iso_val,
                        evidence_ref=evidence_ref,
                        exclusion_reason="MISSING_CONSENT_SOURCE",
                    )
                if not ts_iso_val:
                    return ConsentEvaluation(
                        channel=channel,
                        status="UNAVAILABLE_PENDING_REVIEW",
                        granted=False,
                        consent_source=src_val,
                        consent_timestamp=None,
                        evidence_ref=evidence_ref,
                        exclusion_reason="MISSING_CONSENT_TIMESTAMP",
                    )
            return ConsentEvaluation(
                channel=channel,
                status="GRANTED",
                granted=True,
                consent_source=src_val,
                consent_timestamp=ts_iso_val,
                evidence_ref=evidence_ref,
            )

        # Detect conflicting or ambiguous consent signals across nested & flat TeleCRM keys
        channel_keys = get_channel_consent_field_keys(channel)
        observed_parsed: List[Optional[bool]] = []
        for _, cn_val in nested_consent_entries:
            if isinstance(cn_val, dict):
                raw_cn = cn_val.get("granted", cn_val.get("opt_in", cn_val.get("selection", cn_val.get("status"))))
                if raw_cn is not None and (not isinstance(raw_cn, str) or raw_cn.strip() != ""):
                    observed_parsed.append(_parse_bool_consent(raw_cn))
            else:
                observed_parsed.append(_parse_bool_consent(cn_val))
        for _, container in containers:
            if not isinstance(container, dict):
                continue
            for key in channel_keys:
                if key in container and container[key] is not None:
                    val_k = container[key]
                    if isinstance(val_k, str) and not val_k.strip():
                        continue
                    observed_parsed.append(_parse_bool_consent(val_k))

        if observed_parsed:
            if any(v is None for v in observed_parsed):
                return ConsentEvaluation(
                    channel=channel,
                    status="UNAVAILABLE_PENDING_REVIEW",
                    granted=False,
                    exclusion_reason="AMBIGUOUS_CONSENT_VALUE",
                )
            if True in observed_parsed and False in observed_parsed:
                return ConsentEvaluation(
                    channel=channel,
                    status="DENIED",
                    granted=False,
                    exclusion_reason="CONFLICTING_CONSENT_SIGNALS",
                )

        # 3a. Nested consent.<channel> across all containers
        channel_nested = nested_consent_entries[0][1] if nested_consent_entries else None
        if isinstance(channel_nested, dict):
            parsed = _parse_bool_consent(
                channel_nested.get(
                    "granted",
                    channel_nested.get("opt_in", channel_nested.get("selection", channel_nested.get("status"))),
                )
            )
            src_raw = channel_nested.get("source") or channel_nested.get("consent_source")
            src = str(src_raw).strip() if src_raw is not None and str(src_raw).strip() else None
            ts_raw = (
                channel_nested.get("timestamp")
                or channel_nested.get("at")
                or channel_nested.get("consent_timestamp")
            )
            ts_iso = _parse_optional_timestamp(ts_raw)
            if not src or not ts_iso:
                fallback_src, fallback_ts_iso, fallback_ts_raw = _extract_meta(channel)
                src = src or fallback_src
                if ts_raw is None or str(ts_raw).strip() == "":
                    ts_iso = fallback_ts_iso
                    ts_raw = fallback_ts_raw
            ev_nested = (
                channel_nested.get("evidence_reference")
                or channel_nested.get("evidence_ref")
                or channel_nested.get("proof_id")
                or channel_nested.get("consent_id")
                or channel_nested.get("form_submission_id")
                or channel_nested.get("proof_url")
            )
            ev_ref_str = str(ev_nested).strip() if ev_nested is not None and str(ev_nested).strip() else None
            if channel_nested.get("revoked_at") is not None:
                return ConsentEvaluation(
                    channel=channel,
                    status="DENIED",
                    granted=False,
                    consent_source=src,
                    consent_timestamp=_parse_optional_timestamp(channel_nested.get("revoked_at")) or ts_iso,
                    evidence_ref=ev_ref_str,
                    exclusion_reason="CONSENT_REVOKED_OR_DENIED",
                )
            if parsed is False:
                return ConsentEvaluation(
                    channel=channel,
                    status="DENIED",
                    granted=False,
                    consent_source=src,
                    consent_timestamp=ts_iso,
                    evidence_ref=ev_ref_str,
                    exclusion_reason="CHANNEL_CONSENT_DENIED",
                )
            if parsed is True:
                return _validate_data_grant(src, ts_iso, ts_raw, ev_ref_str)
        elif channel_nested is not None:
            parsed = _parse_bool_consent(channel_nested)
            src, ts_iso, ts_raw = _extract_meta(channel)
            ev_ref = _extract_evidence_ref(channel, None)
            if parsed is False:
                return ConsentEvaluation(
                    channel=channel,
                    status="DENIED",
                    granted=False,
                    consent_source=src,
                    consent_timestamp=ts_iso,
                    evidence_ref=ev_ref,
                    exclusion_reason="CHANNEL_CONSENT_DENIED",
                )
            if parsed is True:
                return _validate_data_grant(src, ts_iso, ts_raw, ev_ref)

        # 3b. Channel-specific flat keys in fields or raw_data
        channel_keys = get_channel_consent_field_keys(channel)
        for container_name, container in containers:
            if not isinstance(container, dict):
                continue
            for key in channel_keys:
                if key in container and container[key] is not None:
                    val_k = container[key]
                    if isinstance(val_k, str) and not val_k.strip():
                        continue
                    parsed = _parse_bool_consent(val_k)
                    src, ts_iso, ts_raw = _extract_meta(channel)
                    rev_iso = _extract_revoked_at(channel)
                    ev_ref = _extract_evidence_ref(channel, None)
                    if rev_iso is not None:
                        return ConsentEvaluation(
                            channel=channel,
                            status="DENIED",
                            granted=False,
                            consent_source=src,
                            consent_timestamp=rev_iso or ts_iso,
                            evidence_ref=ev_ref,
                            exclusion_reason="CONSENT_REVOKED_OR_DENIED",
                        )
                    if parsed is False:
                        return ConsentEvaluation(
                            channel=channel,
                            status="DENIED",
                            granted=False,
                            consent_source=src,
                            consent_timestamp=ts_iso,
                            evidence_ref=ev_ref,
                            exclusion_reason="CHANNEL_CONSENT_DENIED",
                        )
                    if parsed is True:
                        return _validate_data_grant(src, ts_iso, ts_raw, ev_ref)

        # 3b-ii. Explicit channel revocation timestamp even when grant key is absent
        flat_rev_iso = _extract_revoked_at(channel)
        if flat_rev_iso is not None:
            src, _, _ = _extract_meta(channel)
            return ConsentEvaluation(
                channel=channel,
                status="DENIED",
                granted=False,
                consent_source=src,
                consent_timestamp=flat_rev_iso,
                evidence_ref=_extract_evidence_ref(channel, None),
                exclusion_reason="CONSENT_REVOKED_OR_DENIED",
            )

        # 3b-iii. Explicit Do-Not-Contact / DNC / DND / unsubscribe flags always block outreach
        from app.utils.comm_utils import (
            DO_NOT_CONTACT_FIELD_ALIASES,
            _GENERAL_CHANNEL_TOKENS,
            collect_general_consent_entries,
            extract_field_data_general_consent,
            extract_telecrm_actions_authorization,
            get_general_consent_field_keys,
            is_email_only_permission_text,
            is_enquiry_only_scope,
        )
        for _, container in containers:
            if not isinstance(container, dict):
                continue
            for dnc_key in DO_NOT_CONTACT_FIELD_ALIASES:
                if dnc_key in container and container[dnc_key] is not None:
                    dnc_parsed = _parse_bool_consent(container[dnc_key])
                    if dnc_parsed is True:
                        return ConsentEvaluation(
                            channel=channel,
                            status="OPTED_OUT",
                            granted=False,
                            exclusion_reason="EXPLICIT_DO_NOT_CONTACT",
                        )

        # 3b-iv. Explicit opt-out/denial recorded in TeleCRM actions / activity history
        actions_auth = extract_telecrm_actions_authorization(raw_data)
        if actions_auth and actions_auth.get("classification") == "DENIED":
            return ConsentEvaluation(
                channel=channel,
                status="DENIED",
                granted=False,
                consent_source=actions_auth.get("source"),
                consent_timestamp=actions_auth.get("timestamp"),
                evidence_ref=actions_auth.get("evidence_ref"),
                exclusion_reason="ACTIVITY_HISTORY_OPT_OUT_OR_DENIAL",
            )

        # 3c. Explicit consented_channels list (channel-specific OR general business tokens)
        consented_channels = _first_in_containers("consented_channels")
        if isinstance(consented_channels, (list, tuple, set)):
            normalized_channels = {str(c).strip().lower() for c in consented_channels}
            src, ts_iso, ts_raw = _extract_meta(channel)
            ev_ref = _extract_evidence_ref(channel, None)
            if channel in normalized_channels:
                return _validate_data_grant(src, ts_iso, ts_raw, ev_ref)
            if channel == "whatsapp" and (normalized_channels & _GENERAL_CHANNEL_TOKENS):
                gen_res = _validate_data_grant(src, ts_iso, ts_raw, ev_ref)
                if gen_res.granted:
                    return ConsentEvaluation(
                        channel=channel,
                        status="GENERAL_PERMISSION_GRANTED",
                        granted=True,
                        consent_source=gen_res.consent_source,
                        consent_timestamp=gen_res.consent_timestamp,
                        evidence_ref=gen_res.evidence_ref,
                    )
                return gen_res
            return ConsentEvaluation(
                channel=channel,
                status="DENIED",
                granted=False,
                consent_source=src,
                consent_timestamp=ts_iso,
                evidence_ref=ev_ref,
                exclusion_reason="CHANNEL_NOT_IN_CONSENTED_CHANNELS",
            )

        # 3d. Explicit channel-specific opt-in/denial in Facebook/TeleCRM field_data arrays
        from app.utils.comm_utils import extract_field_data_channel_consent
        fd_consent = extract_field_data_channel_consent(
            raw_data,
            channel,
            raw_source=getattr(lead, "source", None),
        )
        if fd_consent is not None:
            if fd_consent.get("conflict"):
                return ConsentEvaluation(
                    channel=channel,
                    status="DENIED",
                    granted=False,
                    consent_source=fd_consent.get("source"),
                    consent_timestamp=fd_consent.get("timestamp"),
                    evidence_ref=fd_consent.get("evidence_ref"),
                    exclusion_reason="CONFLICTING_CONSENT_SIGNALS",
                )
            if fd_consent.get("ambiguous"):
                return ConsentEvaluation(
                    channel=channel,
                    status="UNAVAILABLE_PENDING_REVIEW",
                    granted=False,
                    consent_source=fd_consent.get("source"),
                    consent_timestamp=fd_consent.get("timestamp"),
                    evidence_ref=fd_consent.get("evidence_ref"),
                    exclusion_reason="AMBIGUOUS_CONSENT_VALUE",
                )
            if fd_consent.get("granted") is False:
                return ConsentEvaluation(
                    channel=channel,
                    status="DENIED",
                    granted=False,
                    consent_source=fd_consent.get("source"),
                    consent_timestamp=fd_consent.get("timestamp"),
                    evidence_ref=fd_consent.get("evidence_ref"),
                    exclusion_reason="CHANNEL_CONSENT_DENIED",
                )
            if fd_consent.get("granted") is True:
                return _validate_data_grant(
                    fd_consent.get("source"),
                    fd_consent.get("timestamp"),
                    fd_consent.get("timestamp_raw"),
                    fd_consent.get("evidence_ref"),
                )

        # 3e. Genuine general business communication permission (Meta Business Messaging Policy:
        # WhatsApp-specific checkbox is NOT required when customer granted general permission
        # to receive communications from Analytics Avenue). Email-only statements never apply.
        if channel == "whatsapp":
            gen_keys = get_general_consent_field_keys()
            gen_nested_entries = collect_general_consent_entries(named_containers)
            gen_observed: List[Optional[bool]] = []
            gen_src: Optional[str] = None
            gen_ts_raw: Any = None
            gen_ts_iso: Optional[str] = None
            gen_ev_ref: Optional[str] = None
            gen_rev_iso: Optional[str] = None
            gen_text: Optional[str] = None
            gen_scope: Optional[str] = None

            for _, g_entry in gen_nested_entries:
                if isinstance(g_entry, dict):
                    g_txt = g_entry.get("permission_text") or g_entry.get("consent_text") or g_entry.get("disclaimer_text")
                    if is_email_only_permission_text(g_txt):
                        continue
                    g_raw = g_entry.get("granted", g_entry.get("opt_in", g_entry.get("selection", g_entry.get("status"))))
                    if g_raw is not None and (not isinstance(g_raw, str) or g_raw.strip() != ""):
                        gen_observed.append(_parse_bool_consent(g_raw))
                    gen_text = gen_text or g_txt
                    gen_src = gen_src or g_entry.get("source") or g_entry.get("consent_source")
                    if gen_ts_raw is None or (isinstance(gen_ts_raw, str) and not gen_ts_raw.strip()):
                        gen_ts_raw = g_entry.get("timestamp") or g_entry.get("at") or g_entry.get("consent_timestamp")
                    if g_entry.get("revoked_at") is not None:
                        gen_rev_iso = gen_rev_iso or _parse_optional_timestamp(g_entry.get("revoked_at"))
                    gen_scope = gen_scope or g_entry.get("scope") or g_entry.get("permission_scope")
                    gen_ev_ref = gen_ev_ref or (
                        g_entry.get("evidence_reference")
                        or g_entry.get("evidence_ref")
                        or g_entry.get("proof_id")
                        or g_entry.get("consent_id")
                        or g_entry.get("form_submission_id")
                    )
                elif g_entry is not None:
                    gen_observed.append(_parse_bool_consent(g_entry))

            for _, container in containers:
                if not isinstance(container, dict):
                    continue
                for gkey in gen_keys:
                    if gkey in container and container[gkey] is not None:
                        gv = container[gkey]
                        if isinstance(gv, str) and not gv.strip():
                            continue
                        gen_observed.append(_parse_bool_consent(gv))

            if gen_rev_iso is not None:
                return ConsentEvaluation(
                    channel=channel,
                    status="DENIED",
                    granted=False,
                    consent_source=gen_src,
                    consent_timestamp=gen_rev_iso,
                    evidence_ref=gen_ev_ref,
                    exclusion_reason="CONSENT_REVOKED_OR_DENIED",
                )

            if gen_observed:
                g_text_fallback = gen_text or _first_in_containers(
                    "general_permission_text", "communication_permission_text", "permission_text", "consent_text", "disclaimer_text"
                )
                if not is_email_only_permission_text(g_text_fallback):
                    if any(v is None for v in gen_observed):
                        return ConsentEvaluation(
                            channel=channel,
                            status="UNAVAILABLE_PENDING_REVIEW",
                            granted=False,
                            exclusion_reason="AMBIGUOUS_CONSENT_VALUE",
                        )
                    if True in gen_observed and False in gen_observed:
                        return ConsentEvaluation(
                            channel=channel,
                            status="DENIED",
                            granted=False,
                            exclusion_reason="CONFLICTING_CONSENT_SIGNALS",
                        )
                    if gen_src is None or not str(gen_src).strip():
                        gen_src = _first_in_containers("general_consent_source", "consent_source", "opt_in_source")
                        if gen_src is None or not str(gen_src).strip():
                            gen_src = resolve_campaign_provenance_source(getattr(lead, "source", None), raw_data, plain_containers)
                    if gen_ts_raw is None or (isinstance(gen_ts_raw, str) and not gen_ts_raw.strip()):
                        gen_ts_raw = _first_in_containers(
                            "general_consent_timestamp", "general_consent_at",
                            "consent_timestamp", "consent_at", "opt_in_timestamp", "consent_given_at",
                            "leadgen_created_time", "form_submitted_at", "source_timestamp",
                            "created_on", "createdAt", "created_at", "submitted_at",
                        )
                    gen_ts_iso = _parse_optional_timestamp(gen_ts_raw)
                    if gen_ev_ref is None:
                        gen_ev_ref = _first_in_containers(
                            "general_consent_evidence_ref", "consent_evidence_reference",
                            "consent_evidence_ref", "consent_evidence", "evidence_reference", "evidence_ref",
                        )
                    gen_src_str = str(gen_src).strip() if gen_src is not None and str(gen_src).strip() else None
                    gen_ev_str = str(gen_ev_ref).strip() if gen_ev_ref is not None and str(gen_ev_ref).strip() else None

                    if False in gen_observed:
                        return ConsentEvaluation(
                            channel=channel,
                            status="DENIED",
                            granted=False,
                            consent_source=gen_src_str,
                            consent_timestamp=gen_ts_iso,
                            evidence_ref=gen_ev_str,
                            exclusion_reason="CHANNEL_CONSENT_DENIED",
                        )
                    if is_enquiry_only_scope(gen_scope):
                        return ConsentEvaluation(
                            channel=channel,
                            status="UNAVAILABLE_PENDING_REVIEW",
                            granted=False,
                            consent_source=gen_src_str,
                            consent_timestamp=gen_ts_iso,
                            evidence_ref=gen_ev_str,
                            exclusion_reason="ENQUIRY_RESPONSE_ONLY_NOT_MARKETING",
                        )
                    g_val_res = _validate_data_grant(gen_src_str, gen_ts_iso, gen_ts_raw, gen_ev_str)
                    if g_val_res.granted:
                        return ConsentEvaluation(
                            channel=channel,
                            status="GENERAL_PERMISSION_GRANTED",
                            granted=True,
                            consent_source=g_val_res.consent_source,
                            consent_timestamp=g_val_res.consent_timestamp,
                            evidence_ref=g_val_res.evidence_ref,
                        )
                    return g_val_res

            # General permission inside field_data / form_fields / custom_fields arrays
            fd_gen = extract_field_data_general_consent(raw_data, raw_source=getattr(lead, "source", None))
            if fd_gen is not None:
                if fd_gen.get("conflict"):
                    return ConsentEvaluation(
                        channel=channel,
                        status="DENIED",
                        granted=False,
                        consent_source=fd_gen.get("source"),
                        consent_timestamp=fd_gen.get("timestamp"),
                        evidence_ref=fd_gen.get("evidence_ref"),
                        exclusion_reason="CONFLICTING_CONSENT_SIGNALS",
                    )
                if fd_gen.get("ambiguous"):
                    return ConsentEvaluation(
                        channel=channel,
                        status="UNAVAILABLE_PENDING_REVIEW",
                        granted=False,
                        consent_source=fd_gen.get("source"),
                        consent_timestamp=fd_gen.get("timestamp"),
                        evidence_ref=fd_gen.get("evidence_ref"),
                        exclusion_reason="AMBIGUOUS_CONSENT_VALUE",
                    )
                if fd_gen.get("granted") is False:
                    return ConsentEvaluation(
                        channel=channel,
                        status="DENIED",
                        granted=False,
                        consent_source=fd_gen.get("source"),
                        consent_timestamp=fd_gen.get("timestamp"),
                        evidence_ref=fd_gen.get("evidence_ref"),
                        exclusion_reason="CHANNEL_CONSENT_DENIED",
                    )
                if fd_gen.get("granted") is True:
                    g_val_res = _validate_data_grant(
                        fd_gen.get("source"),
                        fd_gen.get("timestamp"),
                        fd_gen.get("timestamp_raw"),
                        fd_gen.get("evidence_ref"),
                    )
                    if g_val_res.granted:
                        return ConsentEvaluation(
                            channel=channel,
                            status="GENERAL_PERMISSION_GRANTED",
                            granted=True,
                            consent_source=g_val_res.consent_source,
                            consent_timestamp=g_val_res.consent_timestamp,
                            evidence_ref=g_val_res.evidence_ref,
                        )
                    return g_val_res

            # Explicit general/WhatsApp permission documented in TeleCRM activity history
            if actions_auth and actions_auth.get("classification") == "GENERAL_PERMISSION":
                a_res = _validate_data_grant(
                    actions_auth.get("source"),
                    actions_auth.get("timestamp"),
                    actions_auth.get("timestamp"),
                    actions_auth.get("evidence_ref"),
                )
                if a_res.granted:
                    return ConsentEvaluation(
                        channel=channel,
                        status="GENERAL_PERMISSION_GRANTED",
                        granted=True,
                        consent_source=a_res.consent_source,
                        consent_timestamp=a_res.consent_timestamp,
                        evidence_ref=a_res.evidence_ref,
                    )

        # 4. Unavailable -> fail closed, leave suppressed pending review
        return ConsentEvaluation(
            channel=channel,
            status="UNAVAILABLE_PENDING_REVIEW",
            granted=False,
            consent_source=None,
            consent_timestamp=None,
            evidence_ref=None,
            exclusion_reason="CONSENT_EVIDENCE_UNAVAILABLE_PENDING_REVIEW",
        )

    @classmethod
    def record_consent(
        cls,
        db: Session,
        lead_id: int,
        channel: str,
        consent_granted: bool,
        consent_source: str,
        consent_timestamp: datetime,
        evidence_reference: Optional[str] = None,
        recorded_by: Optional[str] = None,
        revoked_at: Optional[datetime] = None,
        selection: Optional[str] = None,
        permission_text: Optional[str] = None,
        permission_scope: Optional[str] = None,
    ) -> models.LeadConsentRecord:
        """
        Persist explicit, provenance-backed recipient consent evidence.
        Requires non-empty consent_source and explicit consent_timestamp.
        Idempotent when identical state is re-recorded; logs transition history in AuditLog.
        """
        if channel not in MARKETING_CHANNELS:
            raise ValueError(f"Unsupported consent channel: {channel}")
        if not consent_source or not str(consent_source).strip():
            raise ValueError("consent_source is required and cannot be invented")
        if consent_timestamp is None:
            raise ValueError("consent_timestamp is required and cannot be invented")

        lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()
        if not lead:
            raise ValueError(f"Lead {lead_id} not found")

        ts_utc = _to_utc(consent_timestamp)
        src_clean = consent_source.strip()
        ev_clean = str(evidence_reference).strip() if evidence_reference and str(evidence_reference).strip() else None
        sel_clean = str(selection).strip() if selection is not None and str(selection).strip() else None
        text_clean = str(permission_text).strip() if permission_text and str(permission_text).strip() else None
        scope_clean = (
            str(permission_scope).strip()
            if permission_scope and str(permission_scope).strip()
            else f"marketing_{channel}"
        )
        granted_bool = bool(consent_granted)
        target_revoked_at = None if granted_bool else (_to_utc(revoked_at) or ts_utc)

        existing = (
            db.query(models.LeadConsentRecord)
            .filter(
                models.LeadConsentRecord.lead_id == lead_id,
                models.LeadConsentRecord.channel == channel,
            )
            .order_by(models.LeadConsentRecord.id.desc())
            .first()
        )
        if existing:
            prev_ts = _to_utc(existing.consent_timestamp)
            prev_rev = _to_utc(existing.revoked_at)
            same_rev_state = (prev_rev is None and granted_bool) or (
                not granted_bool and prev_rev is not None and (revoked_at is None or prev_rev == target_revoked_at)
            )
            if (
                bool(existing.consent_granted) == granted_bool
                and (existing.consent_source or "") == src_clean
                and prev_ts == ts_utc
                and (existing.evidence_reference or None) == ev_clean
                and (getattr(existing, "selection", None) or None) == (sel_clean or getattr(existing, "selection", None))
                and (getattr(existing, "permission_text", None) or None) == (text_clean or getattr(existing, "permission_text", None))
                and (getattr(existing, "permission_scope", None) or f"marketing_{channel}") == scope_clean
                and same_rev_state
            ):
                return existing

            prev_snapshot = {
                "consent_granted": bool(existing.consent_granted),
                "consent_source": existing.consent_source,
                "consent_timestamp": prev_ts.isoformat() if prev_ts else None,
                "selection": getattr(existing, "selection", None),
                "permission_text": getattr(existing, "permission_text", None),
                "permission_scope": getattr(existing, "permission_scope", None),
                "evidence_reference": existing.evidence_reference,
                "revoked_at": prev_rev.isoformat() if prev_rev else None,
            }
            event_type = (
                "CONSENT_REVOKED"
                if (existing.consent_granted and not granted_bool)
                else ("CONSENT_UPDATED" if granted_bool else "CONSENT_DENIED")
            )
            existing.consent_granted = granted_bool
            existing.consent_source = src_clean
            existing.consent_timestamp = ts_utc
            existing.evidence_reference = ev_clean
            if sel_clean is not None:
                existing.selection = sel_clean
            if text_clean is not None:
                existing.permission_text = text_clean
            existing.permission_scope = scope_clean
            existing.recorded_by = recorded_by
            existing.revoked_at = None if granted_bool else target_revoked_at
            rec = existing
        else:
            prev_snapshot = None
            event_type = "CONSENT_GRANTED" if granted_bool else "CONSENT_DENIED"
            rec = models.LeadConsentRecord(
                lead_id=lead_id,
                channel=channel,
                consent_granted=granted_bool,
                consent_source=src_clean,
                consent_timestamp=ts_utc,
                selection=sel_clean,
                permission_text=text_clean,
                permission_scope=scope_clean,
                evidence_reference=ev_clean,
                recorded_by=recorded_by,
                revoked_at=target_revoked_at,
            )
            db.add(rec)

        db.add(
            models.AuditLog(
                event_type=event_type,
                lead_id=lead_id,
                phone=getattr(lead, "phone", None),
                details={
                    "channel": channel,
                    "previous": prev_snapshot,
                    "new": {
                        "consent_granted": granted_bool,
                        "consent_source": src_clean,
                        "consent_timestamp": ts_utc.isoformat() if ts_utc else None,
                        "selection": rec.selection,
                        "permission_text": rec.permission_text,
                        "permission_scope": rec.permission_scope,
                        "evidence_reference": ev_clean,
                        "recorded_by": recorded_by,
                        "revoked_at": rec.revoked_at.isoformat() if rec.revoked_at else None,
                    },
                },
                severity="info" if granted_bool else "warning",
            )
        )
        db.commit()
        db.refresh(rec)
        return rec

    @classmethod
    def record_opt_out(
        cls,
        db: Session,
        lead_id: int,
        opt_out_type: str = "marketing",
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Support recipient-level opt-out at any time.
        Marks lead opted_out / marketing_opted_out, revokes consent records, and
        suppresses any pending email/whatsapp historical campaign events.
        """
        lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()
        if not lead:
            raise ValueError(f"Lead {lead_id} not found")

        now = datetime.now(tz=timezone.utc)
        if opt_out_type == "all":
            lead.opted_out = True
            lead.opted_out_at = now
        lead.marketing_opted_out = True
        lead.marketing_opted_out_at = now

        # Revoke consent records
        consent_rows = (
            db.query(models.LeadConsentRecord)
            .filter(models.LeadConsentRecord.lead_id == lead_id)
            .all()
        )
        for rec in consent_rows:
            rec.consent_granted = False
            rec.revoked_at = now

        # Suppress pending/retryable marketing events
        pending_events = (
            db.query(models.HistoricalCampaignEvent)
            .filter(
                models.HistoricalCampaignEvent.lead_id == lead_id,
                models.HistoricalCampaignEvent.channel.in_(list(MARKETING_CHANNELS)),
                models.HistoricalCampaignEvent.status.in_(["PENDING", "RETRY_PENDING"]),
            )
            .all()
        )
        suppressed_ids = []
        supp_reason = reason or ("RECIPIENT_OPTED_OUT" if opt_out_type == "all" else "MARKETING_OPTED_OUT")
        for ev in pending_events:
            ev.status = "SUPPRESSED"
            ev.consent_status = "OPTED_OUT"
            ev.suppression_reason = supp_reason
            suppressed_ids.append(ev.id)

        db.commit()
        return {
            "lead_id": lead_id,
            "opted_out": bool(lead.opted_out),
            "marketing_opted_out": bool(lead.marketing_opted_out),
            "suppressed_event_ids": suppressed_ids,
        }

    # ------------------------------------------------------------------
    # Base Cohort Eligibility & Duplicate Inspection
    # ------------------------------------------------------------------

    @classmethod
    def is_in_telecrm_window(cls, lead: models.Lead) -> Tuple[bool, Optional[str]]:
        created_utc = _to_utc(getattr(lead, "created_at", None))
        if created_utc is None:
            return False, "MISSING_CREATED_AT"
        if created_utc < WINDOW_START_UTC:
            return False, "BEFORE_WINDOW_START"
        if created_utc >= WINDOW_END_EXCLUSIVE_UTC:
            return False, "ON_OR_AFTER_WINDOW_END"
        return True, None

    @classmethod
    def _has_existing_campaign_comm_event(
        cls,
        db: Session,
        lead_id: int,
        channel: str,
        campaign_id: str,
        message_version: str,
    ) -> Tuple[bool, Optional[str]]:
        """
        Check both HistoricalCampaignEvent and CommunicationEvent for duplicate sends
        for the same campaign/channel/message version.
        """
        hist_ev = (
            db.query(models.HistoricalCampaignEvent)
            .filter(
                models.HistoricalCampaignEvent.campaign_id == campaign_id,
                models.HistoricalCampaignEvent.lead_id == lead_id,
                models.HistoricalCampaignEvent.channel == channel,
                models.HistoricalCampaignEvent.message_version == message_version,
                models.HistoricalCampaignEvent.status.in_(list(ACTIVE_OR_SENT_EVENT_STATUSES)),
            )
            .first()
        )
        if hist_ev:
            return True, f"DUPLICATE_CAMPAIGN_EVENT (hist_event_id={hist_ev.id}, status={hist_ev.status})"

        scoped_version = f"{campaign_id}:{message_version}"
        comm_ev = (
            db.query(models.CommunicationEvent)
            .filter(
                models.CommunicationEvent.lead_id == lead_id,
                models.CommunicationEvent.channel == channel,
                models.CommunicationEvent.message_version.in_([scoped_version, campaign_id]),
                models.CommunicationEvent.delivery_status.in_(list(ACTIVE_OR_SENT_COMM_STATUSES)),
            )
            .first()
        )
        if comm_ev:
            return True, f"DUPLICATE_COMM_EVENT (comm_event_id={comm_ev.id}, status={comm_ev.delivery_status})"

        return False, None

    @classmethod
    def evaluate_base_eligibility(cls, lead: models.Lead) -> Tuple[bool, List[str]]:
        """
        Evaluate cohort eligibility criteria (Section 2) without mutating DB.
        Retains historical_import=True and all safety exclusions.
        """
        reasons: List[str] = []

        in_window, window_reason = cls.is_in_telecrm_window(lead)
        if not in_window and window_reason:
            reasons.append(window_reason)

        if not bool(getattr(lead, "historical_import", False)):
            reasons.append("NOT_HISTORICAL_IMPORT")

        if getattr(lead, "deleted", False):
            reasons.append("LEAD_DELETED")

        norm_status = normalize_status_key(getattr(lead, "status", "") or "")
        if norm_status in EXCLUDED_STATUSES:
            reasons.append(f"EXCLUDED_STATUS_{norm_status.upper().replace(' ', '_')}")

        if getattr(lead, "opted_out", False):
            reasons.append("OPTED_OUT")
        if getattr(lead, "marketing_opted_out", False):
            reasons.append("MARKETING_OPTED_OUT")
        if getattr(lead, "is_duplicate", False):
            reasons.append("IS_DUPLICATE")
        if getattr(lead, "handoff_active", False) or getattr(lead, "conversation_state", "") in (
            "HANDOFF_ACTIVE",
            "HANDOFF_REQUESTED",
        ):
            reasons.append("HANDOFF_ACTIVE")
        if getattr(lead, "provider_retry_blocked", False):
            reasons.append("PROVIDER_RETRY_BLOCKED")

        if not getattr(lead, "email", None) or not str(lead.email).strip():
            reasons.append("MISSING_EMAIL")
        elif not validate_email(lead.email):
            reasons.append("INVALID_EMAIL")

        if not getattr(lead, "phone", None) or not str(lead.phone).strip():
            reasons.append("MISSING_PHONE")
        else:
            valid_phone, _, phone_err = validate_phone_number(lead.phone)
            if not valid_phone:
                reasons.append(f"INVALID_PHONE_{phone_err}")

        return len(reasons) == 0, reasons

    # ------------------------------------------------------------------
    # Live Preflight Health & Template Checks
    # ------------------------------------------------------------------

    @classmethod
    async def verify_live_meta_template(
        cls,
        template_name: Optional[str] = None,
        language_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Query live Meta WABA catalog AND validate against MetaTemplateRegistry.
        Never assumes static registry alone proves live approval.
        """
        tmpl = template_name or getattr(
            settings, "HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_NAME", "aa_freshlead_welcome_v1"
        )
        lang = language_code or getattr(
            settings, "HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_LANGUAGE", "en_US"
        )
        spec = MetaTemplateRegistry.get_spec_by_meta_name(tmpl)
        if not spec:
            return {
                "template_name": tmpl,
                "language": lang,
                "registry_valid": False,
                "expected_param_count": None,
                "live_status": "UNREGISTERED",
                "approved": False,
                "error": f"Template {tmpl} not found in MetaTemplateRegistry",
            }

        if spec.expected_param_count != 2 or spec.variables != ["lead_name", "consultant_name"]:
            return {
                "template_name": tmpl,
                "language": lang,
                "registry_valid": False,
                "expected_param_count": spec.expected_param_count,
                "live_status": "PARAM_SPEC_MISMATCH",
                "approved": False,
                "error": f"Expected 2 parameters [lead_name, consultant_name], found {spec.variables}",
            }

        waba_id = getattr(settings, "META_WABA_ID", "")
        token = getattr(settings, "WHATSAPP_CLOUD_ACCESS_TOKEN", "")
        if not waba_id or not token:
            return {
                "template_name": tmpl,
                "language": lang,
                "registry_valid": True,
                "expected_param_count": spec.expected_param_count,
                "expected_variables": spec.variables,
                "live_status": "UNKNOWN",
                "approved": False,
                "reason": "missing_meta_credentials",
            }

        waba_res = await MetaTemplateRegistry.verify_with_meta_waba(waba_id, token)
        if waba_res.get("status") == "SUCCESS":
            catalog = waba_res.get("catalog", {})
            live_status = catalog.get(tmpl, "NOT_FOUND")
            # Cross-check language-specific entry via WhatsAppClient.verify_meta_template
            client_res = await WhatsAppClient().verify_meta_template(tmpl, lang)
            raw_obj = client_res.get("raw") if isinstance(client_res, dict) else None
            live_lang = raw_obj.get("language") if isinstance(raw_obj, dict) else None
            if client_res.get("status") not in (None, "UNKNOWN"):
                live_status = client_res["status"]

            approved = str(live_status).upper() == "APPROVED" and (not live_lang or live_lang == lang)
            return {
                "template_name": tmpl,
                "language": lang,
                "live_language": live_lang,
                "registry_valid": True,
                "expected_param_count": spec.expected_param_count,
                "expected_variables": spec.variables,
                "live_status": live_status,
                "approved": approved,
            }

        return {
            "template_name": tmpl,
            "language": lang,
            "registry_valid": True,
            "expected_param_count": spec.expected_param_count,
            "expected_variables": spec.variables,
            "live_status": "ERROR",
            "approved": False,
            "error": waba_res.get("error") or waba_res.get("data") or waba_res.get("reason"),
        }

    @classmethod
    def check_smtp_status(cls) -> Dict[str, Any]:
        configured = bool(settings.SMTP_HOST and settings.SMTP_USERNAME and settings.SMTP_PASSWORD and settings.SMTP_FROM_EMAIL)
        return {
            "configured": configured,
            "host": settings.SMTP_HOST or None,
            "port": settings.SMTP_PORT,
            "tls": bool(settings.SMTP_TLS),
            "from_email_masked": mask_email(settings.SMTP_FROM_EMAIL) if settings.SMTP_FROM_EMAIL else None,
            "from_name": settings.SMTP_FROM_NAME,
        }

    @classmethod
    async def check_whatsapp_bridge_status(cls) -> Dict[str, Any]:
        bridge_url = (getattr(settings, "WHATSAPP_BRIDGE_URL", "http://localhost:3001") or "").rstrip("/")
        group_name = getattr(settings, "HISTORICAL_TELECRM_GROUP_NAME", "Crm Testing")
        expected_jid = getattr(settings, "HISTORICAL_TELECRM_GROUP_JID", "120363426881135941@g.us")
        result: Dict[str, Any] = {
            "bridge_url": bridge_url,
            "connected": False,
            "bridge_ready": False,
            "status": "unknown",
            "target_group_name": group_name,
            "expected_group_jid": expected_jid,
            "group_found": False,
            "resolved_group_jid": None,
        }
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                r = await client.get(f"{bridge_url}/status")
                if r.status_code == 200:
                    data = r.json()
                    result["status"] = data.get("status", "unknown")
                    result["bridge_ready"] = bool(data.get("bridge_ready", False))
                    result["connected"] = result["status"] == "connected" and result["bridge_ready"]
                else:
                    result["status"] = f"http_{r.status_code}"

                if result["connected"]:
                    gr = await client.get(f"{bridge_url}/groups")
                    if gr.status_code == 200:
                        groups = gr.json().get("groups", [])
                        for g in groups:
                            subj = (g.get("subject") or g.get("name") or "").strip().lower()
                            gid = g.get("id") or g.get("jid")
                            if gid == expected_jid or subj == group_name.strip().lower():
                                result["group_found"] = True
                                result["resolved_group_jid"] = gid
                                break
        except Exception as exc:
            result["status"] = "unreachable"
            result["error"] = str(exc)
        return result

    # ------------------------------------------------------------------
    # Message Previews (Section 8)
    # ------------------------------------------------------------------

    @classmethod
    def build_message_previews(
        cls,
        sample_lead: Optional[models.Lead] = None,
    ) -> Dict[str, Any]:
        """
        Build non-mutating previews for all 3 channels without exposing unnecessary PII.
        """
        preview_lead = sample_lead or models.Lead(
            id=0,
            lead_id="SAMPLE_CRM_ID",
            name="Sample Candidate",
            phone="+919876543210",
            email="candidate@example.com",
            status="Fresh",
            source="TeleCRM",
            created_at=WINDOW_START_UTC + timedelta(days=5),
            data={"fields": {"interested_course": "Data Engineering + GenAI", "city": "Chennai"}},
        )

        # 1. Internal WhatsApp group notification preview (masked PII)
        group_preview = render_historical_group_notification(preview_lead, mask_pii=True)

        # 2. Welcome email HTML & subject preview via existing builder
        display_name = normalize_name(preview_lead.name) if preview_lead.name else "Learner"
        if display_name == "Valued Customer":
            display_name = "Learner"
        created_ist = _to_ist(preview_lead.created_at)
        created_date_str = created_ist.strftime("%d %b %Y") if created_ist else ""
        email_subject, email_plain, email_html = _build_welcome_email(
            name=display_name,
            email=mask_email(preview_lead.email) if sample_lead else preview_lead.email,
            source=preview_lead.source or "TeleCRM",
            created_date=created_date_str,
            lead_id=None,  # Avoid DB lookup side effects in preview
        )

        # 3. Meta WhatsApp template preview with resolved sample params
        wa_tmpl = getattr(settings, "HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
        wa_lang = getattr(settings, "HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_LANGUAGE", "en_US")
        sample_params = MetaTemplateRegistry.extract_parameters_for_stage("fresh_lead_welcome", preview_lead)
        preflight_ok, preflight_msg = MetaTemplateRegistry.validate_preflight(
            template_name=wa_tmpl,
            language_code=wa_lang,
            params=sample_params,
            stage="fresh_lead_welcome",
            lead_id=None,
        )

        return {
            "internal_group_notification": {
                "group_name": getattr(settings, "HISTORICAL_TELECRM_GROUP_NAME", "Crm Testing"),
                "group_jid": getattr(settings, "HISTORICAL_TELECRM_GROUP_JID", "120363426881135941@g.us"),
                "message_type": MessageType.CRM_NOTIFICATION.value,
                "body": group_preview,
            },
            "welcome_email": {
                "template_name": WELCOME_EMAIL_TEMPLATE,
                "template_version": WELCOME_EMAIL_VERSION,
                "subject": email_subject,
                "plain_text": email_plain,
                "html": email_html,
            },
            "whatsapp_template": {
                "template_name": wa_tmpl,
                "language": wa_lang,
                "parameter_names": ["lead_name", "consultant_name"],
                "sample_parameters": sample_params,
                "preflight_valid": preflight_ok,
                "preflight_message": preflight_msg,
            },
        }

    # ------------------------------------------------------------------
    # Dry Run & Campaign Status / Audit
    # ------------------------------------------------------------------

    @classmethod
    def _get_or_preview_run(cls, db: Session, campaign_id: str) -> Optional[models.HistoricalCampaignRun]:
        return (
            db.query(models.HistoricalCampaignRun)
            .filter(models.HistoricalCampaignRun.campaign_id == campaign_id)
            .first()
        )

    @classmethod
    def get_pacing_state(cls, db: Session, campaign_id: str) -> Dict[str, Any]:
        now = datetime.now(tz=timezone.utc)
        intervals = {
            "crm_group": int(getattr(settings, "HISTORICAL_TELECRM_GROUP_INTERVAL_SECONDS", 300)),
            "email": int(getattr(settings, "HISTORICAL_TELECRM_CUSTOMER_INTERVAL_SECONDS", 180)),
            "whatsapp": int(getattr(settings, "HISTORICAL_TELECRM_CUSTOMER_INTERVAL_SECONDS", 180)),
        }
        rows = (
            db.query(models.HistoricalCampaignChannelPacing)
            .filter(models.HistoricalCampaignChannelPacing.campaign_id == campaign_id)
            .all()
        )
        by_channel = {r.channel: r for r in rows}
        out: Dict[str, Any] = {}
        for ch in CHANNELS:
            row = by_channel.get(ch)
            interval = intervals[ch]
            last_sent = _to_utc(row.last_success_sent_at) if row and row.last_success_sent_at else None
            next_elig = _to_utc(row.next_eligible_send_at) if row and row.next_eligible_send_at else None
            if last_sent and not next_elig:
                next_elig = last_sent + timedelta(seconds=interval)
            secs_remaining = max(0, int((next_elig - now).total_seconds())) if next_elig and next_elig > now else 0
            out[ch] = {
                "interval_seconds": interval,
                "last_success_sent_at": last_sent.isoformat() if last_sent else None,
                "next_eligible_send_at": next_elig.isoformat() if next_elig else None,
                "seconds_until_next_send": secs_remaining,
                "total_sent": row.total_sent if row else 0,
            }
        return out

    @classmethod
    async def run_dry_run(
        cls,
        db: Session,
        campaign_id: Optional[str] = None,
        include_lead_details: bool = True,
        worker_status: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Purely read-only evaluation of the historical TeleCRM cohort.
        Does not send messages, enqueue tasks, or mutate database state.
        """
        cid = campaign_id or getattr(
            settings, "HISTORICAL_TELECRM_CAMPAIGN_ID", DEFAULT_HISTORICAL_CAMPAIGN_ID
        )

        all_leads = db.query(models.Lead).order_by(models.Lead.created_at.asc(), models.Lead.id.asc()).all()
        total_db_leads = len(all_leads)
        total_historical_leads = sum(1 for l in all_leads if bool(getattr(l, "historical_import", False)))

        cohort_leads: List[models.Lead] = []
        for lead in all_leads:
            in_win, _ = cls.is_in_telecrm_window(lead)
            if in_win and bool(getattr(lead, "historical_import", False)):
                cohort_leads.append(lead)

        excluded_status_counts: Dict[str, int] = {
            "not interested": 0,
            "wrong number": 0,
            "dead lead": 0,
        }
        status_breakdown: Dict[str, int] = {}
        missing_email_count = 0
        invalid_email_count = 0
        missing_phone_count = 0
        invalid_phone_count = 0
        opted_out_count = 0
        marketing_opted_out_count = 0
        duplicate_leads_count = 0
        handoff_active_count = 0
        provider_retry_blocked_count = 0
        existing_duplicate_events = {ch: 0 for ch in CHANNELS}

        eligible_candidates = 0
        group_eligible_count = 0
        email_consent_eligible_count = 0
        whatsapp_consent_eligible_count = 0
        consent_breakdown: Dict[str, Dict[str, int]] = {
            "email": {},
            "whatsapp": {},
        }

        lead_details: List[Dict[str, Any]] = []
        sample_eligible_lead: Optional[models.Lead] = None

        for lead in cohort_leads:
            norm_status = normalize_status_key(getattr(lead, "status", "") or "")
            status_breakdown[norm_status or "unknown"] = status_breakdown.get(norm_status or "unknown", 0) + 1
            if norm_status in excluded_status_counts:
                excluded_status_counts[norm_status] += 1

            if not getattr(lead, "email", None) or not str(lead.email).strip():
                missing_email_count += 1
            elif not validate_email(lead.email):
                invalid_email_count += 1

            if not getattr(lead, "phone", None) or not str(lead.phone).strip():
                missing_phone_count += 1
            else:
                vp, _, _ = validate_phone_number(lead.phone)
                if not vp:
                    invalid_phone_count += 1

            if getattr(lead, "opted_out", False):
                opted_out_count += 1
            if getattr(lead, "marketing_opted_out", False):
                marketing_opted_out_count += 1
            if getattr(lead, "is_duplicate", False):
                duplicate_leads_count += 1
            if getattr(lead, "handoff_active", False) or getattr(lead, "conversation_state", "") in (
                "HANDOFF_ACTIVE",
                "HANDOFF_REQUESTED",
            ):
                handoff_active_count += 1
            if getattr(lead, "provider_retry_blocked", False):
                provider_retry_blocked_count += 1

            base_ok, base_reasons = cls.evaluate_base_eligibility(lead)

            # Duplicate check per channel
            dup_reasons: Dict[str, Optional[str]] = {}
            for ch in CHANNELS:
                is_dup, dup_reason = cls._has_existing_campaign_comm_event(
                    db, lead.id, ch, cid, CHANNEL_MESSAGE_VERSIONS[ch]
                )
                dup_reasons[ch] = dup_reason if is_dup else None
                if is_dup:
                    existing_duplicate_events[ch] += 1

            email_consent = cls.evaluate_channel_consent(db, lead, "email")
            wa_consent = cls.evaluate_channel_consent(db, lead, "whatsapp")
            group_consent = cls.evaluate_channel_consent(db, lead, "crm_group")

            consent_breakdown["email"][email_consent.status] = consent_breakdown["email"].get(email_consent.status, 0) + 1
            consent_breakdown["whatsapp"][wa_consent.status] = consent_breakdown["whatsapp"].get(wa_consent.status, 0) + 1

            if base_ok:
                eligible_candidates += 1
                if sample_eligible_lead is None:
                    sample_eligible_lead = lead
                if not dup_reasons["crm_group"]:
                    group_eligible_count += 1
                if email_consent.granted and not dup_reasons["email"]:
                    email_consent_eligible_count += 1
                if wa_consent.granted and not dup_reasons["whatsapp"]:
                    whatsapp_consent_eligible_count += 1

            if include_lead_details:
                created_ist = _to_ist(lead.created_at)
                lead_details.append({
                    "lead_id": lead.id,
                    "crm_lead_id": lead.lead_id,
                    "name": normalize_name(lead.name) if lead.name else "N/A",
                    "phone_masked": mask_phone(lead.phone),
                    "email_masked": mask_email(lead.email),
                    "status": lead.status,
                    "created_at_ist": created_ist.strftime("%Y-%m-%d %H:%M:%S IST") if created_ist else None,
                    "base_eligible": base_ok,
                    "base_exclusion_reasons": base_reasons,
                    "channels": {
                        "crm_group": {
                            "eligible": base_ok and dup_reasons["crm_group"] is None,
                            "consent_status": group_consent.status,
                            "exclusion_reason": dup_reasons["crm_group"] or (base_reasons[0] if base_reasons else None),
                        },
                        "email": {
                            "eligible": base_ok and email_consent.granted and dup_reasons["email"] is None,
                            "consent_status": email_consent.status,
                            "consent_source": email_consent.consent_source,
                            "consent_timestamp": email_consent.consent_timestamp,
                            "consent_evidence_ref": email_consent.evidence_ref,
                            "exclusion_reason": (
                                dup_reasons["email"]
                                or (base_reasons[0] if base_reasons else None)
                                or email_consent.exclusion_reason
                            ),
                        },
                        "whatsapp": {
                            "eligible": base_ok and wa_consent.granted and dup_reasons["whatsapp"] is None,
                            "consent_status": wa_consent.status,
                            "consent_source": wa_consent.consent_source,
                            "consent_timestamp": wa_consent.consent_timestamp,
                            "consent_evidence_ref": wa_consent.evidence_ref,
                            "exclusion_reason": (
                                dup_reasons["whatsapp"]
                                or (base_reasons[0] if base_reasons else None)
                                or wa_consent.exclusion_reason
                            ),
                        },
                    },
                })

        template_verification = await cls.verify_live_meta_template()
        smtp_status = cls.check_smtp_status()
        bridge_status = await cls.check_whatsapp_bridge_status()
        pacing_state = cls.get_pacing_state(db, cid)
        run_row = cls._get_or_preview_run(db, cid)

        blockers: List[str] = []
        if not getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False):
            blockers.append("HISTORICAL_TELECRM_CAMPAIGN_ENABLED_IS_FALSE")
        if not template_verification.get("approved"):
            blockers.append(
                f"META_TEMPLATE_NOT_APPROVED:{template_verification.get('live_status', 'UNKNOWN')}"
            )
        if not smtp_status.get("configured"):
            blockers.append("SMTP_NOT_CONFIGURED")
        if not bridge_status.get("connected"):
            blockers.append(f"WHATSAPP_BRIDGE_NOT_CONNECTED:{bridge_status.get('status')}")
        elif not bridge_status.get("group_found"):
            blockers.append("TARGET_CRM_GROUP_NOT_FOUND_ON_BRIDGE")
        if email_consent_eligible_count == 0:
            blockers.append("ZERO_EMAIL_CONSENT_ELIGIBLE_CANDIDATES")
        if whatsapp_consent_eligible_count == 0:
            blockers.append("ZERO_WHATSAPP_CONSENT_ELIGIBLE_CANDIDATES")

        previews = cls.build_message_previews(sample_lead=sample_eligible_lead)

        return {
            "campaign_id": cid,
            "campaign_status": run_row.status if run_row else "PAUSED",
            "dry_run": True,
            "date_window_ist": {
                "start_inclusive": WINDOW_START_IST.isoformat(),
                "end_exclusive": WINDOW_END_EXCLUSIVE_IST.isoformat(),
            },
            "date_window_utc": {
                "start_inclusive": WINDOW_START_UTC.isoformat(),
                "end_exclusive": WINDOW_END_EXCLUSIVE_UTC.isoformat(),
            },
            "switches": {
                "HISTORICAL_TELECRM_CAMPAIGN_ENABLED": bool(getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False)),
                "OUTBOUND_AUTOMATION_ENABLED": bool(getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)),
                "CATCHUP_CAMPAIGN_ENABLED": bool(getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False)),
            },
            "total_database_leads": total_db_leads,
            "total_imported_historical_leads": total_historical_leads,
            "cohort_in_range_count": len(cohort_leads),
            "eligible_candidates": eligible_candidates,
            "channel_eligible_counts": {
                "crm_group": group_eligible_count,
                "email": email_consent_eligible_count,
                "whatsapp": whatsapp_consent_eligible_count,
            },
            "email_consent_eligible_count": email_consent_eligible_count,
            "whatsapp_consent_eligible_count": whatsapp_consent_eligible_count,
            "consent_breakdown": consent_breakdown,
            "excluded_statuses": excluded_status_counts,
            "status_breakdown": status_breakdown,
            "missing_email_count": missing_email_count,
            "invalid_email_count": invalid_email_count,
            "missing_phone_count": missing_phone_count,
            "invalid_phone_count": invalid_phone_count,
            "existing_opt_outs": {
                "opted_out": opted_out_count,
                "marketing_opted_out": marketing_opted_out_count,
            },
            "duplicate_leads_excluded_count": duplicate_leads_count,
            "handoff_active_excluded_count": handoff_active_count,
            "provider_retry_blocked_excluded_count": provider_retry_blocked_count,
            "existing_duplicate_events": existing_duplicate_events,
            "template_live_approval": template_verification,
            "smtp_configuration_status": smtp_status,
            "whatsapp_bridge_status": bridge_status,
            "campaign_worker_status": worker_status or get_historical_telecrm_campaign_service().get_worker_status(),
            "current_pacing_state": pacing_state,
            "blockers": blockers,
            "previews": previews,
            "candidates": lead_details if include_lead_details else [],
        }

    # ------------------------------------------------------------------
    # Campaign Control (Start / Pause / Resume / Cancel)
    # ------------------------------------------------------------------

    @classmethod
    async def start_campaign(
        cls,
        db: Session,
        campaign_id: Optional[str] = None,
        confirm: bool = False,
        started_by: str = "admin",
        channels: Optional[List[str]] = None,
        require_live_meta_approval: bool = True,
    ) -> Dict[str, Any]:
        """
        Persistently materialize campaign events and mark the campaign RUNNING.
        Fails closed unless confirm=True AND HISTORICAL_TELECRM_CAMPAIGN_ENABLED=True.
        """
        if not confirm:
            raise ValueError("Explicit confirmation (confirm=True) is required to start campaign.")
        if not getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False):
            raise PermissionError(
                "HISTORICAL_TELECRM_CAMPAIGN_ENABLED is false; cannot start historical campaign."
            )

        cid = campaign_id or getattr(
            settings, "HISTORICAL_TELECRM_CAMPAIGN_ID", DEFAULT_HISTORICAL_CAMPAIGN_ID
        )
        requested_channels = [c for c in (channels or list(CHANNELS)) if c in CHANNELS]
        if not requested_channels:
            raise ValueError("At least one valid channel (crm_group, email, whatsapp) must be selected.")

        # Live Meta WABA template approval verification before WhatsApp execution
        if "whatsapp" in requested_channels and require_live_meta_approval:
            tmpl_check = await cls.verify_live_meta_template()
            if not tmpl_check.get("approved"):
                raise RuntimeError(
                    f"Meta template verification failed: live_status={tmpl_check.get('live_status')} "
                    f"({tmpl_check.get('error') or tmpl_check.get('reason') or 'not approved'})"
                )

        now = datetime.now(tz=timezone.utc)

        # Ensure run record exists and mark RUNNING
        run_row = cls._get_or_preview_run(db, cid)
        if run_row is None:
            run_row = models.HistoricalCampaignRun(
                campaign_id=cid,
                status="RUNNING",
                window_start_utc=WINDOW_START_UTC,
                window_end_utc=WINDOW_END_EXCLUSIVE_UTC,
                started_at=now,
                started_by=started_by,
                config_snapshot={
                    "channels": requested_channels,
                    "group_interval_seconds": int(getattr(settings, "HISTORICAL_TELECRM_GROUP_INTERVAL_SECONDS", 300)),
                    "customer_interval_seconds": int(getattr(settings, "HISTORICAL_TELECRM_CUSTOMER_INTERVAL_SECONDS", 180)),
                    "max_retries": int(getattr(settings, "HISTORICAL_TELECRM_MAX_RETRIES", 3)),
                },
            )
            db.add(run_row)
        else:
            if run_row.status == "CANCELLED":
                raise ValueError(f"Campaign '{cid}' was cancelled and cannot be restarted under the same state.")
            run_row.status = "RUNNING"
            if not run_row.started_at:
                run_row.started_at = now
            else:
                run_row.resumed_at = now
            run_row.started_by = started_by

        # Ensure channel pacing rows exist
        for ch in CHANNELS:
            pacing = (
                db.query(models.HistoricalCampaignChannelPacing)
                .filter(
                    models.HistoricalCampaignChannelPacing.campaign_id == cid,
                    models.HistoricalCampaignChannelPacing.channel == ch,
                )
                .first()
            )
            if not pacing:
                db.add(models.HistoricalCampaignChannelPacing(campaign_id=cid, channel=ch, total_sent=0))

        db.flush()

        # Evaluate cohort and materialize idempotent event rows
        cohort_leads = (
            db.query(models.Lead)
            .filter(
                models.Lead.historical_import == True,  # noqa: E712
                models.Lead.created_at >= WINDOW_START_UTC,
                models.Lead.created_at < WINDOW_END_EXCLUSIVE_UTC,
            )
            .order_by(models.Lead.created_at.asc(), models.Lead.id.asc())
            .all()
        )

        max_retries = int(getattr(settings, "HISTORICAL_TELECRM_MAX_RETRIES", 3))
        counts = {ch: {"PENDING": 0, "SUPPRESSED": 0, "SKIPPED": 0, "ALREADY_EXISTS": 0} for ch in requested_channels}

        for lead in cohort_leads:
            base_ok, base_reasons = cls.evaluate_base_eligibility(lead)

            for ch in requested_channels:
                msg_type = CHANNEL_MESSAGE_TYPES[ch]
                msg_ver = CHANNEL_MESSAGE_VERSIONS[ch]
                idemp_key = f"{cid}:{lead.id}:{ch}:{msg_ver}"

                existing_ev = (
                    db.query(models.HistoricalCampaignEvent)
                    .filter(
                        models.HistoricalCampaignEvent.campaign_id == cid,
                        models.HistoricalCampaignEvent.lead_id == lead.id,
                        models.HistoricalCampaignEvent.channel == ch,
                        models.HistoricalCampaignEvent.message_version == msg_ver,
                    )
                    .first()
                )
                if existing_ev:
                    counts[ch]["ALREADY_EXISTS"] += 1
                    continue

                consent = cls.evaluate_channel_consent(db, lead, ch)
                is_dup_comm, dup_comm_reason = cls._has_existing_campaign_comm_event(
                    db, lead.id, ch, cid, msg_ver
                )

                if ch == "crm_group":
                    raw_recipient = getattr(settings, "HISTORICAL_TELECRM_GROUP_NAME", "Crm Testing")
                    masked_recipient = f"{raw_recipient} ({getattr(settings, 'HISTORICAL_TELECRM_GROUP_JID', '')})"
                    tmpl_name = None
                elif ch == "email":
                    raw_recipient = (lead.email or "").strip().lower()
                    masked_recipient = mask_email(raw_recipient)
                    tmpl_name = WELCOME_EMAIL_TEMPLATE
                else:
                    raw_recipient = normalize_phone(lead.phone) if lead.phone else ""
                    masked_recipient = mask_phone(raw_recipient)
                    tmpl_name = getattr(
                        settings, "HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_NAME", "aa_freshlead_welcome_v1"
                    )

                if is_dup_comm:
                    ev_status = "SKIPPED"
                    supp_reason = dup_comm_reason
                elif not base_ok:
                    if any("OPTED_OUT" in r for r in base_reasons):
                        ev_status = "SUPPRESSED"
                    else:
                        ev_status = "SKIPPED"
                    supp_reason = "; ".join(base_reasons)
                elif not consent.granted:
                    ev_status = "SUPPRESSED"
                    supp_reason = consent.exclusion_reason or f"CONSENT_{consent.status}"
                else:
                    ev_status = "PENDING"
                    supp_reason = None

                ev = models.HistoricalCampaignEvent(
                    campaign_id=cid,
                    lead_id=lead.id,
                    crm_lead_id=lead.lead_id,
                    channel=ch,
                    message_type=msg_type,
                    template_name=tmpl_name,
                    message_version=msg_ver,
                    idempotency_key=idemp_key,
                    recipient_masked=masked_recipient,
                    recipient_hash=_hash_recipient(raw_recipient),
                    status=ev_status,
                    attempt_number=0,
                    max_attempts=max_retries,
                    suppression_reason=supp_reason,
                    consent_status=consent.status,
                    consent_evidence_ref=consent.evidence_ref,
                )
                try:
                    with db.begin_nested():
                        db.add(ev)
                        db.flush()
                    counts[ch][ev_status] += 1
                except IntegrityError:
                    counts[ch]["ALREADY_EXISTS"] += 1

        db.commit()
        get_historical_telecrm_campaign_service().wake_worker()
        return {
            "status": "RUNNING",
            "campaign_id": cid,
            "cohort_leads_found": len(cohort_leads),
            "channels": requested_channels,
            "materialized_counts": counts,
        }

    @classmethod
    def pause_campaign(cls, db: Session, campaign_id: Optional[str] = None) -> Dict[str, Any]:
        cid = campaign_id or getattr(
            settings, "HISTORICAL_TELECRM_CAMPAIGN_ID", DEFAULT_HISTORICAL_CAMPAIGN_ID
        )
        now = datetime.now(tz=timezone.utc)
        run_row = cls._get_or_preview_run(db, cid)
        if not run_row:
            run_row = models.HistoricalCampaignRun(
                campaign_id=cid,
                status="PAUSED",
                window_start_utc=WINDOW_START_UTC,
                window_end_utc=WINDOW_END_EXCLUSIVE_UTC,
                paused_at=now,
            )
            db.add(run_row)
        else:
            run_row.status = "PAUSED"
            run_row.paused_at = now
        db.commit()
        return {"campaign_id": cid, "status": "PAUSED", "paused_at": now.isoformat()}

    @classmethod
    def resume_campaign(
        cls,
        db: Session,
        campaign_id: Optional[str] = None,
        confirm: bool = False,
    ) -> Dict[str, Any]:
        if not confirm:
            raise ValueError("Explicit confirmation (confirm=True) is required to resume campaign.")
        if not getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False):
            raise PermissionError("HISTORICAL_TELECRM_CAMPAIGN_ENABLED is false; cannot resume campaign.")

        cid = campaign_id or getattr(
            settings, "HISTORICAL_TELECRM_CAMPAIGN_ID", DEFAULT_HISTORICAL_CAMPAIGN_ID
        )
        run_row = cls._get_or_preview_run(db, cid)
        if not run_row:
            raise ValueError(f"Campaign '{cid}' has not been started yet; call /start first.")
        if run_row.status == "CANCELLED":
            raise ValueError(f"Campaign '{cid}' is cancelled and cannot be resumed.")

        now = datetime.now(tz=timezone.utc)
        run_row.status = "RUNNING"
        run_row.resumed_at = now
        db.commit()
        get_historical_telecrm_campaign_service().wake_worker()
        return {"campaign_id": cid, "status": "RUNNING", "resumed_at": now.isoformat()}

    @classmethod
    def cancel_campaign(cls, db: Session, campaign_id: Optional[str] = None) -> Dict[str, Any]:
        cid = campaign_id or getattr(
            settings, "HISTORICAL_TELECRM_CAMPAIGN_ID", DEFAULT_HISTORICAL_CAMPAIGN_ID
        )
        now = datetime.now(tz=timezone.utc)
        run_row = cls._get_or_preview_run(db, cid)
        if not run_row:
            run_row = models.HistoricalCampaignRun(
                campaign_id=cid,
                status="CANCELLED",
                window_start_utc=WINDOW_START_UTC,
                window_end_utc=WINDOW_END_EXCLUSIVE_UTC,
                cancelled_at=now,
            )
            db.add(run_row)
        else:
            run_row.status = "CANCELLED"
            run_row.cancelled_at = now

        pending_rows = (
            db.query(models.HistoricalCampaignEvent)
            .filter(
                models.HistoricalCampaignEvent.campaign_id == cid,
                models.HistoricalCampaignEvent.status.in_(["PENDING", "RETRY_PENDING"]),
            )
            .all()
        )
        cancelled_events = 0
        for ev in pending_rows:
            ev.status = "SKIPPED"
            ev.suppression_reason = "CAMPAIGN_CANCELLED"
            cancelled_events += 1
        db.commit()
        return {
            "campaign_id": cid,
            "status": "CANCELLED",
            "cancelled_at": now.isoformat(),
            "skipped_pending_events": cancelled_events,
        }

    # ------------------------------------------------------------------
    # Audit & Event Reporting (Section 9)
    # ------------------------------------------------------------------

    @classmethod
    def get_status_summary(cls, db: Session, campaign_id: Optional[str] = None) -> Dict[str, Any]:
        cid = campaign_id or getattr(
            settings, "HISTORICAL_TELECRM_CAMPAIGN_ID", DEFAULT_HISTORICAL_CAMPAIGN_ID
        )
        run_row = cls._get_or_preview_run(db, cid)
        rows = (
            db.query(
                models.HistoricalCampaignEvent.channel,
                models.HistoricalCampaignEvent.status,
                func.count(models.HistoricalCampaignEvent.id),
            )
            .filter(models.HistoricalCampaignEvent.campaign_id == cid)
            .group_by(models.HistoricalCampaignEvent.channel, models.HistoricalCampaignEvent.status)
            .all()
        )
        channel_counts: Dict[str, Dict[str, int]] = {ch: {} for ch in CHANNELS}
        totals: Dict[str, int] = {}
        for ch, st, cnt in rows:
            channel_counts.setdefault(ch, {})[st] = cnt
            totals[st] = totals.get(st, 0) + cnt

        return {
            "campaign_id": cid,
            "campaign_status": run_row.status if run_row else "PAUSED",
            "started_at": run_row.started_at.isoformat() if run_row and run_row.started_at else None,
            "paused_at": run_row.paused_at.isoformat() if run_row and run_row.paused_at else None,
            "completed_at": run_row.completed_at.isoformat() if run_row and run_row.completed_at else None,
            "cancelled_at": run_row.cancelled_at.isoformat() if run_row and run_row.cancelled_at else None,
            "switches": {
                "HISTORICAL_TELECRM_CAMPAIGN_ENABLED": bool(getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False)),
                "OUTBOUND_AUTOMATION_ENABLED": bool(getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)),
                "CATCHUP_CAMPAIGN_ENABLED": bool(getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False)),
            },
            "worker_status": get_historical_telecrm_campaign_service().get_worker_status(),
            "pacing_state": cls.get_pacing_state(db, cid),
            "channel_counts": channel_counts,
            "total_counts": totals,
        }

    @classmethod
    def _serialize_event(cls, ev: models.HistoricalCampaignEvent) -> Dict[str, Any]:
        return {
            "id": ev.id,
            "campaign_id": ev.campaign_id,
            "lead_id": ev.lead_id,
            "crm_lead_id": ev.crm_lead_id,
            "channel": ev.channel,
            "message_type": ev.message_type,
            "template_name": ev.template_name,
            "template_version": ev.message_version,
            "recipient_masked": ev.recipient_masked,
            "status": ev.status,
            "attempt_number": ev.attempt_number,
            "max_attempts": ev.max_attempts,
            "provider_message_id": ev.provider_message_id,
            "provider_response_status": ev.provider_response_status,
            "error_reason": ev.error_reason,
            "suppression_reason": ev.suppression_reason,
            "consent_status": ev.consent_status,
            "consent_evidence_ref": ev.consent_evidence_ref,
            "communication_event_id": ev.communication_event_id,
            "created_at": ev.created_at.isoformat() if ev.created_at else None,
            "attempt_at": ev.attempt_at.isoformat() if ev.attempt_at else None,
            "sent_at": ev.sent_at.isoformat() if ev.sent_at else None,
            "delivered_at": ev.delivered_at.isoformat() if ev.delivered_at else None,
            "next_retry_at": ev.next_retry_at.isoformat() if ev.next_retry_at else None,
        }

    @classmethod
    def list_events(
        cls,
        db: Session,
        campaign_id: Optional[str] = None,
        channel: Optional[str] = None,
        status_filter: Optional[str] = None,
        lead_id: Optional[int] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        cid = campaign_id or getattr(
            settings, "HISTORICAL_TELECRM_CAMPAIGN_ID", DEFAULT_HISTORICAL_CAMPAIGN_ID
        )
        query = db.query(models.HistoricalCampaignEvent).filter(
            models.HistoricalCampaignEvent.campaign_id == cid
        )
        if channel:
            query = query.filter(models.HistoricalCampaignEvent.channel == channel)
        if status_filter:
            query = query.filter(models.HistoricalCampaignEvent.status == status_filter.upper())
        if lead_id is not None:
            query = query.filter(models.HistoricalCampaignEvent.lead_id == lead_id)

        total = query.count()
        items = (
            query.order_by(models.HistoricalCampaignEvent.id.asc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        return {
            "campaign_id": cid,
            "total": total,
            "limit": limit,
            "offset": offset,
            "events": [cls._serialize_event(ev) for ev in items],
        }

    @classmethod
    def get_recovery_audit(cls, db: Session, campaign_id: Optional[str] = None) -> Dict[str, Any]:
        cid = campaign_id or getattr(
            settings, "HISTORICAL_TELECRM_CAMPAIGN_ID", DEFAULT_HISTORICAL_CAMPAIGN_ID
        )
        events = (
            db.query(models.HistoricalCampaignEvent)
            .filter(models.HistoricalCampaignEvent.campaign_id == cid)
            .order_by(models.HistoricalCampaignEvent.id.asc())
            .all()
        )

        buckets: Dict[str, List[Dict[str, Any]]] = {
            "pending_records": [],
            "processing_records": [],
            "sent_records": [],
            "delivered_records": [],
            "failed_records": [],
            "uncertain_delivery_records": [],
            "retryable_records": [],
            "suppressed_records": [],
            "skipped_records": [],
        }
        status_to_bucket = {
            "PENDING": "pending_records",
            "PROCESSING": "processing_records",
            "SENT": "sent_records",
            "DELIVERED": "delivered_records",
            "FAILED": "failed_records",
            "UNCERTAIN_TIMEOUT": "uncertain_delivery_records",
            "RETRY_PENDING": "retryable_records",
            "SUPPRESSED": "suppressed_records",
            "SKIPPED": "skipped_records",
        }
        for ev in events:
            bkey = status_to_bucket.get(ev.status, "failed_records")
            buckets[bkey].append(cls._serialize_event(ev))

        counts = {k: len(v) for k, v in buckets.items()}
        run_row = cls._get_or_preview_run(db, cid)
        return {
            "campaign_id": cid,
            "campaign_status": run_row.status if run_row else "PAUSED",
            "total_events": len(events),
            "counts": counts,
            "pacing_state": cls.get_pacing_state(db, cid),
            **buckets,
        }

    # ------------------------------------------------------------------
    # Worker Loop, Locking, Pacing & Network Dispatch (No Open DB Tx)
    # ------------------------------------------------------------------

    async def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.process_once(worker_id=self._worker_id)
            except Exception as exc:
                logger.error(f"HIST_TELECRM_WORKER_TICK_ERROR | error={exc}", exc_info=True)

            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

    @classmethod
    def _resolve_run_channels(
        cls,
        run_row: models.HistoricalCampaignRun,
    ) -> Tuple[List[str], Optional[str]]:
        """
        Validate and extract persisted channel selection from HistoricalCampaignRun.config_snapshot.
        Fails closed if config_snapshot or channels is missing, empty, malformed, or contains
        any unsupported channel name. Never falls back to all CHANNELS.
        """
        snapshot = getattr(run_row, "config_snapshot", None)
        if snapshot is None:
            return [], "MISSING_CONFIG_SNAPSHOT"
        if not isinstance(snapshot, dict):
            return [], "MALFORMED_CONFIG_SNAPSHOT"
        if "channels" not in snapshot or snapshot["channels"] is None:
            return [], "MISSING_CHANNEL_CONFIG"

        raw_channels = snapshot["channels"]
        if not isinstance(raw_channels, (list, tuple)):
            return [], "MALFORMED_CHANNEL_CONFIG"
        if len(raw_channels) == 0:
            return [], "EMPTY_CHANNEL_CONFIG"

        selected: List[str] = []
        seen = set()
        for item in raw_channels:
            if not isinstance(item, str) or item not in CHANNELS:
                return [], f"UNSUPPORTED_OR_INVALID_CHANNEL:{item!r}"
            if item not in seen:
                seen.add(item)
                selected.append(item)

        return selected, None

    @classmethod
    def recover_stale_processing_events(
        cls,
        db: Session,
        campaign_id: str,
        now_utc: Optional[datetime] = None,
        channels: Optional[List[str]] = None,
    ) -> Dict[str, int]:
        """
        Restart recovery for events left in PROCESSING when a worker crashed or restarted.
        - If provider_message_id or SENT/DELIVERED CommunicationEvent exists -> reconcile as SENT (no duplicate send).
        - Otherwise -> mark UNCERTAIN_TIMEOUT so operator inspects before retrying.
        """
        now = now_utc or datetime.now(tz=timezone.utc)
        query = db.query(models.HistoricalCampaignEvent).filter(
            models.HistoricalCampaignEvent.campaign_id == campaign_id,
            models.HistoricalCampaignEvent.status == "PROCESSING",
            models.HistoricalCampaignEvent.locked_until < now,
        )
        if channels is not None:
            if not channels:
                return {"reconciled_sent": 0, "marked_uncertain": 0}
            query = query.filter(models.HistoricalCampaignEvent.channel.in_(channels))
        stale_rows = query.all()
        reconciled_sent = 0
        marked_uncertain = 0
        for ev in stale_rows:
            comm_ev = None
            if ev.communication_event_id:
                comm_ev = (
                    db.query(models.CommunicationEvent)
                    .filter(models.CommunicationEvent.id == ev.communication_event_id)
                    .first()
                )
            if ev.provider_message_id or (
                comm_ev and comm_ev.delivery_status in ("SENT", "DELIVERED", "READ", "sent", "delivered", "read")
            ):
                ev.status = "SENT"
                ev.locked_until = None
                if not ev.sent_at:
                    ev.sent_at = (comm_ev.sent_at if comm_ev and comm_ev.sent_at else now)
                if not ev.provider_message_id and comm_ev and comm_ev.wamid:
                    ev.provider_message_id = comm_ev.wamid
                reconciled_sent += 1
            else:
                ev.status = "UNCERTAIN_TIMEOUT"
                ev.locked_until = None
                ev.error_reason = "Worker restarted while PROCESSING before provider confirmation was persisted"
                if comm_ev:
                    comm_ev.delivery_status = "UNCERTAIN_TIMEOUT"
                    comm_ev.failure_reason = ev.error_reason
                marked_uncertain += 1

        if stale_rows:
            db.commit()
        return {"reconciled_sent": reconciled_sent, "marked_uncertain": marked_uncertain}

    async def process_once(
        self,
        worker_id: Optional[str] = None,
        now_utc: Optional[datetime] = None,
        campaign_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Execute at most one pacing-eligible event per configured channel under a singleton DB lock.
        Never holds a DB transaction open during network I/O.
        """
        cid = campaign_id or getattr(
            settings, "HISTORICAL_TELECRM_CAMPAIGN_ID", DEFAULT_HISTORICAL_CAMPAIGN_ID
        )
        w_id = worker_id or self._worker_id
        now = now_utc or datetime.now(tz=timezone.utc)

        if not getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False):
            return {"status": "disabled", "processed": []}

        # Step 1: Acquire singleton lock (short DB session, closed before network calls)
        lock_key = f"historical_telecrm_campaign_singleton:{cid}"
        db = SessionLocal()
        locked = False
        proceed_with_processing = False
        active_channels: List[str] = []
        try:
            locked = await DBLockManager.acquire_job_lock(db, lock_key, ttl_seconds=90, timeout_seconds=1)
            if not locked:
                return {"status": "lock_busy", "processed": []}

            run_row = self._get_or_preview_run(db, cid)
            if not run_row or run_row.status != "RUNNING":
                return {"status": run_row.status if run_row else "PAUSED", "processed": []}

            active_channels, config_err = self._resolve_run_channels(run_row)
            if config_err is not None:
                logger.error(
                    f"HIST_TELECRM_INVALID_CHANNEL_CONFIG | campaign_id={cid} | error={config_err}"
                )
                return {
                    "status": "invalid_config",
                    "error": config_err,
                    "processed": [],
                }

            # Recover stale PROCESSING rows left behind by any crash/restart
            self.recover_stale_processing_events(db, cid, now_utc=now, channels=active_channels)
            proceed_with_processing = True
        finally:
            if locked and not proceed_with_processing:
                DBLockManager.release_job_lock(db, lock_key)
            db.close()

        results: List[Dict[str, Any]] = []
        fixed_clock = now_utc is not None
        try:
            for channel in active_channels:
                outcome = await self._process_single_channel_tick(
                    campaign_id=cid,
                    channel=channel,
                    worker_id=w_id,
                    now_utc=now,
                    use_fixed_clock=fixed_clock,
                )
                if outcome is not None:
                    results.append(outcome)

            # Check if campaign is fully completed across the selected channels only
            # (only when no pending/processing/retry/uncertain remain in active_channels)
            db_check = SessionLocal()
            try:
                remaining = (
                    db_check.query(models.HistoricalCampaignEvent)
                    .filter(
                        models.HistoricalCampaignEvent.campaign_id == cid,
                        models.HistoricalCampaignEvent.channel.in_(active_channels),
                        models.HistoricalCampaignEvent.status.in_(
                            ["PENDING", "PROCESSING", "RETRY_PENDING", "UNCERTAIN_TIMEOUT"]
                        ),
                    )
                    .count()
                )
                if remaining == 0:
                    run_row = self._get_or_preview_run(db_check, cid)
                    if run_row and run_row.status == "RUNNING":
                        run_row.status = "COMPLETED"
                        run_row.completed_at = datetime.now(tz=timezone.utc)
                        db_check.commit()
            finally:
                db_check.close()
        finally:
            db_rel = SessionLocal()
            try:
                DBLockManager.release_job_lock(db_rel, lock_key)
            finally:
                db_rel.close()

        return {"status": "ok", "processed": results}

    async def _process_single_channel_tick(
        self,
        campaign_id: str,
        channel: str,
        worker_id: str,
        now_utc: datetime,
        use_fixed_clock: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Claim one due event for `channel`, verify suppression immediately before send,
        close DB transaction, perform network I/O, and persist final outcome.
        """
        interval = (
            int(getattr(settings, "HISTORICAL_TELECRM_GROUP_INTERVAL_SECONDS", 300))
            if channel == "crm_group"
            else int(getattr(settings, "HISTORICAL_TELECRM_CUSTOMER_INTERVAL_SECONDS", 180))
        )

        # ── Phase A: Short DB transaction to check pacing + claim 1 event ─────
        claimed_event_id: Optional[int] = None
        claimed_lead_id: Optional[int] = None
        attempt_number: int = 0

        db = SessionLocal()
        try:
            run_row = self._get_or_preview_run(db, campaign_id)
            if not run_row or run_row.status != "RUNNING":
                return None
            allowed_channels, cfg_err = self._resolve_run_channels(run_row)
            if cfg_err is not None or channel not in allowed_channels:
                return None

            pacing = (
                db.query(models.HistoricalCampaignChannelPacing)
                .filter(
                    models.HistoricalCampaignChannelPacing.campaign_id == campaign_id,
                    models.HistoricalCampaignChannelPacing.channel == channel,
                )
                .first()
            )
            if pacing:
                last_sent = _to_utc(pacing.last_success_sent_at)
                next_elig = _to_utc(pacing.next_eligible_send_at)
                if next_elig and now_utc < next_elig:
                    return None
                if last_sent and (now_utc - last_sent).total_seconds() < interval:
                    return None

            # Global 15s Baileys safety floor for crm_group
            if channel == "crm_group":
                wa_pstate = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 2).first()
                if wa_pstate and wa_pstate.last_send_at:
                    last_wa = _to_utc(wa_pstate.last_send_at)
                    if last_wa and (now_utc - last_wa).total_seconds() < 15.0:
                        return None

            from sqlalchemy import or_
            query = db.query(models.HistoricalCampaignEvent).filter(
                models.HistoricalCampaignEvent.campaign_id == campaign_id,
                models.HistoricalCampaignEvent.channel == channel,
                or_(
                    models.HistoricalCampaignEvent.status == "PENDING",
                    (
                        (models.HistoricalCampaignEvent.status == "RETRY_PENDING")
                        & (
                            (models.HistoricalCampaignEvent.next_retry_at.is_(None))
                            | (models.HistoricalCampaignEvent.next_retry_at <= now_utc)
                        )
                    ),
                ),
            )
            if db.bind and db.bind.dialect.name == "postgresql":
                query = query.with_for_update(skip_locked=True)

            ev = query.order_by(models.HistoricalCampaignEvent.id.asc()).first()
            if not ev:
                return None

            ev.status = "PROCESSING"
            ev.worker_id = worker_id
            ev.locked_until = now_utc + timedelta(seconds=120)
            ev.attempt_number = (ev.attempt_number or 0) + 1
            ev.attempt_at = now_utc
            db.commit()

            claimed_event_id = ev.id
            claimed_lead_id = ev.lead_id
            attempt_number = ev.attempt_number
        finally:
            db.close()

        # ── Phase B: Pre-send suppression & consent recheck (short DB session) ─
        dispatch_data: Dict[str, Any] = {}
        db = SessionLocal()
        try:
            ev = (
                db.query(models.HistoricalCampaignEvent)
                .filter(models.HistoricalCampaignEvent.id == claimed_event_id)
                .first()
            )
            lead = db.query(models.Lead).filter(models.Lead.id == claimed_lead_id).first()
            run_row = self._get_or_preview_run(db, campaign_id)

            if not ev or not lead:
                if ev:
                    ev.status = "SKIPPED"
                    ev.suppression_reason = "LEAD_NOT_FOUND"
                    ev.locked_until = None
                    db.commit()
                return {"event_id": claimed_event_id, "channel": channel, "status": "SKIPPED"}

            if not run_row or run_row.status != "RUNNING" or not getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False):
                ev.status = "PENDING"
                ev.locked_until = None
                ev.attempt_number = max(0, (ev.attempt_number or 1) - 1)
                db.commit()
                return None

            base_ok, base_reasons = self.evaluate_base_eligibility(lead)
            if not base_ok:
                ev.status = "SUPPRESSED" if any("OPTED_OUT" in r for r in base_reasons) else "SKIPPED"
                ev.suppression_reason = "; ".join(base_reasons)
                ev.locked_until = None
                db.commit()
                return {"event_id": ev.id, "channel": channel, "status": ev.status, "reason": ev.suppression_reason}

            consent = self.evaluate_channel_consent(db, lead, channel)
            if not consent.granted:
                ev.status = "SUPPRESSED"
                ev.consent_status = consent.status
                ev.consent_evidence_ref = consent.evidence_ref
                ev.suppression_reason = consent.exclusion_reason or f"CONSENT_{consent.status}"
                ev.locked_until = None
                db.commit()
                return {"event_id": ev.id, "channel": channel, "status": "SUPPRESSED", "reason": ev.suppression_reason}

            # Check duplicate CommunicationEvent (excluding our own comm_event_id)
            scoped_version = f"{campaign_id}:{ev.message_version}"
            dup_comm = (
                db.query(models.CommunicationEvent)
                .filter(
                    models.CommunicationEvent.lead_id == lead.id,
                    models.CommunicationEvent.channel == channel,
                    models.CommunicationEvent.message_version.in_([scoped_version, campaign_id]),
                    models.CommunicationEvent.delivery_status.in_(
                        ["sent", "SENT", "delivered", "DELIVERED", "read", "READ", "accepted", "ACCEPTED"]
                    ),
                )
                .first()
            )
            if dup_comm and dup_comm.id != ev.communication_event_id:
                ev.status = "SKIPPED"
                ev.suppression_reason = f"DUPLICATE_COMM_EVENT_ALREADY_SENT (comm_event_id={dup_comm.id})"
                ev.locked_until = None
                db.commit()
                return {"event_id": ev.id, "channel": channel, "status": "SKIPPED", "reason": ev.suppression_reason}

            # Ensure CommunicationEvent row exists in PROCESSING state
            comm_ev = None
            if ev.communication_event_id:
                comm_ev = (
                    db.query(models.CommunicationEvent)
                    .filter(models.CommunicationEvent.id == ev.communication_event_id)
                    .first()
                )
            if not comm_ev:
                comm_ev = (
                    db.query(models.CommunicationEvent)
                    .filter(
                        models.CommunicationEvent.lead_id == lead.id,
                        models.CommunicationEvent.channel == channel,
                        models.CommunicationEvent.message_type == ev.message_type,
                        models.CommunicationEvent.message_version == scoped_version,
                    )
                    .first()
                )
            if not comm_ev:
                comm_ev = models.CommunicationEvent(
                    lead_id=lead.id,
                    channel=channel,
                    message_type=ev.message_type,
                    recipient=ev.recipient_masked,
                    template_name=ev.template_name,
                    message_version=scoped_version,
                    delivery_status="PROCESSING",
                    queue_lane=f"historical_telecrm_{channel}",
                    priority=3,
                )
                db.add(comm_ev)
                db.flush()
                ev.communication_event_id = comm_ev.id
            else:
                comm_ev.delivery_status = "PROCESSING"

            # Snapshot data needed for network call so DB session can be closed!
            dispatch_data = {
                "event_id": ev.id,
                "comm_event_id": comm_ev.id,
                "lead_id": lead.id,
                "crm_lead_id": lead.lead_id,
                "lead_name": lead.name,
                "lead_email": (lead.email or "").strip().lower(),
                "lead_phone": normalize_phone(lead.phone) if lead.phone else "",
                "lead_source": lead.source or "TeleCRM",
                "lead_created_ist": (_to_ist(lead.created_at).strftime("%d %b %Y") if lead.created_at else ""),
                "max_attempts": ev.max_attempts,
                "template_name": ev.template_name,
            }
            if channel == "crm_group":
                dispatch_data["group_name"] = getattr(settings, "HISTORICAL_TELECRM_GROUP_NAME", "Crm Testing")
                dispatch_data["group_message"] = render_historical_group_notification(lead, mask_pii=False)
                comm_ev.message = render_historical_group_notification(lead, mask_pii=True)
            elif channel == "whatsapp":
                wa_params = MetaTemplateRegistry.extract_parameters_for_stage("fresh_lead_welcome", lead)
                is_valid, preflight_reason = MetaTemplateRegistry.validate_preflight(
                    template_name=dispatch_data["template_name"],
                    language_code=getattr(settings, "HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_LANGUAGE", "en_US"),
                    params=wa_params,
                    stage="fresh_lead_welcome",
                    lead_id=lead.id,
                    request_id=f"hist_{campaign_id}_{ev.id}",
                )
                if not is_valid:
                    ev.status = "FAILED"
                    ev.error_reason = f"TEMPLATE_PREFLIGHT_FAILED:{preflight_reason}"
                    ev.locked_until = None
                    comm_ev.delivery_status = "FAILED"
                    comm_ev.failure_reason = ev.error_reason
                    db.commit()
                    return {"event_id": ev.id, "channel": channel, "status": "FAILED", "reason": ev.error_reason}
                dispatch_data["wa_params"] = wa_params
                comm_ev.template_params = wa_params

            db.commit()
        finally:
            db.close()

        # ── Phase C: Network I/O (NO DB session or transaction held open!) ────
        req_id = f"hist_{campaign_id}_{channel}_{claimed_event_id}_att{attempt_number}"
        send_outcome: Dict[str, Any] = {
            "success": False,
            "uncertain_timeout": False,
            "retryable": False,
            "provider_message_id": None,
            "provider_response_status": None,
            "error_reason": None,
        }

        try:
            if channel == "crm_group":
                wa_svc = WhatsAppService()
                res = await wa_svc.send_to_group_safe(
                    group_name=dispatch_data["group_name"],
                    message=dispatch_data["group_message"],
                    message_type=MessageType.CRM_NOTIFICATION,
                    request_id=req_id,
                    event_id=dispatch_data["comm_event_id"],
                )
                if res.get("success"):
                    send_outcome["success"] = True
                    send_outcome["provider_message_id"] = res.get("messageId")
                    send_outcome["provider_response_status"] = "sent"
                else:
                    err_str = str(res.get("error") or "Baileys group send failed")
                    is_to = "timeout" in err_str.lower() or "timed out" in err_str.lower()
                    send_outcome["uncertain_timeout"] = is_to
                    send_outcome["retryable"] = not is_to
                    send_outcome["provider_response_status"] = "timeout" if is_to else "failed"
                    send_outcome["error_reason"] = err_str

            elif channel == "email":
                email_svc = EmailService()
                res = await email_svc.send_welcome_email_detailed(
                    name=dispatch_data["lead_name"],
                    email=dispatch_data["lead_email"],
                    source=dispatch_data["lead_source"],
                    created_date=dispatch_data["lead_created_ist"],
                    lead_id=dispatch_data["lead_id"],
                    historical_campaign_id=campaign_id,
                    retry_on_error=False,
                )
                if res.get("success"):
                    send_outcome["success"] = True
                    send_outcome["provider_message_id"] = res.get("message_id")
                    send_outcome["provider_response_status"] = res.get("provider_response") or "accepted"
                    send_outcome["subject"] = res.get("subject")
                else:
                    is_to = bool(res.get("is_timeout"))
                    is_perm = bool(res.get("is_permanent"))
                    send_outcome["uncertain_timeout"] = is_to
                    send_outcome["retryable"] = (not is_to) and (not is_perm)
                    send_outcome["provider_response_status"] = res.get("status") or "failed"
                    send_outcome["error_reason"] = res.get("reason") or "SMTP send failed"

            elif channel == "whatsapp":
                wa_client = WhatsAppClient()
                res = await wa_client.send_template(
                    to=dispatch_data["lead_phone"],
                    template_name=dispatch_data["template_name"],
                    template_params=dispatch_data["wa_params"],
                    language_code=getattr(settings, "HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_LANGUAGE", "en_US"),
                    lead_id=dispatch_data["lead_id"],
                    request_id=req_id,
                    message_type="HISTORICAL_CAMPAIGN_WELCOME",
                    event_id=dispatch_data["comm_event_id"],
                    historical_campaign_id=campaign_id,
                )
                if res.get("success"):
                    send_outcome["success"] = True
                    send_outcome["provider_message_id"] = res.get("wamid")
                    send_outcome["provider_response_status"] = res.get("status") or "accepted"
                else:
                    reason = str(res.get("reason") or res.get("error") or "WhatsApp template send rejected")
                    send_outcome["provider_response_status"] = res.get("status") or "rejected"
                    send_outcome["error_reason"] = reason
                    send_outcome["retryable"] = False

        except httpx.TimeoutException as exc:
            send_outcome["uncertain_timeout"] = True
            send_outcome["provider_response_status"] = "timeout"
            send_outcome["error_reason"] = f"Provider HTTP timeout: {exc}"
        except (MetaTemplateNotFoundError, MetaTemplateParamCountMismatchError) as exc:
            send_outcome["retryable"] = False
            send_outcome["provider_response_status"] = f"http_{exc.status_code}"
            send_outcome["error_reason"] = str(exc)
        except MetaCloudAPIError as exc:
            err_info = (exc.error_data or {}).get("error", {}) if isinstance(exc.error_data, dict) else {}
            classified = MetaErrorClassifier.classify(
                code=err_info.get("code") or exc.status_code,
                title=err_info.get("type"),
                message=err_info.get("message") or str(exc),
                details=str(err_info.get("error_data") or ""),
            )
            send_outcome["retryable"] = classified.is_retryable
            send_outcome["provider_response_status"] = f"meta_error_{classified.code or exc.status_code}"
            send_outcome["error_reason"] = classified.user_friendly_summary
        except Exception as exc:
            is_to = isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in str(exc).lower()
            send_outcome["uncertain_timeout"] = is_to
            send_outcome["retryable"] = not is_to
            send_outcome["provider_response_status"] = "timeout" if is_to else "exception"
            send_outcome["error_reason"] = f"{type(exc).__name__}: {exc}"

        # ── Phase D: Persist final outcome & pacing state (short DB tx) ───────
        finish_dt = now_utc if use_fixed_clock else datetime.now(tz=timezone.utc)
        db = SessionLocal()
        final_status = "FAILED"
        try:
            ev = (
                db.query(models.HistoricalCampaignEvent)
                .filter(models.HistoricalCampaignEvent.id == claimed_event_id)
                .first()
            )
            comm_ev = (
                db.query(models.CommunicationEvent)
                .filter(models.CommunicationEvent.id == dispatch_data["comm_event_id"])
                .first()
            )
            if not ev:
                return None

            ev.locked_until = None
            ev.provider_response_status = send_outcome["provider_response_status"]

            if send_outcome["success"]:
                final_status = "SENT"
                ev.status = "SENT"
                ev.sent_at = finish_dt
                ev.provider_message_id = send_outcome["provider_message_id"]
                ev.error_reason = None
                ev.next_retry_at = None

                # Advance persistent channel pacing ONLY on confirmed send
                pacing = (
                    db.query(models.HistoricalCampaignChannelPacing)
                    .filter(
                        models.HistoricalCampaignChannelPacing.campaign_id == campaign_id,
                        models.HistoricalCampaignChannelPacing.channel == channel,
                    )
                    .first()
                )
                if not pacing:
                    pacing = models.HistoricalCampaignChannelPacing(
                        campaign_id=campaign_id,
                        channel=channel,
                        total_sent=0,
                    )
                    db.add(pacing)
                pacing.last_success_sent_at = finish_dt
                pacing.next_eligible_send_at = finish_dt + timedelta(seconds=interval)
                pacing.total_sent = (pacing.total_sent or 0) + 1

                if channel == "crm_group":
                    pstate = db.query(models.WhatsAppPacingState).filter(models.WhatsAppPacingState.id == 2).first()
                    if not pstate:
                        pstate = models.WhatsAppPacingState(id=2)
                        db.add(pstate)
                    pstate.last_send_at = finish_dt

                if comm_ev:
                    comm_ev.delivery_status = "SENT"
                    comm_ev.sent_at = finish_dt
                    comm_ev.failure_reason = None
                    if send_outcome["provider_message_id"]:
                        comm_ev.wamid = send_outcome["provider_message_id"]
                    if channel == "email":
                        comm_ev.email_status = "SENT"
                        if send_outcome.get("subject"):
                            comm_ev.subject = send_outcome["subject"]
                    elif channel == "whatsapp":
                        comm_ev.whatsapp_status = "SENT"
                        comm_ev.provider_status = send_outcome["provider_response_status"] or "accepted"

            elif send_outcome["uncertain_timeout"]:
                final_status = "UNCERTAIN_TIMEOUT"
                ev.status = "UNCERTAIN_TIMEOUT"
                ev.error_reason = send_outcome["error_reason"]
                if comm_ev:
                    comm_ev.delivery_status = "UNCERTAIN_TIMEOUT"
                    comm_ev.failure_reason = send_outcome["error_reason"]

            elif send_outcome["retryable"] and ev.attempt_number < ev.max_attempts:
                final_status = "RETRY_PENDING"
                backoff_secs = min(300, 30 * (2 ** max(0, ev.attempt_number - 1)))
                ev.status = "RETRY_PENDING"
                ev.next_retry_at = finish_dt + timedelta(seconds=backoff_secs)
                ev.error_reason = send_outcome["error_reason"]
                if comm_ev:
                    comm_ev.delivery_status = "RETRY_PENDING"
                    comm_ev.retry_count = ev.attempt_number
                    comm_ev.failure_reason = send_outcome["error_reason"]
            else:
                final_status = "FAILED"
                ev.status = "FAILED"
                ev.error_reason = send_outcome["error_reason"]
                if comm_ev:
                    comm_ev.delivery_status = "FAILED"
                    comm_ev.retry_count = ev.attempt_number
                    comm_ev.failure_reason = send_outcome["error_reason"]

            db.commit()
        finally:
            db.close()

        return {
            "event_id": claimed_event_id,
            "lead_id": claimed_lead_id,
            "channel": channel,
            "status": final_status,
            "provider_message_id": send_outcome.get("provider_message_id"),
            "error_reason": send_outcome.get("error_reason"),
        }


_service_instance: Optional[HistoricalTeleCRMCampaignService] = None


def get_historical_telecrm_campaign_service() -> HistoricalTeleCRMCampaignService:
    global _service_instance
    if _service_instance is None:
        _service_instance = HistoricalTeleCRMCampaignService()
    return _service_instance
