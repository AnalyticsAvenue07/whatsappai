"""
Baileys Bridge HTTP Client — Dedicated transport for CRM group notifications.

Isolation Principle:
  - Used EXCLUSIVELY for sending group notifications to "Crm Testing" group.
  - Never used for candidate communication (greeting, replies, AI responses).
  - Communicates directly with Node.js Baileys bridge HTTP server (/send).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# Cache for resolved group JIDs: {group_name: (jid, timestamp)}
_GROUP_JID_CACHE: Dict[str, Tuple[str, float]] = {}


# Known placeholder/invalid group JID previously shipped as a fallback default
_PLACEHOLDER_GROUP_JIDS = frozenset({"1203630248888@g.us"})


@dataclass
class BaileysResult:
    success: bool
    message_id: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None


class BaileysBridgeClient:
    """
    HTTP client communicating directly with the Baileys Node.js WhatsApp Bridge.
    Restricted strictly to group notifications (CRM_NOTIFICATION).
    """

    def __init__(self, bridge_url: Optional[str] = None):
        self.bridge_url = (bridge_url or settings.WHATSAPP_BRIDGE_URL).rstrip("/")

    async def _resolve_group_jid(
        self,
        group_name: str,
        client: httpx.AsyncClient,
        *,
        bypass_configured: bool = False,
    ) -> Optional[str]:
        """Resolve WhatsApp group JID by group name from cache, config, or bridge /groups endpoint."""
        now = time.time()
        gn_clean = group_name.strip().lower()

        # Check in-memory cache (valid for 60s)
        if not bypass_configured and gn_clean in _GROUP_JID_CACHE:
            jid, cached_at = _GROUP_JID_CACHE[gn_clean]
            if now - cached_at < 60.0 and jid and jid not in _PLACEHOLDER_GROUP_JIDS:
                return jid

        # Check configured JIDs (ignoring known placeholder fallback)
        if not bypass_configured:
            configured_jid = ""
            if gn_clean in (settings.CRM_UPDATES_GROUP.strip().lower(), "crm updates", settings.CRM_UPDATES_GROUP_NAME.strip().lower()):
                configured_jid = (getattr(settings, "CRM_UPDATES_GROUP_JID", "") or "").strip()
            elif gn_clean in (settings.CRM_NEW_LEAD_GROUP.strip().lower(), "crm testing", settings.CRM_TESTING_GROUP_NAME.strip().lower()):
                configured_jid = (getattr(settings, "CRM_TESTING_GROUP_JID", "") or "").strip()

            if configured_jid in _PLACEHOLDER_GROUP_JIDS:
                logger.warning(
                    f"CRM_GROUP_JID_PLACEHOLDER_IGNORED | group_name={group_name} | "
                    f"jid={configured_jid} | action=fallback_to_live_groups_lookup"
                )
            elif configured_jid and "@g.us" in configured_jid:
                _GROUP_JID_CACHE[gn_clean] = (configured_jid, now)
                return configured_jid

        # Fetch from bridge GET /groups
        try:
            r = await client.get(f"{self.bridge_url}/groups", timeout=3.0)
            if r.status_code == 200:
                data = r.json()
                groups = data.get("groups", [])
                for g in groups:
                    subj = (g.get("subject") or g.get("name") or "").strip().lower()
                    if subj == gn_clean:
                        jid = g.get("id") or g.get("jid")
                        if jid:
                            _GROUP_JID_CACHE[gn_clean] = (jid, now)
                            return jid
        except Exception as e:
            logger.debug(f"Could not resolve group JID from bridge: {e}")

        return None

    async def send_group_notification(
        self,
        group_name: str,
        message: str,
        correlation_id: str,
        timeout_seconds: float = 10.0,
    ) -> BaileysResult:
        """
        Send a group notification to the target WhatsApp group via Baileys bridge HTTP /send endpoint.
        """
        from app.services.consent_service import _looks_like_personal_phone
        if not group_name or not str(group_name).strip() or _looks_like_personal_phone(group_name):
            logger.error(
                f"[{correlation_id}] CRM_GROUP_BLOCKED | group_name={group_name!r} | "
                "reason=invalid_or_personal_phone_target"
            )
            return BaileysResult(
                success=False,
                error_code="INVALID_GROUP_TARGET",
                error_message="Internal CRM notifications must target a WhatsApp group, never a personal phone",
            )

        endpoint = f"{self.bridge_url}/send"
        headers = {
            "Content-Type": "application/json",
            "X-Correlation-Id": correlation_id,
            "X-Request-Id": correlation_id,
        }

        logger.info(
            f"[{correlation_id}] CRM_GROUP_RESOLUTION_STARTED | requested_group={group_name}"
        )

        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                resolved_jid = await self._resolve_group_jid(group_name, client)

                logger.info(
                    f"[{correlation_id}] CRM_GROUP_RESOLVED | requested_group={group_name} | "
                    f"resolved_group={group_name} | resolved_jid={resolved_jid or 'by_name'}"
                )

                payload = {
                    "group_name": group_name,
                    "message": message,
                }
                if resolved_jid:
                    payload["group_jid"] = resolved_jid
                    payload["groupId"] = resolved_jid

                logger.info(
                    f"[{correlation_id}] CRM_GROUP_SEND_STARTED | group_name={group_name} | "
                    f"bridge_endpoint={endpoint}"
                )

                response = await client.post(endpoint, json=payload, headers=headers)

                # If a cached/configured JID returned 404 GROUP_NOT_FOUND, evict cache and retry once via live /groups lookup
                if response.status_code == 404 and resolved_jid:
                    gn_clean = group_name.strip().lower()
                    _GROUP_JID_CACHE.pop(gn_clean, None)
                    live_jid = await self._resolve_group_jid(group_name, client, bypass_configured=True)
                    if live_jid and live_jid != resolved_jid:
                        logger.warning(
                            f"[{correlation_id}] CRM_GROUP_JID_REFRESHED | group_name={group_name} | "
                            f"stale_jid={resolved_jid} | live_jid={live_jid}"
                        )
                        payload["group_jid"] = live_jid
                        payload["groupId"] = live_jid
                        response = await client.post(endpoint, json=payload, headers=headers)

                if response.status_code == 200:
                    data = response.json()
                    msg_id = data.get("messageId") or data.get("id")
                    if data.get("success") is False or not msg_id:
                        err_code = data.get("code", "BAILEYS_UNCONFIRMED_SEND")
                        err_msg = data.get("error", "Bridge returned 200 without messageId confirmation")
                        logger.error(
                            f"[{correlation_id}] CRM_GROUP_SEND_UNCONFIRMED | group_name={group_name} | "
                            f"code={err_code} | error={err_msg}"
                        )
                        return BaileysResult(
                            success=False,
                            error_code=err_code,
                            error_message=err_msg,
                        )
                    logger.info(
                        f"[{correlation_id}] CRM_GROUP_SEND_SUCCESS | group_name={group_name} | "
                        f"message_id={msg_id}"
                    )
                    logger.info(
                        f"GROUP_NOTIFICATION_BAILEYS_SUCCESS | correlation_id={correlation_id} | "
                        f"group_name={group_name} | message_id={msg_id}"
                    )
                    return BaileysResult(success=True, message_id=msg_id)

                error_body = response.text[:300]
                try:
                    err_json = response.json()
                    err_code = err_json.get("code", "BAILEYS_HTTP_ERROR")
                    err_msg = err_json.get("error", error_body)
                except Exception:
                    err_code = "BAILEYS_HTTP_ERROR"
                    err_msg = error_body

                logger.error(
                    f"[{correlation_id}] CRM_GROUP_SEND_FAILED | group_name={group_name} | "
                    f"code={err_code} | error={err_msg}"
                )

                if response.status_code == 404 and ("GROUP_NOT_FOUND" in str(err_code) or "not found" in str(err_msg).lower()):
                    if group_name.strip().lower() in (settings.CRM_UPDATES_GROUP.strip().lower(), "crm updates"):
                        not_found_code = "CRM_UPDATES_GROUP_NOT_FOUND"
                    elif group_name.strip().lower() in (settings.CRM_NEW_LEAD_GROUP.strip().lower(), "crm testing"):
                        not_found_code = "CRM_TESTING_GROUP_NOT_FOUND"
                    else:
                        not_found_code = "CRM_GROUP_NOT_FOUND"

                    logger.error(
                        f"GROUP_NOTIFICATION_BAILEYS_FAILED | correlation_id={correlation_id} | "
                        f"group_name={group_name} | code={not_found_code} | error={err_msg}"
                    )
                    return BaileysResult(
                        success=False,
                        error_code=not_found_code,
                        error_message=f"Group '{group_name}' not found on Baileys bridge",
                    )

                if response.status_code == 503:
                    logger.warning(
                        f"GROUP_NOTIFICATION_BAILEYS_FAILED | correlation_id={correlation_id} | "
                        f"group_name={group_name} | code=BRIDGE_NOT_READY | error={err_msg}"
                    )
                    return BaileysResult(
                        success=False,
                        error_code="BRIDGE_NOT_READY",
                        error_message=err_msg,
                    )

                logger.error(
                    f"GROUP_NOTIFICATION_BAILEYS_FAILED | correlation_id={correlation_id} | "
                    f"group_name={group_name} | status={response.status_code} | code={err_code} | error={err_msg}"
                )
                return BaileysResult(
                    success=False,
                    error_code=err_code,
                    error_message=err_msg,
                )

        except httpx.TimeoutException:
            logger.error(
                f"[{correlation_id}] CRM_GROUP_SEND_FAILED | group_name={group_name} | "
                f"code=TIMEOUT | error=HTTP request timed out after {timeout_seconds}s"
            )
            logger.error(
                f"GROUP_NOTIFICATION_BAILEYS_FAILED | correlation_id={correlation_id} | "
                f"group_name={group_name} | code=TIMEOUT | error=HTTP request timed out after {timeout_seconds}s"
            )
            return BaileysResult(
                success=False,
                error_code="TIMEOUT",
                error_message=f"Bridge HTTP send timeout ({timeout_seconds}s)",
            )
        except Exception as exc:
            logger.error(
                f"[{correlation_id}] CRM_GROUP_SEND_FAILED | group_name={group_name} | "
                f"code=CONNECT_ERROR | error={exc}"
            )
            logger.error(
                f"GROUP_NOTIFICATION_BAILEYS_FAILED | correlation_id={correlation_id} | "
                f"group_name={group_name} | code=CONNECT_ERROR | error={exc}"
            )
            return BaileysResult(
                success=False,
                error_code="CONNECT_ERROR",
                error_message=str(exc),
            )


# Global singleton instance
_baileys_client: Optional[BaileysBridgeClient] = None


def get_baileys_client() -> BaileysBridgeClient:
    global _baileys_client
    if _baileys_client is None:
        _baileys_client = BaileysBridgeClient()
    return _baileys_client


BaileysClient = BaileysBridgeClient

