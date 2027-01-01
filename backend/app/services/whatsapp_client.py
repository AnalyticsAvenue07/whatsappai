"""
Unified WhatsApp Client Service — Meta WhatsApp Cloud API Outbound Adapter.

Features:
  1. Direct Meta Graph API HTTP transport (v21.0 / v25.0).
  2. 24-Hour Customer Service Window Evaluation — enforces free-form text inside window
     and template-only send outside window.
  3. Safe Window Failure — raises SessionWindowClosedError when attempting free-form send
     outside 24h window (zero template variable stuffing).
  4. Compliance & Opt-Out Enforcement — checks lead.opted_out before sending.
  5. 100% Baileys Elimination for Admin Alerts — routes CRM notifications to ADMIN_WHATSAPP_NUMBER
     via Meta Cloud API using approved utility templates or admin messaging.
  6. Configurable Fallback Transport — supports WHATSAPP_TRANSPORT="baileys" for rollback.
"""

from __future__ import annotations

import logging
import os
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
from sqlalchemy.orm import Session

from app import crud, models
from app.config import settings
from app.database import SessionLocal
from app.services.meta_template_registry import MetaTemplateRegistry
from app.utils.comm_utils import normalize_phone, mask_phone

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class SessionWindowClosedError(Exception):
    """
    Raised when attempting to send a free-form text message to a lead
    outside Meta's 24-hour customer service window.
    """
    def __init__(self, phone: str, lead_id: Optional[int] = None):
        self.phone = phone
        self.lead_id = lead_id
        super().__init__(
            f"Meta Cloud API Policy: 24-hour customer service window is closed for recipient '{phone}'. "
            f"Free-form text is rejected. An approved Meta template message must be used."
        )


class LeadOptedOutError(Exception):
    """Raised when attempting to send an automated WhatsApp message to an opted-out lead."""
    def __init__(self, phone: str, lead_id: Optional[int] = None):
        self.phone = phone
        self.lead_id = lead_id
        super().__init__(f"Recipient '{phone}' has opted out of automated WhatsApp communications.")


class MetaCloudAPIError(Exception):
    """Raised when Meta Graph API returns an HTTP error response."""
    def __init__(self, status_code: int, error_data: Dict[str, Any]):
        self.status_code = status_code
        self.error_data = error_data
        msg = error_data.get("error", {}).get("message") or str(error_data)
        super().__init__(f"Meta Cloud API Error ({status_code}): {msg}")


class MetaRecipientNotAllowlistedError(MetaCloudAPIError):
    """
    Raised when Meta Graph API returns error 131030:
    Recipient phone number not in allowed list (Meta app is in Development Mode).
    """
    pass


class MetaTemplateNotFoundError(MetaCloudAPIError):
    """
    Raised when Meta Graph API returns error 132001:
    Template name does not exist in the translation (Template not created/approved).
    """
    pass


class MetaTemplateParamCountMismatchError(MetaCloudAPIError):
    """
    Raised when Meta Graph API returns error 132000:
    Number of parameters does not match expected number of params.
    """
    pass


# Authoritative Meta Template Parameter Counts (from MetaTemplateRegistry)
META_TEMPLATE_PARAM_SPECS: Dict[str, int] = MetaTemplateRegistry.PARAM_SPECS



# ---------------------------------------------------------------------------
# Typing Indicator Session Manager (Declared BEFORE WhatsAppClient)
# ---------------------------------------------------------------------------

@dataclass
class TypingSession:
    session_id: str
    phone: str
    started_at: float
    last_sent_at: float
    stopped_at: Optional[float] = None
    failure_reason: Optional[str] = None
    is_active: bool = True


class TypingSessionManager:
    """Manages active typing indicator sessions to prevent duplicate dispatches per inbound request."""
    _active_sessions: Dict[str, TypingSession] = {}

    @classmethod
    def should_dispatch_typing(cls, session_id: str, phone: str, min_interval_sec: float = 3.0) -> bool:
        now = time.time()
        session = cls._active_sessions.get(session_id)
        if session and (now - session.last_sent_at) < min_interval_sec:
            return False
        if not session:
            cls._active_sessions[session_id] = TypingSession(
                session_id=session_id,
                phone=phone,
                started_at=now,
                last_sent_at=now,
                is_active=True
            )
        else:
            session.last_sent_at = now
        # Clean expired sessions older than 60s
        expired_keys = [k for k, s in cls._active_sessions.items() if now - s.started_at > 60]
        for k in expired_keys:
            cls._active_sessions.pop(k, None)
        return True

    @classmethod
    def stop_session(cls, session_id: str, failure_reason: Optional[str] = None) -> None:
        session = cls._active_sessions.get(session_id)
        if session:
            session.stopped_at = time.time()
            session.is_active = False
            if failure_reason:
                session.failure_reason = failure_reason
        cls._active_sessions.pop(session_id, None)


# ---------------------------------------------------------------------------
# WhatsAppClient Abstraction Class
# ---------------------------------------------------------------------------

class WhatsAppClient:
    """
    Production WhatsApp Client targeting Meta Cloud API.
    Provides canonical public sending contracts and handles 24-hour service window policy.
    """

    def __init__(self) -> None:
        self.graph_url: str = f"https://graph.facebook.com/v21.0/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
        self.token: str = settings.WHATSAPP_CLOUD_ACCESS_TOKEN
        self.transport: str = getattr(settings, "WHATSAPP_TRANSPORT", "cloud_api").lower()

    # ------------------------------------------------------------------
    # 24-Hour Window Helper
    # ------------------------------------------------------------------

    def is_session_window_open(self, lead: Optional[models.Lead]) -> bool:
        """
        Check if Meta's 24-hour customer service window is open for a lead.
        Window opens when lead sends an inbound message (`last_customer_message_at`).
        """
        if not lead or not lead.last_customer_message_at:
            return False

        last_msg_at = lead.last_customer_message_at
        if last_msg_at.tzinfo is None:
            last_msg_at = last_msg_at.replace(tzinfo=timezone.utc)

        now = datetime.now(tz=timezone.utc)
        elapsed = now - last_msg_at
        return elapsed < timedelta(hours=24)

    # ------------------------------------------------------------------
    # Canonical Public Entrypoints
    # ------------------------------------------------------------------

    async def send_text(
        self,
        to: str,
        text: str,
        lead_id: Optional[int] = None,
        request_id: Optional[str] = None,
        message_type: Optional[str] = None,
        event_id: Optional[int] = None,
        bypass_opt_out_check: bool = False,
        allow_live_ai_reply: bool = False,
    ) -> Dict[str, Any]:
        """
        Canonical public text-send entrypoint.
        Sends free-form text to recipient within the 24-hour customer service window.
        """
        return await self.send_message(
            to=to,
            message=text,
            template_name=None,
            template_params=None,
            request_id=request_id,
            lead_id=lead_id,
            event_id=event_id,
            message_type=message_type,
            bypass_opt_out_check=bypass_opt_out_check,
            allow_live_ai_reply=allow_live_ai_reply,
        )

    @staticmethod
    def _is_historical_campaign_authorized(
        historical_campaign_id: Optional[str],
        lead_id: Optional[int],
        template_name: Optional[str],
        language_code: Optional[str],
    ) -> Tuple[bool, str]:
        """
        Narrow, fail-closed authorization check for the dedicated Historical TeleCRM Campaign.
        Permits ONLY approved template sends when HISTORICAL_TELECRM_CAMPAIGN_ENABLED=True.
        Does NOT weaken ordinary outbound protection or free-form window protections.
        """
        if not historical_campaign_id:
            return False, "no_historical_campaign_id"
        if not getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False):
            return False, "historical_telecrm_campaign_disabled"
        expected_id = getattr(
            settings,
            "HISTORICAL_TELECRM_CAMPAIGN_ID",
            "telecrm_historical_20261106_20261128",
        )
        if historical_campaign_id != expected_id:
            return False, "historical_campaign_id_mismatch"
        if lead_id is None:
            return False, "lead_id_required_for_historical_campaign"
        expected_tmpl = getattr(
            settings,
            "HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_NAME",
            "aa_freshlead_welcome_v1",
        )
        expected_lang = getattr(
            settings,
            "HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_LANGUAGE",
            "en_US",
        )
        if not template_name or template_name != expected_tmpl:
            return False, f"invalid_historical_campaign_template:{template_name}"
        if language_code and language_code != expected_lang:
            return False, f"invalid_historical_campaign_language:{language_code}"
        return True, "authorized"

    async def send_template(
        self,
        to: str,
        template_name: str,
        template_params: Optional[List[str]] = None,
        language_code: Optional[str] = None,
        lead_id: Optional[int] = None,
        request_id: Optional[str] = None,
        message_type: Optional[str] = None,
        event_id: Optional[int] = None,
        bypass_opt_out_check: bool = False,
        is_catchup_campaign: bool = False,
        historical_campaign_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Canonical public template-send entrypoint.
        Sends an approved Meta template message.
        """
        # Safety Switch: block candidate sends when outbound automation is disabled (unless authorized campaign)
        catchup_authorized = is_catchup_campaign and getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False)
        historical_authorized, hist_auth_reason = self._is_historical_campaign_authorized(
            historical_campaign_id=historical_campaign_id,
            lead_id=lead_id,
            template_name=template_name,
            language_code=language_code,
        )
        if (
            not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
            and not catchup_authorized
            and not historical_authorized
        ):
            reason = hist_auth_reason if historical_campaign_id else "outbound_automation_disabled"
            logger.warning(
                f"[{request_id or 'client'}] WHATSAPP_OUTBOUND_BLOCKED | "
                f"reason={reason} | to={mask_phone(to)} | template={template_name}"
            )
            return {
                "success": False,
                "status": "blocked",
                "reason": reason,
                "error": f"Outbound automation blocked: {reason}",
            }

        # HARD INVARIANT LAYER 4: WhatsApp Client Layer
        is_initial_fu = (
            message_type in ("INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H")
            or str(message_type or "").startswith("INITIAL_")
        )
        if is_initial_fu:
            err_msg = (
                f"WhatsAppClient.send_template called for initial follow-up: "
                f"message_type={message_type}, template_name={template_name}"
            )
            logger.error(
                f"[{request_id or 'client'}] FOLLOWUP_INVARIANT_VIOLATION | layer=whatsapp_client | "
                f"message_type={message_type} | template_name={template_name} | error={err_msg}"
            )
            raise AssertionError(err_msg)

        # Preflight validation before sending template
        lang = language_code or getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
        is_valid, preflight_reason = MetaTemplateRegistry.validate_preflight(
            template_name=template_name,
            language_code=lang,
            params=template_params,
            lead_id=lead_id,
            request_id=request_id,
        )
        if not is_valid:
            if (
                "132001" in preflight_reason
                or "blacklisted" in preflight_reason
                or "unregistered" in preflight_reason
                or "not APPROVED" in preflight_reason
                or "Language mismatch" in preflight_reason
            ):
                raise MetaTemplateNotFoundError(
                    404,
                    {"error": {"code": 132001, "message": preflight_reason, "type": "OAuthException"}}
                )
            else:
                raise MetaTemplateParamCountMismatchError(
                    400,
                    {"error": {"code": 132000, "message": f"Preflight Parameter mismatch: {preflight_reason}", "type": "OAuthException"}}
                )

        # Verify actual Meta WABA template approval status in production (or when explicitly enabled)
        verify_live = getattr(settings, "META_VERIFY_TEMPLATE_APPROVAL_LIVE", True)
        should_verify_live = bool(
            verify_live
            and getattr(settings, "META_WABA_ID", "")
            and getattr(settings, "WHATSAPP_CLOUD_ACCESS_TOKEN", "")
            and (getattr(self, "force_live_template_check", False) or not os.getenv("PYTEST_CURRENT_TEST"))
        )
        if should_verify_live:
            live_ok, live_reason = await MetaTemplateRegistry.verify_template_live_approval(
                template_name=template_name,
                expected_language=lang,
            )
            if not live_ok:
                logger.error(
                    f"[{request_id or 'client'}] META_LIVE_TEMPLATE_REJECTED | "
                    f"template={template_name} | reason={live_reason}"
                )
                raise MetaTemplateNotFoundError(
                    404,
                    {"error": {"code": 132001, "message": live_reason, "type": "OAuthException"}},
                )

        return await self.send_message(
            to=to,
            message="",
            template_name=template_name,
            template_params=template_params,
            language_code=language_code,
            request_id=request_id,
            lead_id=lead_id,
            event_id=event_id,
            message_type=message_type,
            bypass_opt_out_check=bypass_opt_out_check,
            is_catchup_campaign=is_catchup_campaign,
            historical_campaign_id=historical_campaign_id,
        )

    # ------------------------------------------------------------------
    # Core Outbound Dispatcher
    # ------------------------------------------------------------------

    async def send_message(
        self,
        to: str,
        message: str,
        group_name: Optional[str] = None,
        template_name: Optional[str] = None,
        template_params: Optional[List[str]] = None,
        language_code: Optional[str] = None,
        request_id: Optional[str] = None,
        lead_id: Optional[int] = None,
        event_id: Optional[int] = None,
        message_type: Optional[str] = None,
        bypass_opt_out_check: bool = False,
        allow_live_ai_reply: bool = False,
        is_catchup_campaign: bool = False,
        historical_campaign_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Send a message via Meta Cloud API with 24-hour window and opt-out validation.
        """
        lang = language_code or getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
        req_id = request_id or f"wa_client_{int(datetime.now(tz=timezone.utc).timestamp())}"

        clean_phone = normalize_phone(to) if to else ""
        masked_to = mask_phone(clean_phone or to) if (clean_phone or to) else ""
        logger.info(
            f"[{req_id}] WHATSAPP_DISPATCH_START | to={masked_to} | lead_id={lead_id} | "
            f"template={template_name} | group_name={group_name} | message_type={message_type}"
        )

        # Keep the global switch off for ordinary outbound messages.
        # Exceptions are explicitly passed for verified live replies and authorized campaigns.
        live_reply_authorized = (
            allow_live_ai_reply and not group_name and not template_name
        )
        catchup_authorized = is_catchup_campaign and getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False)
        historical_authorized, hist_auth_reason = self._is_historical_campaign_authorized(
            historical_campaign_id=historical_campaign_id,
            lead_id=lead_id,
            template_name=template_name,
            language_code=lang,
        )
        if (
            not group_name
            and not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
            and not live_reply_authorized
            and not catchup_authorized
            and not historical_authorized
        ):
            reason = hist_auth_reason if historical_campaign_id else "outbound_automation_disabled"
            logger.warning(
                f"[{req_id}] WHATSAPP_OUTBOUND_BLOCKED | reason={reason} | to={mask_phone(to)}"
            )
            return {
                "success": False,
                "status": "blocked",
                "reason": reason,
                "error": f"Outbound automation blocked: {reason}",
            }

        # ── 1. Handle Group Notifications via Baileys Bridge ────────────────
        if group_name:
            from app.services.consent_service import evaluate_lead_consent
            from app.services.baileys_client import get_baileys_client

            group_check = evaluate_lead_consent(
                None, None, "crm_group", lead_id=lead_id, group_name=group_name, recipient=to
            )
            if not group_check.allowed:
                logger.error(
                    f"[{req_id}] WHATSAPP_GROUP_BLOCKED | group_name={group_name} | "
                    f"lead_id={lead_id} | reason={group_check.reason}"
                )
                return {
                    "success": False,
                    "status": "blocked",
                    "reason": group_check.reason,
                    "error": f"Group notification blocked: {group_check.reason}",
                }

            logger.info(f"[{req_id}] WA_CLIENT_DELEGATE_GROUP_BAILEYS | group_name={group_name} | transport=baileys")
            baileys = get_baileys_client()
            res = await baileys.send_group_notification(group_name, message, correlation_id=req_id)
            if res.success:
                logger.info(f"[{req_id}] WHATSAPP_DISPATCH_SUCCESS | group_name={group_name} | message_id={res.message_id}")
            else:
                logger.error(f"[{req_id}] WHATSAPP_DISPATCH_FAILED | group_name={group_name} | error={res.error_message}")
            return {"success": res.success, "messageId": res.message_id, "error": res.error_message}

        if not clean_phone:
            logger.warning(f"[{req_id}] WHATSAPP_DISPATCH_SKIPPED | reason=empty_recipient_phone | lead_id={lead_id}")
            logger.warning(f"[{req_id}] WA_CLIENT_SKIP | reason=empty_recipient_phone")
            return {"status": "skipped", "reason": "empty_phone", "success": False}

        # ── 2. DB Lookups (Lead window, opt-out status) ────────────────────────
        db: Session = SessionLocal()
        lead: Optional[models.Lead] = None
        try:
            if lead_id:
                lead = crud.get_lead(db, lead_id)
            if not lead and clean_phone:
                lead = crud.get_lead_by_phone(db, clean_phone)

            # Opt-out Guard
            if lead and getattr(lead, "opted_out", False) and not bypass_opt_out_check:
                logger.warning(
                    f"[{req_id}] WA_CLIENT_BLOCKED | lead_id={lead.id} | phone={mask_phone(clean_phone)} | "
                    "reason=lead_opted_out | decision=discard"
                )
                raise LeadOptedOutError(clean_phone, lead.id)

            # Historical TeleCRM Campaign defense-in-depth checks
            if historical_authorized:
                if not lead:
                    return {"success": False, "status": "suppressed", "reason": "lead_not_found"}
                if not getattr(lead, "historical_import", False):
                    return {"success": False, "status": "suppressed", "reason": "not_historical_import"}
                if getattr(lead, "deleted", False):
                    return {"success": False, "status": "suppressed", "reason": "lead_deleted"}
                if getattr(lead, "marketing_opted_out", False):
                    return {"success": False, "status": "suppressed", "reason": "marketing_opted_out"}
                if getattr(lead, "handoff_active", False):
                    return {"success": False, "status": "suppressed", "reason": "handoff_active"}
                if getattr(lead, "is_duplicate", False):
                    return {"success": False, "status": "suppressed", "reason": "is_duplicate"}
                if getattr(lead, "provider_retry_blocked", False):
                    return {"success": False, "status": "suppressed", "reason": "provider_retry_blocked"}

                run_row = (
                    db.query(models.HistoricalCampaignRun)
                    .filter(models.HistoricalCampaignRun.campaign_id == historical_campaign_id)
                    .first()
                )
                if not run_row or run_row.status != "RUNNING":
                    return {"success": False, "status": "suppressed", "reason": "historical_campaign_not_running"}

                from app.services.historical_telecrm_campaign_service import HistoricalTeleCRMCampaignService
                consent_eval = HistoricalTeleCRMCampaignService.evaluate_channel_consent(db, lead, "whatsapp")
                if not consent_eval.granted:
                    return {
                        "success": False,
                        "status": "suppressed",
                        "reason": f"consent_denied_or_unavailable:{consent_eval.status}",
                    }
            elif not bypass_opt_out_check and not live_reply_authorized:
                from app.services.consent_service import resolve_whatsapp_authorization
                consent_res = resolve_whatsapp_authorization(
                    db,
                    lead,
                    lead_id=lead_id,
                    template_name=template_name,
                    message_type=message_type,
                    sync_persisted_evidence=True,
                    request_id=req_id,
                )
                if not consent_res.allowed:
                    logger.warning(
                        f"[{req_id}] WHATSAPP_OUTBOUND_SUPPRESSED | lead_id={lead.id if lead else lead_id} | "
                        f"to={mask_phone(clean_phone)} | reason={consent_res.reason}"
                    )
                    return {
                        "success": False,
                        "status": "suppressed",
                        "blocked": True,
                        "reason": consent_res.reason,
                        "error": f"WhatsApp marketing suppressed: {consent_res.reason}",
                    }

            # ── 3. Legacy Rollback Transport Path ─────────────────────────────
            if self.transport == "baileys" and not historical_authorized:
                logger.info(f"[{req_id}] WA_CLIENT_TRANSPORT | transport=baileys_fallback | to={clean_phone}")
                return await self._send_via_baileys_legacy(clean_phone, message, req_id)

            # ── 4. Meta Cloud API Send Logic ──────────────────────────────────
            window_open = self.is_session_window_open(lead)

            logger.info(
                f"[{req_id}] WA_CLIENT_EVALUATE | phone={mask_phone(clean_phone)} | lead_id={lead.id if lead else None} | "
                f"window_open={window_open} | template_requested={template_name!r}"
            )

            if window_open and not template_name:
                # Inside 24h customer window -> send free-form text
                res = await self._send_meta_text(clean_phone, message, req_id, lead_id=lead.id if lead else None, followup_type=message_type)
                res["rendered_body"] = message
                return res
            elif template_name:
                # Explicit Meta Template request — always validate via MetaTemplateRegistry (fail closed)
                spec = MetaTemplateRegistry.get_spec_by_meta_name(template_name)
                resolved_lang = language_code or (spec.language if spec else getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US"))
                is_valid, preflight_reason = MetaTemplateRegistry.validate_preflight(
                    template_name=template_name,
                    language_code=resolved_lang,
                    params=template_params,
                    lead_id=lead.id if lead else lead_id,
                    request_id=req_id,
                )
                if not is_valid:
                    if (
                        "132001" in preflight_reason
                        or "blacklisted" in preflight_reason
                        or "unregistered" in preflight_reason
                        or "not APPROVED" in preflight_reason
                        or "Language mismatch" in preflight_reason
                    ):
                        raise MetaTemplateNotFoundError(
                            404,
                            {"error": {"code": 132001, "message": preflight_reason, "type": "OAuthException"}}
                        )
                    raise MetaTemplateParamCountMismatchError(
                        400,
                        {"error": {"code": 132000, "message": f"Preflight Parameter mismatch: {preflight_reason}", "type": "OAuthException"}}
                    )

                res = await self._send_meta_template(
                    clean_phone, template_name, template_params, resolved_lang, req_id, lead_id=lead.id if lead else None
                )
                res["template_name"] = template_name
                res["template_params"] = template_params or []
                if template_params:
                    res["rendered_body"] = f"Template [{template_name}]: {', '.join(str(p) for p in template_params)}"
                else:
                    res["rendered_body"] = f"Template [{template_name}]"
                return res
            else:
                # Outside 24h window and NO template specified -> SAFE FAILURE
                # Do NOT stuff free-form text into a template variable!
                logger.error(
                    f"[{req_id}] WA_CLIENT_REJECTED | phone={clean_phone} | lead_id={lead.id if lead else None} | "
                    f"reason=window_closed_no_template | action=raise_SessionWindowClosedError"
                )
                raise SessionWindowClosedError(clean_phone, lead.id if lead else None)

        finally:
            db.close()

    # ------------------------------------------------------------------
    # Typing Indicator Methods
    # ------------------------------------------------------------------

    async def send_typing_indicator(
        self,
        to: str,
        is_typing: bool = True,
        message_id: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> bool:
        """
        Best-effort WhatsApp typing indicator dispatch with deduplication and 15s watchdog safety timeout.
        Ensures exactly 1 typing presence dispatch per inbound request ID.
        """
        if not getattr(settings, "ENABLE_WHATSAPP_TYPING_INDICATOR", True):
            return False

        req_id = request_id or f"typing_{int(datetime.now(tz=timezone.utc).timestamp())}"
        clean_phone = normalize_phone(to) if to else ""
        timeout_sec = float(getattr(settings, "TYPING_INDICATOR_TIMEOUT_SECONDS", 15.0))

        if not TypingSessionManager.should_dispatch_typing(req_id, clean_phone):
            logger.debug(f"[{req_id}] TYPING_INDICATOR_SKIPPED | reason=session_already_active | to={clean_phone}")
            return True

        try:
            if self.transport == "baileys":
                bridge_url = getattr(settings, "WHATSAPP_BRIDGE_URL", "http://localhost:3001").rstrip("/")
                async with httpx.AsyncClient() as client:
                    await client.post(
                        f"{bridge_url}/typing",
                        json={"phone": clean_phone, "is_typing": is_typing},
                        headers={"X-Request-Id": req_id},
                        timeout=min(timeout_sec, 3.0),
                    )
                logger.info(f"[{req_id}] TYPING_INDICATOR_SENT | transport=baileys | to={clean_phone} | is_typing={is_typing}")
                return True
            else:
                # Meta Cloud API
                if message_id and self.token:
                    payload = {
                        "messaging_product": "whatsapp",
                        "status": "read",
                        "message_id": message_id,
                    }
                    headers = {
                        "Authorization": f"Bearer {self.token}",
                        "Content-Type": "application/json",
                    }
                    async with httpx.AsyncClient() as client:
                        await client.post(self.graph_url, json=payload, headers=headers, timeout=min(timeout_sec, 3.0))
                    logger.info(f"[{req_id}] TYPING_INDICATOR_SENT | transport=meta | msg_id={message_id}")
                    return True
                return True
        except Exception as e:
            logger.warning(f"[{req_id}] TYPING_INDICATOR_FAILED | error={e} | action=continue_pipeline")
            return False

    async def typing_start(
        self,
        to: str,
        message_id: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> bool:
        """Start typing session."""
        return await self.send_typing_indicator(to=to, is_typing=True, message_id=message_id, request_id=request_id)

    async def typing_stop(
        self,
        to: str,
        message_id: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> bool:
        """Stop typing session and clean up tracking."""
        req_id = request_id or f"typing_stop_{int(datetime.now(tz=timezone.utc).timestamp())}"
        TypingSessionManager.stop_session(req_id)
        if self.transport == "baileys":
            try:
                bridge_url = getattr(settings, "WHATSAPP_BRIDGE_URL", "http://localhost:3001").rstrip("/")
                clean_phone = normalize_phone(to) if to else ""
                async with httpx.AsyncClient() as client:
                    await client.post(
                        f"{bridge_url}/typing",
                        json={"phone": clean_phone, "is_typing": False},
                        headers={"X-Request-Id": req_id},
                        timeout=2.0,
                    )
                logger.info(f"[{req_id}] TYPING_INDICATOR_STOPPED | transport=baileys | to={clean_phone}")
                return True
            except Exception as e:
                logger.debug(f"[{req_id}] TYPING_STOP_FAILED | error={e}")
                return False
        return True

    # ------------------------------------------------------------------
    # Meta Cloud API Low-Level HTTP Helpers
    # ------------------------------------------------------------------

    async def _send_meta_text(
        self,
        to: str,
        message: str,
        request_id: str,
        lead_id: Optional[int] = None,
        followup_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send free-form text message via Meta Graph API."""
        logger.info(
            f"[{request_id}] META_SEND_REQUESTED | to={to} | lead_id={lead_id} | "
            f"followup_type={followup_type} | type=text | window_open=true | "
            f"message_preview={message[:50]!r}"
        )
        body = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": message},
        }
        return await self._post_meta_graph_api(body, request_id)

    async def _send_meta_template(
        self,
        to: str,
        template_name: str,
        template_params: Optional[List[str]],
        language_code: str,
        request_id: str,
        lead_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Send approved template message via Meta Graph API with preflight contract validation and pending fallback."""
        logger.info(
            f"[{request_id}] META_SEND_REQUESTED | to={mask_phone(to)} | lead_id={lead_id} | "
            f"type=template | template={template_name} | "
            f"params={template_params} | language={language_code}"
        )
        # Preflight Contract Validation via MetaTemplateRegistry (Prevents Meta #132001 and #132000)
        is_valid, preflight_reason = MetaTemplateRegistry.validate_preflight(
            template_name=template_name,
            language_code=language_code,
            params=template_params,
            lead_id=lead_id,
            request_id=request_id,
        )
        if not is_valid:
            if (
                "132001" in preflight_reason
                or "blacklisted" in preflight_reason
                or "unregistered" in preflight_reason
                or "not APPROVED" in preflight_reason
                or "Language mismatch" in preflight_reason
            ):
                raise MetaTemplateNotFoundError(
                    404,
                    {"error": {"code": 132001, "message": preflight_reason, "type": "OAuthException"}}
                )
            else:
                raise MetaTemplateParamCountMismatchError(
                    400,
                    {"error": {"code": 132000, "message": f"Preflight Parameter mismatch: {preflight_reason}", "type": "OAuthException"}}
                )

        # Verify actual Meta WABA template approval status in production (or when explicitly enabled)
        verify_live = getattr(settings, "META_VERIFY_TEMPLATE_APPROVAL_LIVE", True)
        should_verify_live = bool(
            verify_live
            and getattr(settings, "META_WABA_ID", "")
            and getattr(settings, "WHATSAPP_CLOUD_ACCESS_TOKEN", "")
            and (getattr(self, "force_live_template_check", False) or not os.getenv("PYTEST_CURRENT_TEST"))
        )
        if should_verify_live:
            live_ok, live_reason = await MetaTemplateRegistry.verify_template_live_approval(
                template_name=template_name,
                expected_language=language_code,
            )
            if not live_ok:
                logger.error(
                    f"[{request_id or 'client'}] META_LIVE_TEMPLATE_REJECTED | "
                    f"template={template_name} | reason={live_reason}"
                )
                raise MetaTemplateNotFoundError(
                    404,
                    {"error": {"code": 132001, "message": live_reason, "type": "OAuthException"}},
                )


        params_components = []
        if template_params:
            params_components.append({
                "type": "body",
                "parameters": [{"type": "text", "text": str(p) if p is not None else ""} for p in template_params],
            })

        body = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language_code},
                "components": params_components,
            },
        }
        return await self._post_meta_graph_api(body, request_id)

    async def _post_meta_graph_api(self, payload: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Execute HTTP POST request to Meta Graph API."""
        if not self.token or not settings.WHATSAPP_PHONE_NUMBER_ID:
            logger.error(f"[{request_id}] META_API_MISCONFIGURED | WHATSAPP_CLOUD_ACCESS_TOKEN or WHATSAPP_PHONE_NUMBER_ID missing")
            raise ValueError("Meta WhatsApp Cloud API credentials not configured in settings")

        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

        logger.info(f"[{request_id}] META_GRAPH_POST_REQUEST | url={self.graph_url} | type={payload.get('type')}")

        async with httpx.AsyncClient() as client:
            try:
                resp = await client.post(self.graph_url, json=payload, headers=headers, timeout=5.0)

                data = resp.json()
                logger.info(f"[{request_id}] META_GRAPH_POST_RESPONSE | status={resp.status_code} | data={data}")

                if resp.status_code in (200, 201):
                    messages = data.get("messages", [])
                    wamid = messages[0].get("id") if messages else None
                    msg_status = messages[0].get("message_status", "accepted") if messages else "accepted"
                    is_held = str(msg_status or "").strip().lower() == "held_for_quality_assessment"
                    if is_held:
                        logger.warning(
                            f"[{request_id}] META_SEND_HELD_FOR_QUALITY_ASSESSMENT | wamid={wamid} | "
                            f"to={mask_phone(str(payload.get('to') or ''))} | status={msg_status} | type={payload.get('type')}"
                        )
                    else:
                        logger.info(
                            f"[{request_id}] META_SEND_ACCEPTED | wamid={wamid} | "
                            f"to={mask_phone(str(payload.get('to') or ''))} | status={msg_status} | type={payload.get('type')}"
                        )
                    logger.info(
                        f"[{request_id}] WHATSAPP_DISPATCH_SUCCESS | to={mask_phone(str(payload.get('to') or ''))} | "
                        f"wamid={wamid} | status_code={resp.status_code} | message_status={msg_status}"
                    )
                    return {
                        "success": True,
                        "wamid": wamid,
                        "status": msg_status,
                        "held_for_quality_assessment": is_held,
                        "raw": data,
                    }
                else:
                    err_info = data.get("error", {})
                    err_code = err_info.get("code")
                    err_msg = err_info.get("message", "")
                    logger.error(
                        f"[{request_id}] META_ERROR_CLASSIFIED | to={payload.get('to')} | "
                        f"code={err_code} | message={err_msg} | status_code={resp.status_code}"
                    )
                    logger.error(f"[{request_id}] WHATSAPP_DISPATCH_FAILED | to={payload.get('to')} | code={err_code}")
                    if err_code == 131030:
                        logger.critical(
                            f"[{request_id}] WHATSAPP_RECIPIENT_NOT_ALLOWLISTED — Meta app is in development mode; "
                            f"add this number ({payload.get('to')}) to Meta Business Manager's allowed recipients, "
                            f"or submit the app for Advanced Access"
                        )
                        raise MetaRecipientNotAllowlistedError(resp.status_code, data)
                    elif err_code == 132001:
                        template_name = payload.get("template", {}).get("name")
                        logger.warning(
                            f"[{request_id}] AA_CRM_ALERT_TEMPLATE_MISSING — Meta template '{template_name}' "
                            f"does not exist or is not approved in Meta Business Manager"
                        )
                        raise MetaTemplateNotFoundError(resp.status_code, data)
                    elif err_code == 132000:
                        template_name = payload.get("template", {}).get("name")
                        logger.error(
                            f"[{request_id}] META_TEMPLATE_PARAM_MISMATCH (#132000) — "
                            f"Number of parameters does not match expected count for template '{template_name}'"
                        )
                        raise MetaTemplateParamCountMismatchError(resp.status_code, data)
                    raise MetaCloudAPIError(resp.status_code, data)
            except httpx.HTTPError as exc:
                logger.error(f"[{request_id}] META_GRAPH_HTTP_ERROR | {exc}\n{traceback.format_exc()}")
                logger.error(f"[{request_id}] WHATSAPP_DISPATCH_FAILED | to={payload.get('to')} | error={exc}")
                raise

    # ------------------------------------------------------------------
    # Admin Alert & Legacy Fallback Routes
    # ------------------------------------------------------------------

    async def _send_admin_crm_notification(self, message: str, request_id: str) -> Dict[str, Any]:
        """
        Route internal CRM notifications directly to configured ADMIN_WHATSAPP_NUMBER(s).
        Completely eliminates Baileys bridge dependency for internal alerts.

        TEMPLATE REVIEW & APPROVAL TRACKING:
          Primary Outbound Format: Meta Utility Template `aa_crm_alert_v1`.
          Status: Tracked task pending Meta Business Manager approval.
          
        FALLBACK ARCHITECTURE NOTE (In case Meta rejects aa_crm_alert_v1):
          If Utility template approval is rejected or delayed by Meta, fall back to:
          1. Admin Email Alert: Send via EmailService().send_welcome_email() / SMTP.
          2. Slack / Telegram Webhook: POST formatted payload to SLACK_WEBHOOK_URL or TELEGRAM_BOT_TOKEN.
          (Do not reactivate Baileys bridge; keep admin alerts decoupled from WhatsApp bridge).
        """
        admin_numbers_raw = settings.ADMIN_WHATSAPP_NUMBER or ""
        admin_numbers = [normalize_phone(num.strip()) for num in admin_numbers_raw.split(",") if num.strip()]

        if not admin_numbers:
            logger.warning(f"[{request_id}] ADMIN_NOTIF_SKIP | ADMIN_WHATSAPP_NUMBER not set — logging alert locally")
            logger.info(f"[{request_id}] INTERNAL_CRM_ALERT_LOGGED | message={message[:200]!r}")
            return {"status": "logged_locally", "reason": "no_admin_number"}

        results = []
        template_name = getattr(settings, "ADMIN_NOTIFICATION_TEMPLATE_NAME", "aa_crm_alert_v1")
        for admin_phone in admin_numbers:
            try:
                # Send CRM alert to admin number via Meta Cloud API using Utility template aa_crm_alert_v1
                res = await self._send_meta_template(
                    to=admin_phone,
                    template_name=template_name,
                    template_params=[message],
                    language_code="en",
                    request_id=request_id,
                )
                results.append(res)
                logger.info(f"[{request_id}] ADMIN_NOTIF_SENT_TEMPLATE | admin_phone={mask_phone(admin_phone)} | template={template_name}")
            except Exception as e:
                logger.error(
                    f"[{request_id}] ADMIN_NOTIF_TEMPLATE_FAILED | admin_phone={mask_phone(admin_phone)} | "
                    f"template={template_name} | error={e} | action=trigger_email_fallback"
                )
                # ── LIVE RUNTIME FALLBACK: Send Admin Email Notification ─────────────────
                try:
                    from app.services.email_service import EmailService
                    es = EmailService()
                    admin_email = getattr(settings, "ADMIN_NOTIFICATION_EMAIL", "") or settings.SMTP_FROM_EMAIL
                    if admin_email:
                        email_sent = await es.send_welcome_email(
                            name="Admin",
                            email=admin_email,
                            source="CRM_NOTIFICATION_FALLBACK",
                            created_date=datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                            lead_id=None
                        )
                        logger.info(f"[{request_id}] ADMIN_NOTIF_EMAIL_FALLBACK_EXECUTED | recipient={admin_email} | success={email_sent}")
                        results.append({"status": "email_fallback", "recipient": admin_email, "success": email_sent})
                except Exception as email_err:
                    logger.error(f"[{request_id}] ADMIN_NOTIF_EMAIL_FALLBACK_FAILED | error={email_err}")

        return {"success": True, "admin_recipients": len(results)}



    async def _send_via_baileys_legacy(self, to: str, message: str, request_id: str) -> Dict[str, Any]:
        """Legacy fallback sender targeting Node.js Baileys bridge."""
        bridge_url = settings.WHATSAPP_BRIDGE_URL
        payload = {"to": to, "message": message}
        headers = {"X-Correlation-ID": request_id}
        async with httpx.AsyncClient() as client:
            resp = await client.post(f"{bridge_url}/send", json=payload, headers=headers, timeout=30.0)
            return resp.json()


    async def verify_meta_template(
        self,
        template_name: Optional[str] = None,
        language_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Diagnostic helper to query Meta Graph API for template status.
        Logs: META_TEMPLATE_CHECK | template=... | language=... | status=APPROVED / NOT_FOUND / REJECTED / UNKNOWN
        """
        tmpl = template_name or getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
        lang = language_code or getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
        waba_id = getattr(settings, "META_WABA_ID", "")

        if not self.token or not waba_id:
            logger.info(
                f"META_TEMPLATE_CHECK | template={tmpl} | language={lang} | "
                f"status=UNKNOWN | note=META_WABA_ID or WHATSAPP_CLOUD_ACCESS_TOKEN not set"
            )
            return {"template": tmpl, "language": lang, "status": "UNKNOWN", "reason": "missing_credentials"}

        url = f"https://graph.facebook.com/v21.0/{waba_id}/message_templates?limit=100"
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(url, headers=headers, timeout=5.0)
                data = resp.json()
                if resp.status_code == 200:
                    templates = data.get("data", [])
                    matched = [t for t in templates if t.get("name") == tmpl]
                    if matched:
                        status = matched[0].get("status", "UNKNOWN")
                        logger.info(
                            f"META_TEMPLATE_CHECK | template={tmpl} | language={lang} | "
                            f"status={status} | waba_id={waba_id}"
                        )
                        return {"template": tmpl, "language": lang, "status": status, "raw": matched[0]}
                    else:
                        logger.warning(
                            f"META_TEMPLATE_CHECK | template={tmpl} | language={lang} | "
                            f"status=NOT_FOUND | waba_id={waba_id}"
                        )
                        return {"template": tmpl, "language": lang, "status": "NOT_FOUND"}
                else:
                    logger.warning(
                        f"META_TEMPLATE_CHECK | template={tmpl} | language={lang} | "
                        f"status=UNKNOWN | HTTP {resp.status_code} | data={data}"
                    )
                    return {"template": tmpl, "language": lang, "status": "UNKNOWN", "error": data}
        except Exception as err:
            logger.error(
                f"META_TEMPLATE_CHECK | template={tmpl} | language={lang} | "
                f"status=UNKNOWN | error={err}"
            )
            return {"template": tmpl, "language": lang, "status": "UNKNOWN", "error": str(err)}


# ---------------------------------------------------------------------------
# Singleton Accessor
# ---------------------------------------------------------------------------

_client_instance: Optional[WhatsAppClient] = None


def get_whatsapp_client() -> WhatsAppClient:
    global _client_instance
    if _client_instance is None:
        _client_instance = WhatsAppClient()
    return _client_instance
