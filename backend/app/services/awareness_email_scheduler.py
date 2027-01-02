"""
awareness_email_scheduler.py — Awareness-Stage Email Nurturing Scheduler

Sends a 5-stage email follow-up sequence to new leads:

  Stage 0 — First Awareness        (Day 0, immediate / next 9 AM IST if outside window)
  Stage 1 — AW Follow up 1         (Day 1,  9:00 AM – 9:00 PM IST window)
  Stage 2 — AW Follow up 2         (Day 3,  9:00 AM – 9:00 PM IST window)
  Stage 3 — AW Follow up 3         (Day 5,  9:00 AM – 9:00 PM IST window)
  Stage 4 — AW Follow up 4 (Final) (Day 9,  9:00 AM – 9:00 PM IST window)

Behaviour:
  • Scans `lead_email_followups` every AWARENESS_CHECK_INTERVAL_SECONDS (default 900 s)
    for rows with status='pending' AND scheduled_at <= now (UTC).
  • Respects the IST send window (9 AM – 9 PM) — if the scheduler fires while IST
    is outside the window, pending-but-due rows are NOT sent; they wait until the
    next cycle that falls inside the window.
  • On Stage 4 sent: marks lead status 'Closed – No Response'.
  • Idempotent — a container restart never re-sends rows already marked 'sent'.
  • Uses DB-level job locks (JobLock table) to prevent concurrent double-sends.
  • Templates are loaded from templates/email/awareness/ with {{lead_name}} and
    {{send_date}} substitution.

Architecture mirrors CampaignScheduler for consistency.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
import traceback
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import List, Optional, Tuple, Union

import aiosmtplib

from sqlalchemy import or_

from app import crud, models
from app.config import settings
from app.services.awareness_eligibility import awareness_ineligibility_reason
from app.database import SessionLocal
from app.services.circuit_breaker import get_circuit_breakers
from app.utils.comm_utils import normalize_name, validate_email, get_cc_recipients

logger = logging.getLogger(__name__)

# Concurrency gate: max 2 concurrent outbound SMTP connections to prevent burst disconnects
_SMTP_SEMAPHORE = asyncio.Semaphore(2)

# ── IST offset ────────────────────────────────────────────────────────────────
_IST_OFFSET = timedelta(hours=5, minutes=30)

# ── Template file map ─────────────────────────────────────────────────────────
_TEMPLATES_ROOT = Path(__file__).resolve().parent.parent.parent / "templates" / "email" / "awareness"

_STAGE_TEMPLATE_FILES = {
    0: "stage0_first_awareness.txt",
    1: "stage1_aw_followup1.txt",
    2: "stage2_aw_followup2.txt",
    3: "stage3_aw_followup3.txt",
    4: "stage4_aw_final_closure.txt",
}

_STAGE_SUBJECTS = {
    0: "Thank You for Your Interest in Analytics Avenue – Data Engineering + GenAI Program",
    1: "Analytics Avenue - Personal Follow-up",
    2: "Analytics Avenue - Follow-up",
    3: "Analytics Avenue - Awareness 3",
    4: "Analytics Avenue - Awareness Final Follow-up",
}

# Stage 4 is the final closure stage
_FINAL_STAGE = 4


def _now_ist() -> datetime:
    """Return current datetime in IST (UTC+5:30), timezone-aware."""
    return datetime.now(tz=timezone.utc) + _IST_OFFSET


def _is_in_send_window() -> bool:
    """
    Return True if the current IST time is within the send window
    (AWARENESS_SEND_WINDOW_START_HOUR ≤ hour < AWARENESS_SEND_WINDOW_END_HOUR).
    """
    ist_now = _now_ist()
    start = settings.AWARENESS_SEND_WINDOW_START_HOUR   # default 9
    end   = settings.AWARENESS_SEND_WINDOW_END_HOUR     # default 21
    return start <= ist_now.hour < end


def _load_template_text(stage: int, lead_name: str, send_date: str) -> str:
    """
    Load the plain-text template for the given stage, substitute placeholders,
    resolve slogans, and clean the text.
    """
    from app.services.email_renderer import parse_plain_text
    filename = _STAGE_TEMPLATE_FILES.get(stage)
    if filename:
        path = _TEMPLATES_ROOT / filename
        try:
            raw = path.read_text(encoding="utf-8")
            return parse_plain_text(raw, lead_name, send_date, stage=stage)
        except OSError as exc:
            logger.warning(
                f"AWARENESS_TEMPLATE_LOAD_ERROR | stage={stage} | file={path} | error={exc} | "
                "using inline fallback"
            )

    return (
        f"Dear {lead_name},\n\n"
        "Thank you for your interest in Analytics Avenue.\n\n"
        "Please contact us at support@analyticsavenue.in or +91 75502 79838 for details.\n\n"
        "Warm Regards,\n\nAnalytics Avenue Team\nEmpowering Careers with Data, AI & Innovation"
    )


def _build_awareness_html(plain_text: str, lead_name: str) -> str:
    """
    Convert the parsed plain-text into structured, mobile-friendly HTML.
    Loads templates/email/awareness/awareness_email_layout.html and replaces placeholders.
    """
    from app.services.email_renderer import _build_paragraphs_html, build_html_layout
    body_html = _build_paragraphs_html(plain_text, lead_name)
    
    # Extract the first sentence / headline for preheader
    first_sentence = ""
    paragraphs = [p.strip() for p in plain_text.split('\n\n') if p.strip()]
    for p in paragraphs:
        if not p.startswith("Dear ") and "dated on:" not in p.lower():
            first_sentence = p[:120].replace('\n', ' ')
            break

    return build_html_layout(body_html, lead_name, preheader=first_sentence)



async def _send_awareness_email(
    to_email: str,
    to_name: str,
    stage: int,
    plain_text: str,
    html_content: Optional[str] = None,
    custom_subject: Optional[str] = None,
    correlation_id: Optional[str] = None,
    cc_email: Optional[Union[str, List[str]]] = None,
    lead_id: Optional[int] = None,
) -> Tuple[bool, Optional[str], bool]:
    """
    Send a single awareness email via SMTP with circuit breaker, pre-validation,
    bounded backoff with jitter, and error classification.
    
    Returns:
        (success: bool, failure_reason: Optional[str], is_retryable: bool)
    """
    if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
        return False, "outbound_automation_disabled", False

    if lead_id is not None:
        from app.services.consent_service import evaluate_lead_consent
        consent_res = evaluate_lead_consent(None, None, "email", lead_id=lead_id)
        if not consent_res.allowed:
            logger.info(
                f"AWARENESS_SEND_SUPPRESSED | stage={stage} | lead_id={lead_id} | reason={consent_res.reason}"
            )
            return False, f"consent_suppressed:{consent_res.reason}", False

    # 1. Pre-validation
    if not validate_email(to_email):
        logger.warning(
            f"AWARENESS_SEND_INVALID_EMAIL | stage={stage} | to={to_email} | reason=invalid_email_syntax"
        )
        return False, "invalid_email_syntax", False

    # 2. Configuration guard
    if not (settings.SMTP_HOST and settings.SMTP_USERNAME and settings.SMTP_PASSWORD):
        logger.warning(
            f"AWARENESS_EMAIL_SKIPPED | reason=smtp_not_configured | stage={stage} | to={to_email}"
        )
        return False, "smtp_not_configured", True

    # 3. Circuit breaker fast-fail
    cb = get_circuit_breakers().smtp
    if cb.is_open():
        logger.warning(
            f"AWARENESS_SEND_CIRCUIT_OPEN | stage={stage} | to={to_email} | "
            f"host={settings.SMTP_HOST} | cooldown={round(cb.recovery_timeout, 1)}s"
        )
        return False, "circuit_breaker_open", True

    subject  = custom_subject or _STAGE_SUBJECTS.get(stage, "Analytics Avenue – Follow-up")
    html     = html_content if html_content else _build_awareness_html(plain_text, to_name)

    import email.utils
    from_addr = (
        email.utils.formataddr((settings.SMTP_FROM_NAME, settings.SMTP_FROM_EMAIL))
        if settings.SMTP_FROM_NAME
        else settings.SMTP_FROM_EMAIL
    )
    to_addr = email.utils.formataddr((to_name.strip(), to_email)) if to_name and to_name.strip() else to_email
    cc_recipients = get_cc_recipients(to_email=to_email, cc_override=cc_email)

    async with _SMTP_SEMAPHORE:
        for attempt in range(1, 4):
            try:
                msg = MIMEMultipart("alternative")
                msg["Subject"] = subject
                msg["From"]    = from_addr
                msg["To"]      = to_addr
                if cc_recipients:
                    msg["Cc"]  = ", ".join(cc_recipients)
                msg["List-Unsubscribe"] = "<mailto:supportteam@analyticsavenue.in?subject=Unsubscribe>"
                msg["X-Entity-Ref-ID"]  = f"analytics-avenue-awareness-stage{stage}"

                msg.attach(MIMEText(plain_text, "plain", "utf-8"))
                msg.attach(MIMEText(html,       "html",  "utf-8"))

                use_starttls = bool(settings.SMTP_TLS)
                use_tls = not use_starttls if settings.SMTP_PORT == 465 else False

                await aiosmtplib.send(
                    msg,
                    hostname=settings.SMTP_HOST,
                    port=settings.SMTP_PORT,
                    username=settings.SMTP_USERNAME,
                    password=settings.SMTP_PASSWORD,
                    start_tls=use_starttls,
                    use_tls=use_tls,
                    timeout=25.0,
                )

                cb.record_success()
                cc_log = f" | cc={msg['Cc']}" if msg.get("Cc") else ""
                logger.info(
                    f"AWARENESS_EMAIL_SENT | stage={stage} | to={to_email}{cc_log} | "
                    f"subject={subject!r} | attempt={attempt} | correlation_id={correlation_id or 'none'}"
                )
                return True, None, False

            except aiosmtplib.SMTPAuthenticationError as exc:
                logger.error(
                    f"AWARENESS_EMAIL_AUTH_FAILED | stage={stage} | to={to_email} | code={exc.code} | error={exc.message}"
                )
                return False, f"auth_failure_{exc.code}", False

            except (aiosmtplib.SMTPRecipientRefused, aiosmtplib.SMTPRecipientsRefused, aiosmtplib.SMTPSenderRefused) as exc:
                code = getattr(exc, "code", 555)
                logger.error(
                    f"AWARENESS_EMAIL_RECIPIENT_OR_SENDER_REFUSED | stage={stage} | to={to_email} | code={code} | error={exc}"
                )
                return False, f"recipient_refused_{code}", False

            except aiosmtplib.SMTPResponseException as exc:
                if exc.code in (501, 502, 503, 504, 535, 550, 551, 552, 553, 554, 555):
                    logger.error(
                        f"AWARENESS_EMAIL_PERMANENT_REJECT | stage={stage} | to={to_email} | code={exc.code} | error={exc.message}"
                    )
                    return False, f"permanent_reject_{exc.code}", False

                cb.record_failure(f"SMTPResponseException_{exc.code}: {exc.message}")
                if attempt < 3:
                    delay = min(60.0, 5.0 * (2 ** (attempt - 1)) + random.uniform(0.5, 2.0))
                    logger.warning(
                        f"AWARENESS_EMAIL_RETRY | stage={stage} | to={to_email} | "
                        f"attempt={attempt}/3 | retrying_in={round(delay, 2)}s | code={exc.code}"
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.error(
                        f"AWARENESS_EMAIL_FAILED | stage={stage} | to={to_email} | attempts_exhausted=3 | code={exc.code}"
                    )
                    return False, f"smtp_transient_{exc.code}", True

            except Exception as exc:
                err_cls = type(exc).__name__
                err_text = str(exc)
                smtp_timeout_cls = getattr(aiosmtplib, "SMTPTimeoutError", TimeoutError)
                is_uncertain_timeout = (
                    isinstance(exc, (asyncio.TimeoutError, TimeoutError, smtp_timeout_cls))
                    or "timeout" in err_cls.lower()
                    or "timed out" in err_text.lower()
                )
                cb.record_failure(f"{err_cls}: {exc}")
                if is_uncertain_timeout:
                    logger.error(
                        f"AWARENESS_EMAIL_UNCERTAIN_TIMEOUT | stage={stage} | to={to_email} | "
                        f"attempt={attempt} | error_type={err_cls} | action=halt_no_auto_resend"
                    )
                    return False, f"uncertain_timeout:{err_cls}:{err_text[:180]}", False
                if attempt < 3:
                    delay = min(60.0, 5.0 * (2 ** (attempt - 1)) + random.uniform(0.5, 2.0))
                    logger.warning(
                        f"AWARENESS_EMAIL_RETRY | stage={stage} | to={to_email} | "
                        f"attempt={attempt}/3 | retrying_in={round(delay, 2)}s | error_type={err_cls}"
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.error(
                        f"AWARENESS_EMAIL_FAILED | stage={stage} | to={to_email} | attempts_exhausted=3 | "
                        f"error_type={err_cls} | error={exc}\n" + traceback.format_exc()
                    )
                    return False, f"connection_error_{err_cls}", True

    return False, "attempts_exhausted", True


# ─────────────────────────────────────────────────────────────────────────────
# Awareness Email Scheduler
# ─────────────────────────────────────────────────────────────────────────────

class AwarenessEmailScheduler:
    """
    Awareness-stage email nurturing scheduler.

    Runs every AWARENESS_CHECK_INTERVAL_SECONDS and dispatches pending
    follow-up emails that are inside the IST send window.

    Methods:
      start() → start the background asyncio loop
      stop()  → gracefully stop the loop
    """

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self._ineligible_lead_cache: dict[int, float] = {}
        self._ineligible_cache_ttl_seconds: float = float(
            os.getenv("AWARENESS_INELIGIBLE_CACHE_TTL_SECONDS", "3600")
        )
        self._stats = {
            "running": False,
            "last_check": None,
            "total_sent": 0,
            "total_skipped_window": 0,
            "errors": [],
        }

    def invalidate_ineligible_cache(self, lead_id: Optional[int] = None) -> None:
        """Clear cached ineligible lead ID(s) when consent or status changes."""
        if lead_id is None:
            self._ineligible_lead_cache.clear()
        else:
            self._ineligible_lead_cache.pop(lead_id, None)

    def _active_skip_ids(self) -> set[int]:
        now_m = time.monotonic()
        expired = [k for k, exp in self._ineligible_lead_cache.items() if exp <= now_m]
        for k in expired:
            self._ineligible_lead_cache.pop(k, None)
        return set(self._ineligible_lead_cache.keys())

    def _record_skipped_ids(self, skipped_ids: list[int]) -> None:
        if not skipped_ids:
            return
        exp = time.monotonic() + self._ineligible_cache_ttl_seconds
        for lid in skipped_ids:
            self._ineligible_lead_cache[lid] = exp
        # Bound memory deterministically
        if len(self._ineligible_lead_cache) > 5000:
            oldest = sorted(self._ineligible_lead_cache.items(), key=lambda kv: kv[1])[:1000]
            for k, _ in oldest:
                self._ineligible_lead_cache.pop(k, None)

    async def start(self) -> None:
        """Start the background awareness email loop."""
        if self._task is not None and not self._task.done():
            logger.warning("AWARENESS_SCHEDULER_ALREADY_RUNNING | skipping start()")
            return

        logger.info(
            f"AWARENESS_SCHEDULER_STARTING | "
            f"check_interval={settings.AWARENESS_CHECK_INTERVAL_SECONDS}s | "
            f"send_window={settings.AWARENESS_SEND_WINDOW_START_HOUR}:00–"
            f"{settings.AWARENESS_SEND_WINDOW_END_HOUR}:00 IST"
        )
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop())
        self._stats["running"] = True
        logger.info("AWARENESS_SCHEDULER_STARTED ✅")

    async def stop(self) -> None:
        """Gracefully stop the awareness email loop."""
        if self._task is None or self._task.done():
            logger.warning("AWARENESS_SCHEDULER_NOT_RUNNING | nothing to stop")
            return

        logger.info("AWARENESS_SCHEDULER_STOPPING...")
        self._stop_event.set()
        try:
            await asyncio.wait_for(self._task, timeout=10.0)
        except asyncio.TimeoutError:
            self._task.cancel()
        self._stats["running"] = False
        logger.info("AWARENESS_SCHEDULER_STOPPED ✅")

    async def _loop(self) -> None:
        """Main loop — runs every AWARENESS_CHECK_INTERVAL_SECONDS."""
        startup_delay = float(os.getenv("AWARENESS_STARTUP_DELAY_SECONDS", "15"))
        if startup_delay > 0:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=startup_delay)
                if self._stop_event.is_set():
                    logger.info("AWARENESS_SCHEDULER_LOOP_EXITED")
                    return
            except asyncio.TimeoutError:
                pass

        while not self._stop_event.is_set():
            try:
                await self._run_cycle()
            except Exception:
                logger.error(
                    "AWARENESS_SCHEDULER_CYCLE_ERROR:\n" + traceback.format_exc()
                )
                self._stats["errors"].append({
                    "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                    "error": traceback.format_exc()[:500],
                })

            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=settings.AWARENESS_CHECK_INTERVAL_SECONDS,
                )
            except asyncio.TimeoutError:
                pass  # Normal — proceed to next cycle

        logger.info("AWARENESS_SCHEDULER_LOOP_EXITED")

    async def _run_cycle(self) -> None:
        """
        Single scheduler cycle:
        1. Check IST send window.
        2. Query pending, due follow-ups.
        3. For each: acquire lock → load template → send → mark sent.
        """
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.debug("AWARENESS_CYCLE_SKIPPED | outbound_automation_disabled")
            return

        now_utc = datetime.now(tz=timezone.utc)
        ist_now = now_utc + _IST_OFFSET
        self._stats["last_check"] = now_utc.isoformat()

        if not _is_in_send_window():
            logger.debug(
                f"AWARENESS_CYCLE_OUTSIDE_WINDOW | "
                f"ist_time={ist_now.strftime('%H:%M')} | "
                f"window={settings.AWARENESS_SEND_WINDOW_START_HOUR}:00–"
                f"{settings.AWARENESS_SEND_WINDOW_END_HOUR}:00"
            )
            self._stats["total_skipped_window"] += 1
            return

        skip_ids = self._active_skip_ids()

        def _seed_and_fetch_due() -> Tuple[int, list[int], list[models.LeadEmailFollowup]]:
            db = SessionLocal()
            try:
                # Auto-seed missing sequences for any new/updated live leads with emails,
                # skipping leads already evaluated ineligible within the TTL cache window.
                seeded_cnt, newly_skipped = crud.auto_seed_missing_awareness_sequences_with_skipped(
                    db,
                    window_start_hour=settings.AWARENESS_SEND_WINDOW_START_HOUR,
                    window_end_hour=settings.AWARENESS_SEND_WINDOW_END_HOUR,
                    skip_lead_ids=skip_ids,
                )
                due = crud.get_due_awareness_followups(db)
                return seeded_cnt, newly_skipped, due
            finally:
                db.close()

        seeded_count, newly_skipped, due_rows = await asyncio.to_thread(_seed_and_fetch_due)
        self._record_skipped_ids(newly_skipped)
        if seeded_count > 0:
            logger.info(f"AWARENESS_CYCLE_SEEDED | seeded_leads={seeded_count}")

        if not due_rows:
            logger.debug("AWARENESS_CYCLE | no due follow-ups found")
            return

        logger.info(f"AWARENESS_CYCLE | due_rows={len(due_rows)}")

        sent_count = 0
        for row in due_rows:
            # Circuit breaker check: abort cycle if circuit opens
            if get_circuit_breakers().smtp.is_open():
                logger.warning(
                    f"AWARENESS_CYCLE_ABORTED_CIRCUIT_OPEN | "
                    f"processed={sent_count}/{len(due_rows)} | "
                    f"smtp_circuit_state=OPEN | cooldown={get_circuit_breakers().smtp.recovery_timeout}s"
                )
                break

            try:
                sent = await self._process_followup(row)
                if sent:
                    sent_count += 1
                # Inter-message delay to prevent burst detection
                await asyncio.sleep(random.uniform(0.5, 1.5))
            except Exception:
                logger.error(
                    f"AWARENESS_FOLLOWUP_ERROR | followup_id={row.id} | "
                    f"lead_id={row.lead_id} | stage={row.stage}:\n"
                    + traceback.format_exc()
                )

        if sent_count:
            logger.info(f"AWARENESS_CYCLE_COMPLETE | sent={sent_count}")
            self._stats["total_sent"] += sent_count

    async def _process_followup(self, row: models.LeadEmailFollowup) -> bool:
        """
        Process a single follow-up row.

        Returns True if the email was sent, False if skipped or failed.
        """
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.warning(f"AWARENESS_SKIP | followup_id={row.id} | reason=outbound_automation_disabled")
            return False
        # Re-check status in a fresh DB session (another instance may have sent it)
        db = SessionLocal()
        try:
            fresh = db.query(models.LeadEmailFollowup).filter(
                models.LeadEmailFollowup.id == row.id
            ).first()
            if fresh is None or fresh.status != "pending" or fresh.sent_at is not None:
                logger.debug(
                    f"AWARENESS_SKIP | followup_id={row.id} | "
                    f"reason=status_changed | status={fresh.status if fresh else 'not_found'}"
                )
                return False

            # Fetch the lead and check current eligibility in this fresh session.
            lead = crud.get_lead(db, row.lead_id)
            reason = awareness_ineligibility_reason(lead, db=db)
            replied_row = db.query(models.LeadEmailFollowup.id).filter(
                models.LeadEmailFollowup.lead_id == row.lead_id,
                or_(
                    models.LeadEmailFollowup.replied.is_(True),
                    models.LeadEmailFollowup.replied_at.isnot(None),
                ),
            ).first()

            if replied_row:
                logger.info(
                    "AWARENESS_SKIP | followup_id=%s | lead_id=%s | reason=awareness_reply_recorded",
                    row.id, row.lead_id,
                )
                return False

            if reason is not None:
                logger.info(
                    "AWARENESS_SKIP | followup_id=%s | lead_id=%s | reason=%s",
                    row.id, row.lead_id, reason,
                )
                terminal_opt_out_reasons = {
                    "opted_out",
                    "marketing_opted_out",
                    "email_unsubscribed",
                    "consent_suppressed:email_unsubscribed",
                    "consent_suppressed:global_opt_out",
                    "consent_suppressed:marketing_opt_out",
                    "consent_suppressed:consent_revoked",
                }
                terminal_cancel_reasons = {
                    "historical_import",
                    "duplicate_lead",
                    "linked_to_canonical_lead",
                    "lead_deleted",
                }
                if reason in terminal_opt_out_reasons:
                    fresh.status = "skipped_opted_out"
                    if hasattr(fresh, "error_detail"):
                        fresh.error_detail = f"Suppressed: {reason}"
                    db.commit()
                elif reason in terminal_cancel_reasons:
                    fresh.status = "cancelled"
                    if hasattr(fresh, "error_detail"):
                        fresh.error_detail = f"Suppressed: {reason}"
                    db.commit()
                return False
        finally:
            db.close()

        if lead is None:
            logger.warning(f"AWARENESS_SKIP | followup_id={row.id} | reason=lead_not_found")
            return False

        if not lead.email:
            logger.info(
                f"AWARENESS_SKIP | followup_id={row.id} | lead_id={row.lead_id} | reason=no_email"
            )
            # Mark as skipped_no_email so it won't be polled again
            db = SessionLocal()
            try:
                r = db.query(models.LeadEmailFollowup).filter(
                    models.LeadEmailFollowup.id == row.id
                ).first()
                if r:
                    r.status = "skipped_no_email"
                    db.commit()
            finally:
                db.close()
            return False

        # Defense-in-depth: sequential stage prerequisite guard
        if row.stage > 0:
            db_prereq = SessionLocal()
            try:
                prev_sent = db_prereq.query(models.LeadEmailFollowup).filter(
                    models.LeadEmailFollowup.lead_id == row.lead_id,
                    models.LeadEmailFollowup.stage == row.stage - 1,
                    models.LeadEmailFollowup.sent_at.isnot(None),
                ).first()
                if not prev_sent:
                    logger.info(
                        f"AWARENESS_SKIP_PREREQUISITE | followup_id={row.id} | lead_id={row.lead_id} | "
                        f"stage={row.stage} | reason=previous_stage_{row.stage - 1}_not_sent"
                    )
                    return False
            finally:
                db_prereq.close()

        # Acquire DB-level lock to prevent concurrent sends
        lock_key = f"awareness_{row.id}"
        db = SessionLocal()
        try:
            acquired = crud.acquire_job_lock(db, lock_key, ttl_seconds=300)
        finally:
            db.close()

        if not acquired:
            logger.info(
                f"AWARENESS_SKIP | followup_id={row.id} | reason=lock_not_acquired"
            )
            return False

        try:
            # Final eligibility/reply check immediately before sending.
            db_final = SessionLocal()
            try:
                final_row = db_final.query(models.LeadEmailFollowup).filter(
                    models.LeadEmailFollowup.id == row.id
                ).first()
                final_lead = crud.get_lead(db_final, row.lead_id)
                final_reason = awareness_ineligibility_reason(final_lead, db=db_final)
                final_reply = db_final.query(models.LeadEmailFollowup.id).filter(
                    models.LeadEmailFollowup.lead_id == row.lead_id,
                    or_(
                        models.LeadEmailFollowup.replied.is_(True),
                        models.LeadEmailFollowup.replied_at.isnot(None),
                    ),
                ).first()

                if (
                    final_row is None
                    or final_row.status != "pending"
                    or final_row.sent_at is not None
                ):
                    logger.info(
                        "AWARENESS_SKIP | followup_id=%s | lead_id=%s | reason=status_changed_before_send",
                        row.id, row.lead_id,
                    )
                    return False

                if final_reply:
                    logger.info(
                        "AWARENESS_SKIP | followup_id=%s | lead_id=%s | reason=awareness_reply_recorded_before_send",
                        row.id, row.lead_id,
                    )
                    return False

                if final_reason is not None:
                    logger.info(
                        "AWARENESS_SKIP | followup_id=%s | lead_id=%s | reason=%s_before_send",
                        row.id, row.lead_id, final_reason,
                    )
                    return False

                lead = final_lead
            finally:
                db_final.close()

            if lead is None or not lead.email:
                logger.info(
                    "AWARENESS_SKIP | followup_id=%s | lead_id=%s | reason=lead_or_email_missing_before_send",
                    row.id, row.lead_id,
                )
                return False

            # Build and send the email
            lead_name = normalize_name(lead.name) if lead.name else "Valued Customer"
            ist_now   = datetime.now(tz=timezone.utc) + _IST_OFFSET
            send_date = ist_now.strftime("%d %B %Y")

            from app.services.email_renderer import render_awareness_email
            subject, plain_text, html_content = render_awareness_email(
                stage=row.stage,
                lead_name=lead_name,
                send_date=send_date,
            )

            success, failure_reason, is_retryable = await _send_awareness_email(
                to_email=lead.email,
                to_name=lead_name,
                stage=row.stage,
                plain_text=plain_text,
                html_content=html_content,
                custom_subject=subject,
                correlation_id=f"aw_{row.id}_{row.stage}",
                lead_id=row.lead_id,
            )

            if success:
                is_final = (row.stage == _FINAL_STAGE)
                db = SessionLocal()
                try:
                    crud.mark_awareness_sent(
                        db,
                        followup_id=row.id,
                        sent_at=datetime.now(tz=timezone.utc),
                        is_final_stage=is_final,
                        lead_id=row.lead_id,
                    )
                finally:
                    db.close()

                logger.info(
                    f"AWARENESS_STAGE_SENT | followup_id={row.id} | "
                    f"lead_id={row.lead_id} | stage={row.stage} | "
                    f"template={row.template_name!r} | "
                    f"to={lead.email} | final={is_final}"
                )
                return True
            else:
                if not is_retryable or str(failure_reason or "").startswith("uncertain_timeout"):
                    db = SessionLocal()
                    try:
                        crud.mark_awareness_failed(
                            db,
                            followup_id=row.id,
                            reason=failure_reason or "permanent_failure",
                            is_permanent=True,
                        )
                    finally:
                        db.close()
                    if str(failure_reason or "").startswith("uncertain_timeout"):
                        logger.warning(
                            f"AWARENESS_MARKED_UNCERTAIN_TIMEOUT | followup_id={row.id} | "
                            f"lead_id={row.lead_id} | stage={row.stage} | reason={failure_reason}"
                        )
                    else:
                        logger.warning(
                            f"AWARENESS_MARKED_PERMANENT_FAILED | followup_id={row.id} | "
                            f"lead_id={row.lead_id} | stage={row.stage} | reason={failure_reason}"
                        )
                else:
                    logger.error(
                        f"AWARENESS_SEND_FAILED | followup_id={row.id} | "
                        f"lead_id={row.lead_id} | stage={row.stage} | reason={failure_reason}"
                    )
                return False

        finally:
            # Always release the lock
            db = SessionLocal()
            try:
                crud.release_job_lock(db, lock_key)
            finally:
                db.close()

    def get_stats(self) -> dict:
        """Return scheduler statistics for health/diagnostic endpoints."""
        return {
            **self._stats,
            "check_interval_seconds": settings.AWARENESS_CHECK_INTERVAL_SECONDS,
            "send_window_ist": (
                f"{settings.AWARENESS_SEND_WINDOW_START_HOUR}:00–"
                f"{settings.AWARENESS_SEND_WINDOW_END_HOUR}:00"
            ),
            "current_ist_time": (_now_ist()).strftime("%H:%M"),
            "in_send_window": _is_in_send_window(),
        }


# ─────────────────────────────────────────────────────────────────────────────
# Singleton accessor
# ─────────────────────────────────────────────────────────────────────────────

_awareness_scheduler: Optional[AwarenessEmailScheduler] = None


def get_awareness_scheduler() -> AwarenessEmailScheduler:
    """Return the global AwarenessEmailScheduler singleton."""
    global _awareness_scheduler
    if _awareness_scheduler is None:
        _awareness_scheduler = AwarenessEmailScheduler()
    return _awareness_scheduler
