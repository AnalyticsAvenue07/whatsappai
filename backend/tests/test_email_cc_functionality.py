"""
Comprehensive Test Suite for Email CC Functionality.

Verifies:
  1. Default CC resolution to the 5 consultant emails:
     - madhu.consultant@analyticsavenue.in
     - vetri.consultant@analyticsavenue.in
     - subramanidatascientist@gmail.com
     - suba.consultant@analyticsavenue.in
     - Lavanya.consultant@analyticsavenue.in
  2. Removal/absence of dataconsiltants@analyticsavenue.in.
  3. Automatic duplicate suppression when primary recipient matches any consultant email.
  4. Handling of RFC-formatted display names in to_email and cc_email.
  5. Handling of multiple comma/semicolon-separated CC recipients.
  6. Resilient filtering of invalid email syntax.
  7. EmailService._build_mime attaches proper 'Cc' header with all 5 consultants.
  8. EmailService._build_reply_mime attaches proper 'Cc' header with all 5 consultants.
  9. aiosmtplib.smtp.extract_recipients extracts both primary and all 5 CC recipients.
  10. EmailService.send_welcome_email sends to all CC recipients via SMTP.
  11. EmailService.send_conversational_reply sends to all CC recipients via SMTP.
  12. _send_awareness_email includes all CC recipients in MIME and aiosmtplib.send.
  13. Support for custom cc_email override and explicit disable (empty string/list).
"""

from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from app.config import settings
from app.services.email_service import EmailService
from app.services.awareness_email_scheduler import _send_awareness_email
from app.utils.comm_utils import get_cc_recipients, validate_email
import aiosmtplib

EXPECTED_CONSULTANTS = [
    "madhu.consultant@analyticsavenue.in",
    "vetri.consultant@analyticsavenue.in",
    "subramanidatascientist@gmail.com",
    "suba.consultant@analyticsavenue.in",
    "Lavanya.consultant@analyticsavenue.in",
]


# ── 1. get_cc_recipients utility tests ─────────────────────────────────────────

def test_default_cc_recipients():
    """Default CC should resolve to the 5 designated consultant emails and NOT dataconsiltants@analyticsavenue.in."""
    cc_list = get_cc_recipients(to_email="lead@example.com")
    assert cc_list == EXPECTED_CONSULTANTS
    assert "dataconsiltants@analyticsavenue.in" not in cc_list
    assert len(cc_list) == 5


def test_cc_recipients_excludes_to_email_exact():
    """If primary recipient matches one of the consultants, it must be excluded to avoid duplicate delivery."""
    cc_list = get_cc_recipients(to_email="madhu.consultant@analyticsavenue.in")
    assert "madhu.consultant@analyticsavenue.in" not in cc_list
    assert len(cc_list) == 4
    for other in EXPECTED_CONSULTANTS[1:]:
        assert other in cc_list


def test_cc_recipients_excludes_to_email_case_insensitive_and_formatted():
    """Handles RFC formatted recipient strings like 'Subramani <subramanidatascientist@gmail.com>'."""
    cc_list = get_cc_recipients(to_email="Subramani Scientist <SUBRAMANIDATASCIENTIST@gmail.com>")
    assert "subramanidatascientist@gmail.com" not in [c.lower() for c in cc_list]
    assert len(cc_list) == 4


def test_cc_recipients_with_custom_override():
    """Allows caller to override CC recipients."""
    cc_list = get_cc_recipients(
        to_email="lead@example.com",
        cc_override="custom@analyticsavenue.in",
    )
    assert cc_list == ["custom@analyticsavenue.in"]


def test_cc_recipients_multiple_separated():
    """Handles multiple CC addresses separated by commas or semicolons."""
    cc_list = get_cc_recipients(
        to_email="lead@example.com",
        cc_override="madhu.consultant@analyticsavenue.in, vetri.consultant@analyticsavenue.in; suba.consultant@analyticsavenue.in",
    )
    assert cc_list == [
        "madhu.consultant@analyticsavenue.in",
        "vetri.consultant@analyticsavenue.in",
        "suba.consultant@analyticsavenue.in",
    ]


def test_cc_recipients_filters_invalid_and_duplicates():
    """Skips invalid email syntax and deduplicates."""
    cc_list = get_cc_recipients(
        to_email="lead@example.com",
        cc_override=[
            "madhu.consultant@analyticsavenue.in",
            "invalid-email-address",
            "MADHU.CONSULTANT@analyticsavenue.in",  # Duplicate case-insensitive
            "Lavanya.consultant@analyticsavenue.in",
        ],
    )
    assert cc_list == [
        "madhu.consultant@analyticsavenue.in",
        "Lavanya.consultant@analyticsavenue.in",
    ]


def test_cc_recipients_explicit_disable():
    """Passing empty string or empty list explicitly disables CC."""
    assert get_cc_recipients(to_email="lead@example.com", cc_override="") == []
    assert get_cc_recipients(to_email="lead@example.com", cc_override=[]) == []


# ── 2. EmailService MIME generation tests ─────────────────────────────────────

def test_build_mime_includes_all_five_consultants():
    """_build_mime must set the 'Cc' header to all 5 consultants by default."""
    svc = EmailService()
    msg = svc._build_mime(
        to_email="candidate@example.com",
        to_name="Candidate",
        subject="Welcome to Analytics Avenue",
        plain_text="Hello candidate",
        html="<p>Hello candidate</p>",
    )
    assert msg["To"] == "Candidate <candidate@example.com>"
    assert "dataconsiltants@analyticsavenue.in" not in (msg["Cc"] or "")

    for email_addr in EXPECTED_CONSULTANTS:
        assert email_addr in msg["Cc"]

    # Verify aiosmtplib extracts all recipients (1 To + 5 Cc = 6 recipients)
    recipients = aiosmtplib.smtp.extract_recipients(msg)
    assert "candidate@example.com" in recipients
    for email_addr in EXPECTED_CONSULTANTS:
        assert email_addr in recipients
    assert "dataconsiltants@analyticsavenue.in" not in recipients
    assert len(recipients) == 6


def test_build_reply_mime_includes_all_five_consultants():
    """_build_reply_mime must set the 'Cc' header to all 5 consultants by default."""
    svc = EmailService()
    msg = svc._build_reply_mime(
        to_email="candidate@example.com",
        to_name="Candidate",
        subject="Re: Course details",
        plain_text="Here are details",
        html="<p>Here are details</p>",
        thread_id="test_thread_123",
    )
    assert msg["To"] == "Candidate <candidate@example.com>"
    assert "dataconsiltants@analyticsavenue.in" not in (msg["Cc"] or "")

    for email_addr in EXPECTED_CONSULTANTS:
        assert email_addr in msg["Cc"]

    recipients = aiosmtplib.smtp.extract_recipients(msg)
    assert "candidate@example.com" in recipients
    for email_addr in EXPECTED_CONSULTANTS:
        assert email_addr in recipients
    assert len(recipients) == 6


def test_build_mime_suppresses_self_cc_for_consultant():
    """When to_email is one of the consultants, that consultant is excluded from Cc header."""
    svc = EmailService()
    msg = svc._build_mime(
        to_email="suba.consultant@analyticsavenue.in",
        to_name="Suba",
        subject="Internal Notification",
        plain_text="Internal update",
        html="<p>Internal update</p>",
    )
    assert "suba.consultant@analyticsavenue.in" not in msg["Cc"]
    recipients = aiosmtplib.smtp.extract_recipients(msg)
    assert "suba.consultant@analyticsavenue.in" in recipients
    assert len(recipients) == 5  # 1 To (Suba) + 4 other consultants in CC


# ── 3. End-to-end send operations with CC verification ────────────────────────

@pytest.mark.asyncio
async def test_send_welcome_email_transmits_to_all_consultants():
    """send_welcome_email should construct MIME with all 5 consultants and pass it to _smtp_send."""
    svc = EmailService()

    with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True), \
         patch.object(settings, "SMTP_HOST", "smtp.gmail.com"), \
         patch.object(settings, "SMTP_USERNAME", "test@analyticsavenue.in"), \
         patch.object(settings, "SMTP_PASSWORD", "testpass"), \
         patch.object(svc, "_smtp_send", new_callable=AsyncMock) as mock_smtp_send:

        svc._smtp_configured = True
        success = await svc.send_welcome_email(
            name="Rohit Verma",
            email="rohit.verma@example.com",
            source="Website",
        )

        assert success is True
        mock_smtp_send.assert_called_once()
        sent_msg = mock_smtp_send.call_args[0][0]

        assert sent_msg["To"] == "Rohit Verma <rohit.verma@example.com>"
        assert "dataconsiltants@analyticsavenue.in" not in (sent_msg["Cc"] or "")

        for email_addr in EXPECTED_CONSULTANTS:
            assert email_addr in sent_msg["Cc"]

        recipients = aiosmtplib.smtp.extract_recipients(sent_msg)
        assert "rohit.verma@example.com" in recipients
        for email_addr in EXPECTED_CONSULTANTS:
            assert email_addr in recipients
        assert "dataconsiltants@analyticsavenue.in" not in recipients
        assert len(recipients) == 6


@pytest.mark.asyncio
async def test_send_conversational_reply_transmits_to_all_consultants():
    """send_conversational_reply should construct threaded MIME with all 5 consultants and pass it to _smtp_send."""
    svc = EmailService()

    with patch.object(settings, "SMTP_HOST", "smtp.gmail.com"), \
         patch.object(settings, "SMTP_USERNAME", "test@analyticsavenue.in"), \
         patch.object(settings, "SMTP_PASSWORD", "testpass"), \
         patch.object(svc, "_smtp_send", new_callable=AsyncMock) as mock_smtp_send:

        svc._smtp_configured = True
        success = await svc.send_conversational_reply(
            to_email="anita@example.com",
            to_name="Anita Sharma",
            subject="Re: Fee details enquiry",
            plain_text="Here are the fee details",
            html="<p>Here are the fee details</p>",
            thread_id="thread_456",
        )

        assert success is True
        mock_smtp_send.assert_called_once()
        sent_msg = mock_smtp_send.call_args[0][0]

        assert sent_msg["To"] == "Anita Sharma <anita@example.com>"
        assert "dataconsiltants@analyticsavenue.in" not in (sent_msg["Cc"] or "")

        for email_addr in EXPECTED_CONSULTANTS:
            assert email_addr in sent_msg["Cc"]

        recipients = aiosmtplib.smtp.extract_recipients(sent_msg)
        assert "anita@example.com" in recipients
        for email_addr in EXPECTED_CONSULTANTS:
            assert email_addr in recipients
        assert "dataconsiltants@analyticsavenue.in" not in recipients
        assert len(recipients) == 6


@pytest.mark.asyncio
async def test_send_awareness_email_transmits_to_all_consultants():
    """_send_awareness_email should set Cc header and include all 5 consultants in aiosmtplib.send."""
    with patch.object(settings, "SMTP_HOST", "smtp.gmail.com"), \
         patch.object(settings, "SMTP_USERNAME", "test@analyticsavenue.in"), \
         patch.object(settings, "SMTP_PASSWORD", "testpass"), \
         patch("aiosmtplib.send", new_callable=AsyncMock) as mock_aiosmtplib_send:

        success, reason, retryable = await _send_awareness_email(
            to_email="priya@example.com",
            to_name="Priya Patel",
            stage=1,
            plain_text="Follow-up regarding your curriculum enquiry",
        )

        assert success is True
        assert reason is None
        mock_aiosmtplib_send.assert_called_once()
        sent_msg = mock_aiosmtplib_send.call_args[0][0]

        assert sent_msg["To"] == "Priya Patel <priya@example.com>"
        assert "dataconsiltants@analyticsavenue.in" not in (sent_msg["Cc"] or "")

        for email_addr in EXPECTED_CONSULTANTS:
            assert email_addr in sent_msg["Cc"]

        recipients = aiosmtplib.smtp.extract_recipients(sent_msg)
        assert "priya@example.com" in recipients
        for email_addr in EXPECTED_CONSULTANTS:
            assert email_addr in recipients
        assert "dataconsiltants@analyticsavenue.in" not in recipients
        assert len(recipients) == 6
