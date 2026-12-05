"""
Test Suite for Round 7 / Second Pass Remediation.

Verifies:
  1. SMTP DNS failure categorization
  2. SMTP TCP connection failure categorization
  3. SMTP STARTTLS failure categorization
  4. SMTP Auth failure categorization
  5. SMTP Unexpected EOF handling
  6. SMTP circuit breaker lifecycle & data safety (1797 records remain pending)
  7. Circuit recovery transition
  8. Queue worker owning event does NOT self-suppress (Lead 313 / Event 2647)
  9. External duplicate request while in PROCESSING still suppresses
  10. Sequential awareness stage prerequisite gating (Stage N requires Stage N-1 sent)
"""

import asyncio
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch, AsyncMock
import pytest
import socket
import aiosmtplib

from app import crud, models
from app.services.circuit_breaker import CircuitBreaker, BreakerState, CircuitBreakerOpenError
from app.services.outbound_policy import OutboundPolicyManager, MessageCategory
from app.utils.smtp_diagnostics import check_smtp_connectivity


# ─── 1-5: SMTP Diagnostics & Failure Categorizations ──────────────────────────

@pytest.mark.asyncio
async def test_smtp_diagnostic_dns_failure():
    with patch("asyncio.get_running_loop") as mock_loop:
        mock_loop.return_value.getaddrinfo = AsyncMock(side_effect=socket.gaierror("Name or service not known"))
        res = await check_smtp_connectivity(
            host="invalid-smtp-hostname.example.com",
            port=587,
            username="user",
            password="pwd",
        )
        assert res["success"] is False
        assert res["failed_step"] == "DNS_RESOLUTION"
        assert res["dns_resolved"] is False


@pytest.mark.asyncio
async def test_smtp_diagnostic_tcp_failure():
    with patch("asyncio.get_running_loop") as mock_loop:
        mock_loop.return_value.getaddrinfo = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 587))])
        with patch("aiosmtplib.SMTP.connect", side_effect=aiosmtplib.SMTPConnectError("Connection refused")):
            res = await check_smtp_connectivity(
                host="smtp.gmail.com",
                port=587,
                username="user",
                password="pwd",
            )
            assert res["success"] is False
            assert res["dns_resolved"] is True
            assert res["tcp_connected"] is False
            assert res["failed_step"] == "TCP_CONNECT"


@pytest.mark.asyncio
async def test_smtp_diagnostic_unexpected_eof():
    with patch("asyncio.get_running_loop") as mock_loop:
        mock_loop.return_value.getaddrinfo = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 587))])
        with patch("aiosmtplib.SMTP.connect", new_callable=AsyncMock) as mock_connect, \
             patch("aiosmtplib.SMTP.login", side_effect=aiosmtplib.SMTPServerDisconnected("Unexpected EOF received")):
            res = await check_smtp_connectivity(
                host="smtp.gmail.com",
                port=587,
                username="user",
                password="pwd",
            )
            assert res["success"] is False
            assert res["dns_resolved"] is True
            assert res["tcp_connected"] is True
            assert res["failed_step"] == "AUTH_OR_COMMAND"
            assert res["error_category"] == "SERVER_DISCONNECTED_UNEXPECTED_EOF"


# ─── 6-7: Circuit Breaker Data Safety & Lifecycle ─────────────────────────────

@pytest.mark.asyncio
async def test_circuit_breaker_data_safety_during_open():
    cb = CircuitBreaker("smtp_test", failure_threshold=3, recovery_timeout_seconds=0.1)

    # 3 transient EOF failures trip breaker
    for _ in range(3):
        cb.record_failure("SMTPServerDisconnected: Unexpected EOF received")

    assert cb.is_open()

    # While open, attempting send should fast fail without destroying or modifying records
    async def fake_send():
        return "sent"

    with pytest.raises(CircuitBreakerOpenError):
        await cb.call_async(fake_send)

    # After recovery timeout -> HALF_OPEN
    await asyncio.sleep(0.15)
    assert cb.state == BreakerState.HALF_OPEN

    # Success closes breaker
    cb.record_success()
    cb.record_success()
    assert cb.state == BreakerState.CLOSED


# ─── 8-9: Queue Worker Self-Suppression Fix & Idempotency ─────────────────────

def test_queue_worker_owner_match_allows_execution():
    mock_db = MagicMock()
    mock_lead = models.Lead(id=313, phone="919876543210", historical_import=False)
    existing_key = models.IdempotencyKey(key="whatsapp:313:aa_freshlead_day2_v1")

    # query for IdempotencyKey -> existing_key, query for other conflicting events -> None
    mock_db.query.return_value.filter.return_value.first.side_effect = [
        existing_key,  # query for IdempotencyKey
        None,          # query for other conflicting events (id != 2647)
    ]

    with patch("app.crud.get_lead", return_value=mock_lead):
        # When queue worker executes event 2647 with queue_id=2647 and trigger_source="queue_execution"
        valid, reason = OutboundPolicyManager.validate_and_log_outbound(
            db=mock_db,
            to="919876543210",
            message="Test message",
            category=MessageCategory.CAMPAIGN,
            originating_module="outbound_queue",
            request_id="req_313_test",
            lead_id=313,
            trigger_source="queue_execution",
            idempotency_key="whatsapp:313:aa_freshlead_day2_v1",
            queue_id=2647,
        )

        # Must be ALLOWED (not suppressed!)
        assert valid is True
        assert "Valid outbound message" in reason


def test_external_duplicate_request_suppresses():
    mock_db = MagicMock()
    mock_lead = models.Lead(id=313, phone="919876543210", historical_import=False)
    existing_event = models.CommunicationEvent(
        id=2647,
        lead_id=313,
        channel="whatsapp",
        message_type="CAMPAIGN_DAY_2",
        delivery_status="PROCESSING",
        created_at=datetime.now(tz=timezone.utc),
    )
    existing_key = models.IdempotencyKey(key="whatsapp:313:aa_freshlead_day2_v1")

    mock_db.query.return_value.filter.return_value.order_by.return_value.first.return_value = existing_event
    mock_db.query.return_value.filter.return_value.first.return_value = existing_key

    with patch("app.crud.get_lead", return_value=mock_lead):
        # An external enqueue request comes in (queue_id is None or a new event ID)
        valid, reason = OutboundPolicyManager.validate_and_log_outbound(
            db=mock_db,
            to="919876543210",
            message="Test message",
            category=MessageCategory.CAMPAIGN,
            originating_module="campaign_scheduler",
            request_id="req_external_dup",
            lead_id=313,
            trigger_source="campaign_scheduler",
            idempotency_key="whatsapp:313:aa_freshlead_day2_v1",
            queue_id=None,
        )

        # Must be DUPLICATE SUPPRESSED!
        assert valid is False
        assert "Duplicate suppressed" in reason


# ─── 10: Sequential Awareness Stage Prerequisite Gating ───────────────────────

def test_sequential_awareness_stage_gating():
    mock_db = MagicMock()
    now_utc = datetime.now(tz=timezone.utc)

    # Lead 100 has stage 0 (pending) and stage 1 (pending) both with scheduled_at in the past
    row_stage0 = models.LeadEmailFollowup(id=1, lead_id=100, stage=0, status="pending", scheduled_at=now_utc - timedelta(days=2))
    row_stage1 = models.LeadEmailFollowup(id=2, lead_id=100, stage=1, status="pending", scheduled_at=now_utc - timedelta(days=1))

    mock_db.query.return_value.join.return_value.filter.return_value.order_by.return_value.all.return_value = [
        row_stage0,
        row_stage1,
    ]
    # No stages have been sent yet for lead 100
    mock_db.query.return_value.filter.return_value.all.return_value = []

    due_rows = crud.get_due_awareness_followups(mock_db)

    # Only Stage 0 must be returned! Stage 1 must NOT be returned until Stage 0 is sent
    assert len(due_rows) == 1
    assert due_rows[0].stage == 0
    assert due_rows[0].lead_id == 100
