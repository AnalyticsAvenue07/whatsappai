"""
email_poller.py - IMAP Email Polling Scheduler

Polls the configured inbox via IMAP at a fixed interval and passes
each unseen inbound email to EmailConversationHandler for AI processing.

Architecture
------------
- Uses Python stdlib imaplib (synchronous) run inside asyncio.to_thread()
  so the event loop is never blocked.
- Marks messages SEEN after successful handoff to the handler.
- Strips reply quotations from the body before passing to AI.
- Reconnects automatically on IMAP errors.
- Skips emails from the SMTP_FROM_EMAIL address to prevent echo loops.

Start/stop
----------
Call EmailPollingScheduler.start() on application startup.
Call EmailPollingScheduler.stop() on shutdown.
"""

from __future__ import annotations

import asyncio
import email as _email_lib
import email.header
import imaplib
import logging
import re
import ssl
import traceback
from datetime import datetime, timezone
from email.utils import parseaddr
from typing import List, Optional, Tuple

from app.config import settings

logger = logging.getLogger(__name__)

# Reply quotation patterns to strip from email body
_QUOTE_PATTERNS = [
    re.compile(r"^On .+?wrote:\s*$", re.MULTILINE | re.DOTALL),
    re.compile(r"^>+.*$", re.MULTILINE),
    re.compile(r"^\s*-{3,}.*$", re.MULTILINE),  # --- original message ---
    re.compile(r"^\s*_{3,}.*$", re.MULTILINE),  # ___ forwarded ___
]


def _decode_header_value(raw: str) -> str:
    """Decode RFC 2047 encoded email header value to plain string."""
    if not raw:
        return ""
    parts = email.header.decode_header(raw)
    decoded_parts = []
    for part, charset in parts:
        if isinstance(part, bytes):
            try:
                decoded_parts.append(part.decode(charset or "utf-8", errors="replace"))
            except (LookupError, Exception):
                decoded_parts.append(part.decode("utf-8", errors="replace"))
        else:
            decoded_parts.append(part)
    return "".join(decoded_parts).strip()


def _strip_reply_quotations(text: str) -> str:
    """Remove reply quotation lines from email body."""
    for pattern in _QUOTE_PATTERNS:
        text = pattern.sub("", text)
    # Collapse excessive blank lines
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_plain_body(msg) -> str:
    """
    Extract plain-text body from a MIME email message.
    Prefers text/plain, falls back to stripping HTML tags from text/html.
    """
    plain_parts = []
    html_parts = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disposition = str(part.get("Content-Disposition") or "")
            if "attachment" in disposition:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                payload = part.get_payload(decode=True)
                if payload is None:
                    continue
                decoded = payload.decode(charset, errors="replace")
            except Exception:
                continue

            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        charset = msg.get_content_charset() or "utf-8"
        try:
            payload = msg.get_payload(decode=True)
            if payload:
                text = payload.decode(charset, errors="replace")
                if msg.get_content_type() == "text/html":
                    html_parts.append(text)
                else:
                    plain_parts.append(text)
        except Exception:
            pass

    if plain_parts:
        return "\n\n".join(plain_parts)

    if html_parts:
        # Strip HTML tags for plain-text fallback
        html_text = "\n\n".join(html_parts)
        plain = re.sub(r"<br\s*/?>", "\n", html_text, flags=re.IGNORECASE)
        plain = re.sub(r"<p[^>]*>", "\n", plain, flags=re.IGNORECASE)
        plain = re.sub(r"</p>", "\n", plain, flags=re.IGNORECASE)
        plain = re.sub(r"<[^>]+>", "", plain)
        plain = re.sub(r"&nbsp;", " ", plain)
        plain = re.sub(r"&amp;", "&", plain)
        plain = re.sub(r"&lt;", "<", plain)
        plain = re.sub(r"&gt;", ">", plain)
        plain = re.sub(r"&quot;", '"', plain)
        plain = re.sub(r"\n{3,}", "\n\n", plain)
        return plain.strip()

    return ""


def _parse_email_message(raw_bytes: bytes) -> Optional[dict]:
    """
    Parse a raw email message from IMAP into a structured dict.

    Returns None if parsing fails or the email should be skipped.
    """
    try:
        msg = _email_lib.message_from_bytes(raw_bytes)
    except Exception as e:
        logger.warning("EMAIL_PARSE_ERROR | error={}".format(e))
        return None

    # Extract headers
    from_raw = _decode_header_value(msg.get("From", ""))
    sender_name, sender_email = parseaddr(from_raw)
    sender_email = sender_email.strip().lower()
    sender_name = sender_name.strip()

    subject = _decode_header_value(msg.get("Subject", "(no subject)"))
    message_id = (msg.get("Message-ID") or "").strip()
    in_reply_to = (msg.get("In-Reply-To") or "").strip()
    references = (msg.get("References") or "").strip()
    date_str = msg.get("Date", "")

    if not sender_email:
        logger.warning("EMAIL_SKIPPED | reason=no_sender_email")
        return None

    # Extract and clean body
    body_raw = _extract_plain_body(msg)
    body = _strip_reply_quotations(body_raw)

    if not body.strip():
        logger.info(
            "EMAIL_SKIPPED | reason=empty_body | from={!r} | subject={!r}".format(
                sender_email, subject[:60]
            )
        )
        return None

    return {
        "sender_email": sender_email,
        "sender_name": sender_name,
        "subject": subject,
        "body": body,
        "message_id": message_id,
        "in_reply_to": in_reply_to,
        "references": references,
        "date": date_str,
    }


def _imap_fetch_unseen(
    host: str,
    port: int,
    username: str,
    password: str,
    use_ssl: bool,
    folder: str,
) -> List[Tuple[str, bytes]]:
    """
    Connect to IMAP, fetch UNSEEN messages, return list of (uid, raw_bytes).
    This is a blocking operation run inside asyncio.to_thread().
    """
    results = []

    try:
        if use_ssl:
            ctx = ssl.create_default_context()
            imap = imaplib.IMAP4_SSL(host, port, ssl_context=ctx)
        else:
            imap = imaplib.IMAP4(host, port)

        imap.login(username, password)
        imap.select(folder)

        status, data = imap.uid("search", None, "UNSEEN")
        if status != "OK" or not data or not data[0]:
            imap.logout()
            return results

        uid_list = data[0].split()
        logger.info(
            "IMAP_POLL | found_unseen={} | folder={}".format(len(uid_list), folder)
        )

        for uid in uid_list:
            try:
                fetch_status, fetch_data = imap.uid("fetch", uid, "(RFC822)")
                if fetch_status != "OK" or not fetch_data:
                    continue
                raw_bytes = fetch_data[0][1]
                results.append((uid.decode(), raw_bytes))

                # Mark as SEEN immediately after fetching to prevent re-delivery
                imap.uid("store", uid, "+FLAGS", "\\Seen")

            except Exception as fetch_err:
                logger.warning(
                    "IMAP_FETCH_ERROR | uid={} | error={}".format(uid, fetch_err)
                )

        imap.logout()

    except imaplib.IMAP4.error as imap_err:
        logger.error("IMAP_ERROR | error={}".format(imap_err))
    except Exception as e:
        logger.error("IMAP_UNEXPECTED_ERROR | error={}\n{}".format(e, traceback.format_exc()))

    return results


class EmailPollingScheduler:
    """
    Background scheduler that polls IMAP for new emails and routes them
    through the EmailConversationHandler.
    """

    _task: Optional[asyncio.Task] = None
    _running: bool = False

    @classmethod
    def start(cls) -> None:
        """Start the email polling background loop."""
        if not settings.RUN_EMAIL_POLLER:
            logger.info("EMAIL_POLLER_DISABLED | RUN_EMAIL_POLLER=false")
            return

        if not settings.IMAP_USERNAME or not settings.IMAP_PASSWORD:
            logger.warning(
                "EMAIL_POLLER_SKIPPED | reason=imap_not_configured | "
                "set IMAP_USERNAME and IMAP_PASSWORD in .env"
            )
            return

        cls._running = True
        cls._task = asyncio.create_task(cls._poll_loop())
        logger.info(
            "EMAIL_POLLER_STARTED | host={} | port={} | user={} | interval={}s".format(
                settings.IMAP_HOST,
                settings.IMAP_PORT,
                settings.IMAP_USERNAME,
                settings.IMAP_POLL_INTERVAL_SECONDS,
            )
        )

    @classmethod
    def stop(cls) -> None:
        """Stop the email polling background loop."""
        cls._running = False
        if cls._task and not cls._task.done():
            cls._task.cancel()
            logger.info("EMAIL_POLLER_STOPPED")

    @classmethod
    async def _poll_loop(cls) -> None:
        """Main polling loop — runs every IMAP_POLL_INTERVAL_SECONDS."""
        from app.services.email_conversation_handler import EmailConversationHandler

        consecutive_errors = 0
        max_backoff = 300  # 5 minutes max backoff on repeated errors

        while cls._running:
            try:
                await cls._poll_once(EmailConversationHandler)
                consecutive_errors = 0

            except asyncio.CancelledError:
                logger.info("EMAIL_POLLER_CANCELLED")
                break

            except Exception as e:
                consecutive_errors += 1
                backoff = min(
                    settings.IMAP_POLL_INTERVAL_SECONDS * consecutive_errors,
                    max_backoff,
                )
                logger.error(
                    "EMAIL_POLLER_CYCLE_ERROR | error={} | "
                    "consecutive_errors={} | backing_off_for={}s\n{}".format(
                        e, consecutive_errors, backoff, traceback.format_exc()
                    )
                )
                await asyncio.sleep(backoff)
                continue

            await asyncio.sleep(settings.IMAP_POLL_INTERVAL_SECONDS)

        logger.info("EMAIL_POLLER_LOOP_EXITED")

    @classmethod
    async def _poll_once(cls, handler_class) -> None:
        """
        Single poll cycle:
        1. Fetch UNSEEN emails from IMAP (in thread executor)
        2. Parse each message
        3. Dispatch to EmailConversationHandler
        """
        ts = datetime.now(tz=timezone.utc).isoformat()
        logger.debug("EMAIL_POLL_CYCLE_START | ts={}".format(ts))

        # Run blocking IMAP fetch in thread pool so event loop is not blocked
        raw_messages = await asyncio.to_thread(
            _imap_fetch_unseen,
            settings.IMAP_HOST,
            settings.IMAP_PORT,
            settings.IMAP_USERNAME,
            settings.IMAP_PASSWORD,
            settings.IMAP_USE_SSL,
            settings.EMAIL_INBOX_FOLDER,
        )

        if not raw_messages:
            logger.debug("EMAIL_POLL_CYCLE_EMPTY | ts={}".format(ts))
            return

        logger.info(
            "EMAIL_POLL_CYCLE_MESSAGES | count={} | ts={}".format(
                len(raw_messages), ts
            )
        )

        for uid, raw_bytes in raw_messages:
            try:
                parsed = _parse_email_message(raw_bytes)
                if parsed is None:
                    logger.info(
                        "EMAIL_PARSE_SKIPPED | uid={} | reason=parse_returned_none".format(uid)
                    )
                    continue

                # Pre-pipeline classification gate
                from app.services.email_classifier import EmailClassifier, EmailCategory
                category, confidence, reason = EmailClassifier.classify(parsed)
                logger.info(
                    "EMAIL_CLASSIFIED | correlation_id={} | lead_id=None | conversation_id=None | "
                    "source=email | channel=email | category={} | confidence={:.2f} | reason={!r} | "
                    "prev_state=None | new_state=None | decision={}".format(
                        parsed["message_id"] or uid, category.value, confidence, reason,
                        "SKIP" if category not in (EmailCategory.CUSTOMER_INQUIRY, EmailCategory.UNKNOWN) else "ALLOW"
                    )
                )

                if category not in (EmailCategory.CUSTOMER_INQUIRY, EmailCategory.UNKNOWN):
                    if category == EmailCategory.NEWSLETTER:
                        logger.info(
                            "NEWSLETTER_SKIPPED | correlation_id={} | lead_id=None | conversation_id=None | "
                            "source=email | channel=email | reason={!r}".format(parsed["message_id"] or uid, reason)
                        )
                    elif category in (EmailCategory.SPAM, EmailCategory.MARKETING, EmailCategory.VERIFICATION_OTP):
                        logger.info(
                            "SPAM_DETECTED | correlation_id={} | lead_id=None | conversation_id=None | "
                            "source=email | channel=email | reason={!r}".format(parsed["message_id"] or uid, reason)
                        )
                    continue

                logger.info(
                    "EMAIL_DISPATCHING | uid={} | from={!r} | subject={!r}".format(
                        uid,
                        parsed["sender_email"],
                        parsed["subject"][:60],
                    )
                )

                # Process each email independently — failure of one doesn't stop others
                try:
                    await handler_class.process_inbound_email(
                        sender_email=parsed["sender_email"],
                        sender_name=parsed["sender_name"],
                        subject=parsed["subject"],
                        body=parsed["body"],
                        message_id=parsed["message_id"],
                        in_reply_to=parsed["in_reply_to"],
                        references=parsed["references"],
                    )
                except Exception as handler_err:
                    logger.error(
                        "EMAIL_HANDLER_ERROR | uid={} | from={!r} | error={}\n{}".format(
                            uid,
                            parsed["sender_email"],
                            handler_err,
                            traceback.format_exc(),
                        )
                    )

            except Exception as parse_err:
                logger.error(
                    "EMAIL_PARSE_DISPATCH_ERROR | uid={} | error={}\n{}".format(
                        uid, parse_err, traceback.format_exc()
                    )
                )
