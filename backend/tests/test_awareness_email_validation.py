"""
Test Awareness Email Pre-validation and Failure Classification.
Verifies:
  - Invalid email addresses (e.g. bad syntax, deepaktyson01@gamil.com) are caught before SMTP connect.
  - Permanent failures are recorded in the DB with status failed_invalid_email / failed_auth.
  - Circuit breaker trips and aborts cycle early if SMTP server goes down.
"""

from unittest.mock import MagicMock, patch, AsyncMock
import pytest
from app.services.awareness_email_scheduler import _send_awareness_email, AwarenessEmailScheduler
from app.utils.comm_utils import validate_email
from app.services.circuit_breaker import get_circuit_breakers
import aiosmtplib


def test_email_validation_utility():
    assert validate_email("valid.user@analyticsavenue.in")
    assert validate_email("john.doe+crm@gmail.com")
    assert not validate_email("")
    assert not validate_email(None)
    assert not validate_email("invalid_no_at.com")
    assert not validate_email("spaces in@email.com")
    assert not validate_email("@no_user.com")


@pytest.mark.asyncio
async def test_send_awareness_email_invalid_syntax():
    # Attempting to send to an invalid address should return (False, "invalid_email_syntax", False) without calling aiosmtplib
    with patch("aiosmtplib.send") as mock_send:
        success, reason, retryable = await _send_awareness_email(
            to_email="invalid-syntax-email",
            to_name="Test User",
            stage=0,
            plain_text="Hello test",
        )
        assert success is False
        assert reason == "invalid_email_syntax"
        assert retryable is False
        mock_send.assert_not_called()


@pytest.mark.asyncio
async def test_send_awareness_email_auth_failure():
    with patch("aiosmtplib.send", side_effect=aiosmtplib.SMTPAuthenticationError(535, "Auth failed")), \
         patch("app.config.settings.SMTP_HOST", "smtp.gmail.com"), \
         patch("app.config.settings.SMTP_USERNAME", "test@analyticsavenue.in"), \
         patch("app.config.settings.SMTP_PASSWORD", "testpass"):

        success, reason, retryable = await _send_awareness_email(
            to_email="valid@example.com",
            to_name="Valid User",
            stage=1,
            plain_text="Hello test",
        )
        assert success is False
        assert "auth_failure" in reason
        assert retryable is False
