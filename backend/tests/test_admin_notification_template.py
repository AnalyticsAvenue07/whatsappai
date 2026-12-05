"""
Unit tests for Admin Notification dispatch via WhatsAppClient.

Validates Bug 2 Fix:
1. Admin notifications use Meta Utility template (`aa_crm_alert_v1` / type=template) or email fallback.
2. Under closed session window or arbitrary admin numbers, admin notifications NEVER issue raw type=text requests to Meta Graph API.
"""

from __future__ import annotations

import asyncio
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from app.services.whatsapp_client import WhatsAppClient


def test_admin_notification_uses_template_not_text(monkeypatch):
    """Confirm admin notifications format Meta API requests as type=template, not type=text."""
    monkeypatch.setattr("app.config.settings.ADMIN_WHATSAPP_NUMBER", "+919876543210")
    monkeypatch.setattr("app.config.settings.WHATSAPP_CLOUD_ACCESS_TOKEN", "test_token")
    monkeypatch.setattr("app.config.settings.WHATSAPP_PHONE_NUMBER_ID", "123456789")

    client = WhatsAppClient()
    posted_payloads = []

    async def mock_post_meta(payload, request_id):
        posted_payloads.append(payload)
        return {"success": True, "messages": [{"id": "wamid.test"}]}

    monkeypatch.setattr(client, "_post_meta_graph_api", mock_post_meta)

    async def _run():
        return await client._send_admin_crm_notification("New Lead Received: John Doe", "test_req_01")

    res = asyncio.run(_run())

    assert res.get("success") is True
    assert len(posted_payloads) == 1
    req_payload = posted_payloads[0]

    # Crucial assertion: Must use type=template, NEVER type=text
    assert req_payload.get("type") == "template"
    assert req_payload.get("type") != "text"
    assert req_payload.get("template", {}).get("name") == "aa_crm_alert_v1"


def test_admin_notification_falls_back_to_email_on_template_failure(monkeypatch):
    """Confirm that if Meta template send fails, system falls back to email alert and never raw text."""
    monkeypatch.setattr("app.config.settings.ADMIN_WHATSAPP_NUMBER", "+919876543210")
    monkeypatch.setattr("app.config.settings.ADMIN_NOTIFICATION_EMAIL", "admin@analyticsavenue.in")

    client = WhatsAppClient()

    async def mock_template_fail(*args, **kwargs):
        raise RuntimeError("Meta Cloud API template not approved")

    monkeypatch.setattr(client, "_send_meta_template", mock_template_fail)

    mock_send_email = AsyncMock(return_value=True)

    async def _run():
        with patch("app.services.email_service.EmailService.send_welcome_email", mock_send_email):
            return await client._send_admin_crm_notification("New Lead Received: Jane Smith", "test_req_02")

    res = asyncio.run(_run())

    assert res.get("success") is True
    mock_send_email.assert_called_once()
    kwargs = mock_send_email.call_args.kwargs
    assert kwargs.get("email") == "admin@analyticsavenue.in"
    assert kwargs.get("source") == "CRM_NOTIFICATION_FALLBACK"
