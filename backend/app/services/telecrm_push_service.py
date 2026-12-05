"""
TeleCRM Push Service — Outbound status synchronization engine.

Pushes lead updates (e.g. status changes inside application UI) to TeleCRM.

Endpoint:
  POST https://app.telecrm.in/api/b1/enterprise/{EID}/autoupdatelead

Headers:
  Authorization: Bearer <token> or x-api-key: <token>
  Content-Type: application/json

Body:
  {
    "fields": {
      "phone": "919999999999",
      "status": "Contacted"
    }
  }
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
RETRY_DELAYS = [2, 5, 10]
REQUEST_TIMEOUT = 15.0


class TeleCRMPushService:
    """HTTP client for TeleCRM Push API (App -> TeleCRM sync)."""

    def __init__(self) -> None:
        self.access_token: str = settings.TELECRM_ACCESS_TOKEN
        self.enterprise_id: str = settings.TELECRM_ENTERPRISE_ID
        self.timeout: float = REQUEST_TIMEOUT

    @property
    def push_url(self) -> str:
        return f"https://app.telecrm.in/api/b1/enterprise/{self.enterprise_id}/autoupdatelead"

    def _headers(self) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.access_token}",
        }
        if self.access_token:
            headers["x-api-key"] = self.access_token
        return headers

    async def update_lead_status(
        self,
        phone: str,
        new_status: str,
        lead_id: Optional[str] = None,
        name: Optional[str] = None,
        email: Optional[str] = None,
        retry_count: int = 0,
    ) -> bool:
        """
        Push lead status update to TeleCRM autoupdatelead endpoint.

        Returns True on HTTP 200 success, False otherwise.
        """
        if not self.access_token or not self.enterprise_id:
            logger.error("TELECRM_PUSH_SKIPPED | reason=missing_token_or_enterprise_id")
            return False

        if not phone and not lead_id:
            logger.error("TELECRM_PUSH_SKIPPED | reason=missing_phone_and_lead_id")
            return False

        fields: Dict[str, Any] = {
            "status": new_status,
        }

        if phone:
            # TeleCRM expects normalized 10 or 12 digit phone
            clean_phone = phone.replace("+", "").replace(" ", "").strip()
            fields["phone"] = clean_phone
        if name:
            fields["name"] = name
        if email:
            fields["email"] = email

        payload = {"fields": fields}

        start_time = datetime.now(tz=timezone.utc)
        logger.info(
            f"TELECRM_PUSH_STARTED | url={self.push_url} | phone={phone} | "
            f"new_status={new_status} | retry={retry_count}"
        )

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    self.push_url,
                    json=payload,
                    headers=self._headers(),
                )

                duration_ms = int((datetime.now(tz=timezone.utc) - start_time).total_seconds() * 1000)

                if response.status_code == 200:
                    logger.info(
                        f"TELECRM_PUSH_COMPLETED | phone={phone} | new_status={new_status} | "
                        f"duration_ms={duration_ms} | response={response.text[:200]}"
                    )
                    return True

                elif response.status_code >= 500:
                    logger.warning(
                        f"TELECRM_PUSH_SERVER_ERROR | status={response.status_code} | "
                        f"retry={retry_count + 1}/{MAX_RETRIES} | body={response.text[:200]}"
                    )
                    if retry_count < MAX_RETRIES:
                        await asyncio.sleep(RETRY_DELAYS[min(retry_count, len(RETRY_DELAYS) - 1)])
                        return await self.update_lead_status(
                            phone=phone,
                            new_status=new_status,
                            lead_id=lead_id,
                            name=name,
                            email=email,
                            retry_count=retry_count + 1,
                        )
                    return False

                else:
                    logger.error(
                        f"TELECRM_PUSH_FAILED | status={response.status_code} | "
                        f"phone={phone} | new_status={new_status} | body={response.text[:300]}"
                    )
                    return False

        except httpx.TimeoutException:
            logger.warning(
                f"TELECRM_PUSH_TIMEOUT | phone={phone} | new_status={new_status} | "
                f"retry={retry_count + 1}/{MAX_RETRIES}"
            )
            if retry_count < MAX_RETRIES:
                await asyncio.sleep(RETRY_DELAYS[min(retry_count, len(RETRY_DELAYS) - 1)])
                return await self.update_lead_status(
                    phone=phone,
                    new_status=new_status,
                    lead_id=lead_id,
                    name=name,
                    email=email,
                    retry_count=retry_count + 1,
                )
            return False

        except Exception as exc:
            logger.error(
                f"TELECRM_PUSH_EXCEPTION | phone={phone} | new_status={new_status} | error={exc}\n"
                + traceback.format_exc()
            )
            return False


# Global singleton
_push_service: Optional[TeleCRMPushService] = None


def get_telecrm_push_service() -> TeleCRMPushService:
    global _push_service
    if _push_service is None:
        _push_service = TeleCRMPushService()
    return _push_service
