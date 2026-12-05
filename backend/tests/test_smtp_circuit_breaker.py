"""
Test SMTP Circuit Breaker and Diagnostics.
Verifies:
  - Breaker transition from CLOSED -> OPEN after 3 transient failures
  - Breaker transition from OPEN -> HALF_OPEN after recovery timeout
  - Breaker transition from HALF_OPEN -> CLOSED on consecutive successes
  - Non-transient errors (auth, 400, permanent) do NOT trip breaker
  - Fast-fail behavior when breaker is OPEN
"""

import asyncio
import time
import pytest
from app.services.circuit_breaker import (
    CircuitBreaker,
    BreakerState,
    CircuitBreakerOpenError,
    _is_transient_failure,
    get_circuit_breakers,
)
import aiosmtplib


def test_smtp_circuit_breaker_registry():
    registry = get_circuit_breakers()
    assert hasattr(registry, "smtp")
    assert registry.smtp.name == "smtp_gmail"
    assert registry.smtp.failure_threshold == 3
    status = registry.get_all_status()
    assert "smtp_gmail" in status
    assert status["smtp_gmail"]["state"] in ("CLOSED", "OPEN", "HALF_OPEN")


def test_smtp_transient_error_classification():
    # Transient failures that SHOULD trip breaker
    assert _is_transient_failure(aiosmtplib.SMTPServerDisconnected("Connection lost"))
    assert _is_transient_failure(aiosmtplib.SMTPConnectError("Connection refused"))
    assert _is_transient_failure(aiosmtplib.SMTPTimeoutError("Timeout"))
    assert _is_transient_failure(ConnectionResetError("Reset by peer"))
    assert _is_transient_failure(TimeoutError("Operation timed out"))

    # Non-transient errors that should NOT trip breaker
    assert not _is_transient_failure(aiosmtplib.SMTPAuthenticationError(535, "Authentication failed"))
    assert not _is_transient_failure(aiosmtplib.SMTPRecipientRefused(550, "User unknown", "test@test.com"))
    assert not _is_transient_failure(Exception("Permanent SMTP failure (535): Bad credentials"))
    assert not _is_transient_failure(ValueError("invalid_email address format"))


@pytest.mark.asyncio
async def test_circuit_breaker_lifecycle():
    cb = CircuitBreaker(
        name="test_smtp_breaker",
        failure_threshold=3,
        recovery_timeout_seconds=0.2,
        success_threshold=2,
    )

    assert cb.state == BreakerState.CLOSED
    assert not cb.is_open()

    # Record 2 transient failures — should remain CLOSED
    cb.record_failure("SMTPServerDisconnected: Connection lost")
    cb.record_failure("SMTPServerDisconnected: Connection lost")
    assert cb.state == BreakerState.CLOSED

    # 3rd failure — should transition to OPEN
    cb.record_failure("SMTPServerDisconnected: Connection lost")
    assert cb.state == BreakerState.OPEN
    assert cb.is_open()

    # Fast-fail when OPEN
    async def mock_send():
        return "sent"

    with pytest.raises(CircuitBreakerOpenError):
        await cb.call_async(mock_send)

    # Wait for recovery timeout
    await asyncio.sleep(0.25)
    assert cb.state == BreakerState.HALF_OPEN

    # 1st success in HALF_OPEN — remains HALF_OPEN (needs 2 successes)
    cb.record_success()
    assert cb.state == BreakerState.HALF_OPEN

    # 2nd success in HALF_OPEN — transitions to CLOSED
    cb.record_success()
    assert cb.state == BreakerState.CLOSED
    assert not cb.is_open()
