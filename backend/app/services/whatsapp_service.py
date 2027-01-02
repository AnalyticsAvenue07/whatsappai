"""
WhatsApp Service — bridge communication layer with group protection.

Group Protection Policy
-----------------------
The Crm Testing group is a PROTECTED internal channel.

Only messages of type ``MessageType.CRM_NOTIFICATION`` may be sent there.
Any other type is rejected, logged as a ``CRM_GROUP_VIOLATION``, and
a ``GroupMessageViolationError`` is raised — so the caller knows the
message was NOT delivered.

Usage
-----
    # ✅ CRM notification — allowed:
    await svc.send_to_group_safe("Crm Testing", text, MessageType.CRM_NOTIFICATION)

    # ✅ Greeting to lead's personal phone — always allowed:
    await svc.send_to_phone("+919876543210", greeting_text)

    # ❌ Welcome message to CRM group — raises GroupMessageViolationError:
    await svc.send_to_group_safe("Crm Testing", text, MessageType.WELCOME_MESSAGE)
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, Any

import httpx

from app.config import settings
from app.services.message_types import (
    ALLOWED_GROUP_MESSAGE_TYPES,
    GroupMessageViolationError,
    MessageType,
    BridgeRouteNotFoundError,
    BridgeGroupNotFoundError,
    BridgePayloadValidationError,
    BridgeAuthSessionError,
    BridgeBaileysSendError,
    OutboundPolicyViolationError,
)

logger = logging.getLogger(__name__)


class WhatsAppService:
    """
    Communicates with the Baileys WhatsApp bridge (Node.js / index.js).

    All methods are coroutines — use ``await`` when calling them.
    Methods never raise on network errors unless the caller specifically
    needs to handle the failure (group violations always raise).
    """

    def __init__(self) -> None:
        self.bridge_url: str = settings.WHATSAPP_BRIDGE_URL
        self.admin_number: str = settings.ADMIN_WHATSAPP_NUMBER

    # ------------------------------------------------------------------
    # Low-level send
    # ------------------------------------------------------------------

    async def send_message(
        self,
        to: str,
        message: str,
        group_name: Optional[str] = None,
        request_id: Optional[str] = None,
        event_id: Optional[int] = None,
        category: Optional[Any] = None,
        originating_module: str = "manual_api",
        template_name: Optional[str] = None,
        template_params: Optional[list] = None,
        lead_id: Optional[int] = None,
    ) -> dict:
        """
        Send a WhatsApp message via the unified WhatsAppClient facade.
        Delegates to Meta Cloud API (or Baileys legacy transport if configured).
        """
        from app.services.whatsapp_client import get_whatsapp_client
        client = get_whatsapp_client()
        return await client.send_message(
            to=to,
            message=message,
            group_name=group_name,
            template_name=template_name,
            template_params=template_params,
            request_id=request_id,
            lead_id=lead_id,
            event_id=event_id,
            message_type=category.value if hasattr(category, "value") else (str(category) if category else None),
        )


    # ------------------------------------------------------------------
    # Protected group send (enforces message type policy)
    # ------------------------------------------------------------------

    async def send_to_group_safe(
        self,
        group_name: str,
        message: str,
        message_type: MessageType | str,
        request_id: Optional[str] = None,
        event_id: Optional[int] = None,
    ) -> dict:
        """
        Send a message to a WhatsApp group with type-level access control.

        If the destination is the Crm Testing group and the message type is
        NOT in the allowlist, the message is REJECTED — a structured
        CRM_GROUP_VIOLATION log is written and GroupMessageViolationError
        is raised.

        Parameters
        ----------
        group_name   : Exact WhatsApp group name (case-sensitive).
        message      : Message text to send.
        message_type : Type classification (MessageType enum or string).
        """
        if isinstance(message_type, str):
            try:
                message_type = MessageType(message_type)
            except ValueError:
                pass

        is_crm_group: bool = (
            group_name.strip().lower() in (
                settings.CRM_NEW_LEAD_GROUP.strip().lower(),
                settings.CRM_UPDATES_GROUP.strip().lower(),
                settings.CRM_UPDATES_GROUP_NAME.strip().lower(),
                settings.CRM_TESTING_GROUP_NAME.strip().lower(),
            )
        )

        if is_crm_group and message_type not in ALLOWED_GROUP_MESSAGE_TYPES:
            logger.error(
                "CRM_GROUP_VIOLATION | "
                f"group={group_name!r} | "
                f"message_type={message_type.value if hasattr(message_type, 'value') else message_type} | "
                f"allowed={[t.value for t in ALLOWED_GROUP_MESSAGE_TYPES]} | "
                f"timestamp={datetime.now(tz=timezone.utc).isoformat()} | "
                "action=REJECTED — message NOT sent"
            )
            raise GroupMessageViolationError(group_name, message_type)

        logger.info(
            f"WHATSAPP_GROUP_SEND | transport=baileys | group={group_name!r} | "
            f"type={message_type.value if hasattr(message_type, 'value') else message_type} | chars={len(message)}"
        )
        from app.services.outbound_policy import MessageCategory
        category = MessageCategory.CRM_NOTIFICATION
        if message_type == MessageType.WELCOME_MESSAGE:
            category = MessageCategory.WELCOME_MESSAGE
        elif message_type == MessageType.AI_RESPONSE:
            category = MessageCategory.AI_REPLY
        elif message_type == MessageType.MANUAL_MESSAGE:
            category = MessageCategory.MANUAL

        orig_mod = "webhooks"
        if event_id:
            orig_mod = "outbound_queue"
        elif request_id and request_id.startswith("hand_"):
            orig_mod = "handoff_lifecycle"
        elif request_id and request_id.startswith("lg_"):
            orig_mod = "langgraph_orchestrator"
        elif request_id and request_id.startswith("fail_"):
            orig_mod = "ai_gateway"

        return await self.send_message(
            "", message, group_name=group_name, request_id=request_id, event_id=event_id,
            category=category, originating_module=orig_mod
        )

    # ------------------------------------------------------------------
    # Convenience: send to lead phone (bypasses group guard — individual)
    # ------------------------------------------------------------------

    async def send_to_phone(
        self,
        phone: str,
        message: str,
        request_id: Optional[str] = None,
        event_id: Optional[int] = None,
        category: Optional[Any] = None,
        originating_module: str = "message_handler"
    ) -> dict:
        """
        Send a WhatsApp message directly to a lead's phone number via Meta Cloud API.
        """
        if not phone:
            logger.warning("WHATSAPP_SKIPPED | reason=empty_phone_number")
            return {"success": False, "reason": "empty_phone_number"}

        clean = phone.replace("whatsapp:", "").replace("+", "").replace(" ", "").replace("-", "")
        if len(clean) == 10 and clean.isdigit():
            clean = "91" + clean

        logger.info(f"WHATSAPP_DIRECT_SEND | transport=cloud_api | to={clean} | chars={len(message)}")
        from app.services.outbound_policy import MessageCategory
        resolved_category = category or MessageCategory.AI_REPLY
        return await self.send_message(
            clean, message, request_id=request_id, event_id=event_id,
            category=resolved_category, originating_module=originating_module
        )

    # ------------------------------------------------------------------
    # Backward-compatible helpers
    # ------------------------------------------------------------------

    async def send_to_group(self, group_name: str, message: str) -> dict:
        """
        Legacy helper — sends to group WITHOUT type validation.

        .. deprecated::
            Use ``send_to_group_safe()`` with an explicit MessageType.
            This method is retained only for backward compatibility with
            code that predates the group protection policy.
        """
        logger.warning(
            f"send_to_group() called without MessageType — "
            f"group={group_name!r}. Use send_to_group_safe() instead."
        )
        return await self.send_message("", message, group_name=group_name)

    async def send_lead_notification(
        self,
        lead_name: str,
        lead_phone: str,
        action: str = "created",
    ) -> dict:
        """Formatted lead notification — routes through group safe send."""
        if action == "created":
            message = (
                f"🆕 *New Lead Created!*\n\n"
                f"👤 Name: {lead_name}\n"
                f"📱 Phone: {lead_phone}\n"
                f"📊 Status: New\n\n"
                "Please follow up with this lead."
            )
        else:
            message = (
                f"🔄 *Lead Updated*\n\n"
                f"👤 Name: {lead_name}\n"
                f"📱 Phone: {lead_phone}\n\n"
                "Lead information has been updated in CRM."
            )

        return await self.send_to_group_safe(
            settings.CRM_UPDATES_GROUP_NAME, message, MessageType.CRM_NOTIFICATION
        )

    async def get_connection_status(self) -> str:
        """Check WhatsApp bridge connection status with a short fail-fast timeout."""
        async with httpx.AsyncClient(timeout=2.0) as client:
            try:
                response = await client.get(f"{self.bridge_url}/status")
                response.raise_for_status()
                data = response.json()
                return data.get("status", "unknown")
            except Exception:
                return "disconnected"