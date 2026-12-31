"""
Production-grade async Email Service for Analytics Avenue CRM.

Responsibilities
----------------
- Send branded, personalized welcome emails to new leads.
- Load HTML template from templates/email/welcome.html with fallback to
  an inline template if the file is missing (production safety).
- Enforce idempotency (caller is responsible for checking DB flags
  before invoking — this service does not query the DB itself).
- Retry transient SMTP failures up to MAX_RETRIES times with exponential backoff.
- Emit structured log events for observability:
    WELCOME_EMAIL_SENT
    EMAIL_FAILED

Template version: welcome_v2 (Phase 1 / Phase 4 upgrade)

Configuration (via environment / settings)
------------------------------------------
    SMTP_HOST        SMTP server hostname (e.g. smtp.gmail.com)
    SMTP_PORT        Port — 587 for STARTTLS, 465 for SSL
    SMTP_USERNAME    Login username / email address
    SMTP_PASSWORD    App password or SMTP credential
    SMTP_TLS         true → use STARTTLS (default); false → plain
    SMTP_FROM_EMAIL  Envelope sender address
    SMTP_FROM_NAME   Display name for From header (default: Analytics Avenue)

If SMTP_HOST or SMTP_USERNAME is blank the service logs a warning and
returns False — no exception is raised so callers are never blocked.
"""

from __future__ import annotations

import asyncio
import logging
import random
import traceback
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import List, Optional, Union

import aiosmtplib

from app.config import settings
from app.services.circuit_breaker import get_circuit_breakers
from app.utils.comm_utils import (
    mask_email,
    normalize_name,
    validate_email,
    get_source_label,
    get_email_source_line,
    load_template_or_inline,
    get_cc_recipients,
)

logger = logging.getLogger(__name__)

# ── Retry policy ──────────────────────────────────────────────────────────────
MAX_RETRIES: int = 3
RETRY_DELAY_SECONDS: float = 2.0   # doubles each retry (exponential back-off)

class PermanentSMTPError(Exception):
    """Permanent SMTP error (535, 550, 554) that should fail immediately without retries."""
    def __init__(self, code: int, message: str):
        self.code = code
        self.message = str(message)
        super().__init__(f"Permanent SMTP failure ({code}): {self.message}")

# ── Template version tag ───────────────────────────────────────────────────────
TEMPLATE_NAME = "welcome_v2"
MESSAGE_VERSION = "2.0"


# ---------------------------------------------------------------------------
# Plain-text fallback (used when HTML template file cannot be loaded)
# ---------------------------------------------------------------------------

_PLAIN_TEXT_TEMPLATE = """\
Dear {{first_name}},

"Arise, learn, and build the career you deserve."

Thank you for contacting Analytics Avenue. We have successfully received your enquiry, and our team is currently reviewing your profile and requirements.

At Analytics Avenue, we are a team of experienced Data Scientists, Data Engineers, and Business Intelligence professionals from leading MNCs across India. Over the past year, we have guided 1,000+ learners into careers in Data Analytics, Data Engineering, Business Intelligence, and Generative AI — across Finance, Healthcare, Retail, Supply Chain, and more.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

What Happens Next:
  1. Profile Review — Our specialists will evaluate your profile, background, and career aspirations.
  2. Personal Consultation (Within One Business Day) — A dedicated program coordinator will contact you to understand your experience, career objectives, and learning requirements.
  3. Personalized Career Roadmap — Based on your consultation, our experts will recommend a customized learning and career roadmap tailored to your goals.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

What You Will Gain:
  ✓ Hands-on experience by rebuilding real-world industry projects
  ✓ One-month internship with practical exposure
  ✓ One-to-one mentorship from experienced industry professionals
  ✓ Career transition and placement support
  ✓ Training in Data Engineering and Generative AI
  ✓ Portfolio-ready real-time projects

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Contact Information:
  Email   : support@analyticsavenue.in
  Website : analyticsavenue.in
  WhatsApp: +91 75502 79838

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

We look forward to understanding your career aspirations and helping you build a personalized roadmap toward a successful career in Data Engineering and Generative AI.

Best Regards,

Team Analytics Avenue

Transform Skills into Successful Careers.

---
© 2026 Analytics Avenue. All rights reserved.
"""

# ---------------------------------------------------------------------------
# Inline HTML fallback (used when welcome.html file is missing)
# ---------------------------------------------------------------------------

_HTML_FALLBACK = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Analytics Avenue - Enquiry Confirmation</title>
</head>
<body style="margin:0; padding:0; background-color:#F2F5F8; font-family:'Segoe UI', Arial, Helvetica, sans-serif;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#F2F5F8; padding:24px 0;">
<tr>
<td align="center">

<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px; width:100%; background-color:#FFFFFF; border-radius:10px; overflow:hidden; box-shadow:0 2px 10px rgba(20,51,92,0.08);">

<!-- Header -->
<tr>
<td style="background-color:#FFFFFF; padding:28px 32px 20px 32px; text-align:center;">
<img src="https://analyticsavenue.in/assets/img/logo.png" alt="Analytics Avenue" width="220" style="max-width:220px; height:auto; display:inline-block;">
<p style="margin:14px 0 0 0; font-size:14.5px; font-weight:700; color:#1B427B; letter-spacing:0.2px; text-align:center;">Build Your AI Portfolio Like the Top 5% Data Experts</p>
</td>
</tr>

<!-- Accent bar -->
<tr>
<td style="height:4px; background:linear-gradient(90deg, #14335C 0%, #3AB8E0 100%); line-height:4px; font-size:0;">&nbsp;</td>
</tr>

<!-- Greeting -->
<tr>
<td style="padding:32px 32px 8px 32px;">
<p style="margin:0 0 4px 0; font-size:16px; color:#14335C;">Dear <strong>{{first_name}}</strong>,</p>
</td>
</tr>

<!-- Quote -->
<tr>
<td style="padding:8px 32px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#F2F5F8; border-left:4px solid #3AB8E0; border-radius:4px;">
<tr>
<td style="padding:14px 18px;">
<p style="margin:0; font-size:15px; font-style:italic; font-weight:700; color:#14335C;">&ldquo;Arise, learn, and build the career you deserve.&rdquo;</p>
</td>
</tr>
</table>
</td>
</tr>

<!-- Intro -->
<tr>
<td style="padding:20px 32px 0 32px;">
<p style="margin:0 0 16px 0; font-size:15px; line-height:1.6; color:#333333;">
Thank you for contacting <strong>Analytics Avenue</strong>. We have successfully received your enquiry, and our team is currently reviewing your profile and requirements.
</p>
<p style="margin:0 0 8px 0; font-size:15px; line-height:1.6; color:#333333;">
At Analytics Avenue, we are a team of experienced Data Scientists, Data Engineers, and Business Intelligence professionals from leading MNCs across India. Over the past year, we have guided <strong>1,000+ learners</strong> into careers in Data Analytics, Data Engineering, Business Intelligence, and Generative AI &mdash; across Finance, Healthcare, Retail, Supply Chain, and more.
</p>
</td>
</tr>

<!-- What Happens Next -->
<tr>
<td style="padding:24px 32px 0 32px;">
<p style="margin:0 0 14px 0; font-size:17px; font-weight:700; color:#14335C; border-bottom:2px solid #3AB8E0; padding-bottom:6px;">What Happens Next</p>
</td>
</tr>

<tr>
<td style="padding:4px 32px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">
<tr>
<td width="36" valign="top" style="padding:8px 0;">
<table role="presentation" cellpadding="0" cellspacing="0"><tr><td style="width:26px; height:26px; background-color:#14335C; border-radius:50%; text-align:center; color:#FFFFFF; font-size:13px; font-weight:700; line-height:26px;">1</td></tr></table>
</td>
<td valign="top" style="padding:8px 0 8px 10px;">
<p style="margin:0; font-size:14.5px; font-weight:600; color:#14335C;">Profile Review</p>
<p style="margin:2px 0 0 0; font-size:14px; color:#555555; line-height:1.5;">Our specialists will evaluate your profile, background, and career aspirations.</p>
</td>
</tr>
<tr>
<td width="36" valign="top" style="padding:8px 0;">
<table role="presentation" cellpadding="0" cellspacing="0"><tr><td style="width:26px; height:26px; background-color:#14335C; border-radius:50%; text-align:center; color:#FFFFFF; font-size:13px; font-weight:700; line-height:26px;">2</td></tr></table>
</td>
<td valign="top" style="padding:8px 0 8px 10px;">
<p style="margin:0; font-size:14.5px; font-weight:600; color:#14335C;">Personal Consultation (Within One Business Day)</p>
<p style="margin:2px 0 0 0; font-size:14px; color:#555555; line-height:1.5;">A dedicated program coordinator will contact you to understand your experience, career objectives, and learning requirements.</p>
</td>
</tr>
<tr>
<td width="36" valign="top" style="padding:8px 0;">
<table role="presentation" cellpadding="0" cellspacing="0"><tr><td style="width:26px; height:26px; background-color:#14335C; border-radius:50%; text-align:center; color:#FFFFFF; font-size:13px; font-weight:700; line-height:26px;">3</td></tr></table>
</td>
<td valign="top" style="padding:8px 0 8px 10px;">
<p style="margin:0; font-size:14.5px; font-weight:600; color:#14335C;">Personalized Career Roadmap</p>
<p style="margin:2px 0 0 0; font-size:14px; color:#555555; line-height:1.5;">Based on your consultation, our experts will recommend a customized learning and career roadmap tailored to your goals.</p>
</td>
</tr>
</table>
</td>
</tr>

<!-- What You Will Gain -->
<tr>
<td style="padding:24px 32px 0 32px;">
<p style="margin:0 0 14px 0; font-size:17px; font-weight:700; color:#14335C; border-bottom:2px solid #3AB8E0; padding-bottom:6px;">What You Will Gain</p>
</td>
</tr>
<tr>
<td style="padding:4px 32px 8px 32px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">
<tr><td style="padding:5px 0; font-size:14px; color:#333333;"><span style="color:#3AB8E0; font-weight:700;">&#10003;</span>&nbsp; Hands-on experience by rebuilding real-world industry projects</td></tr>
<tr><td style="padding:5px 0; font-size:14px; color:#333333;"><span style="color:#3AB8E0; font-weight:700;">&#10003;</span>&nbsp; One-month internship with practical exposure</td></tr>
<tr><td style="padding:5px 0; font-size:14px; color:#333333;"><span style="color:#3AB8E0; font-weight:700;">&#10003;</span>&nbsp; One-to-one mentorship from experienced industry professionals</td></tr>
<tr><td style="padding:5px 0; font-size:14px; color:#333333;"><span style="color:#3AB8E0; font-weight:700;">&#10003;</span>&nbsp; Career transition and placement support</td></tr>
<tr><td style="padding:5px 0; font-size:14px; color:#333333;"><span style="color:#3AB8E0; font-weight:700;">&#10003;</span>&nbsp; Training in Data Engineering and Generative AI</td></tr>
<tr><td style="padding:5px 0; font-size:14px; color:#333333;"><span style="color:#3AB8E0; font-weight:700;">&#10003;</span>&nbsp; Portfolio-ready real-time projects</td></tr>
</table>
</td>
</tr>

<!-- Contact Info -->
<tr>
<td style="padding:30px 32px 4px 32px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#F2F5F8; border:1.5px solid #3AB8E0; border-radius:6px;">
<tr>
<td style="padding:16px 20px; font-size:13.5px; color:#333333; line-height:1.8;">
<strong style="color:#14335C; text-decoration:underline;">Contact Information</strong><br>
Email: <a href="mailto:support@analyticsavenue.in" style="color:#3AB8E0; text-decoration:none;">support@analyticsavenue.in</a><br>
Website: <a href="https://analyticsavenue.in" style="color:#3AB8E0; text-decoration:none;">analyticsavenue.in</a><br>
WhatsApp: +91 75502 79838
</td>
</tr>
</table>
</td>
</tr>

<!-- Closing -->
<tr>
<td style="padding:22px 32px 0 32px;">
<p style="margin:0; font-size:14.5px; line-height:1.6; color:#333333;">
We look forward to understanding your career aspirations and helping you build a personalized roadmap toward a successful career in Data Engineering and Generative AI.
</p>
<p style="margin:16px 0 0 0; font-size:14.5px; color:#333333;">Best Regards,<br><strong style="color:#14335C;">Team Analytics Avenue</strong></p>
</td>
</tr>

<!-- Footer -->
<tr>
<td style="padding:26px 32px 28px 32px; text-align:center;">
<p style="margin:0; font-size:13px; font-weight:700; color:#14335C; letter-spacing:0.3px;">Transform Skills into Successful Careers.</p>
</td>
</tr>
<tr>
<td style="background-color:#14335C; padding:14px 32px; text-align:center;">
<p style="margin:0; font-size:11.5px; color:#B8C6D9;">&copy; 2026 Analytics Avenue. All rights reserved.</p>
</td>
</tr>

</table>
</td>
</tr>
</table>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Build helpers
# ---------------------------------------------------------------------------

def _build_welcome_email(
    name: Optional[str],
    email: Optional[str],
    source: str = "",
    created_date: str = "",
    lead_id: Optional[int] = None,
) -> tuple[str, str, str]:
    """
    Build the welcome email subject, plain-text body, and HTML body.
    """
    from app.services.email_renderer import render_welcome_email_content
    return render_welcome_email_content(
        lead_name=name,
        email=email,
        source=source,
        created_date=created_date,
        lead_id=lead_id,
    )


def _plain_source_line(source: Optional[str]) -> str:
    """Return a plain-text (no HTML) source intro sentence."""
    label = get_source_label(source)
    lines = {
        "Facebook":     "Thank you for reaching out to us via Facebook.",
        "Google":       "Thank you for finding us through Google.",
        "Google Sheets":"Thank you for connecting with Analytics Avenue.",
        "Website":      "Thank you for visiting our website and getting in touch.",
        "WhatsApp":     "Thank you for messaging us on WhatsApp.",
        "Manual Entry": "Thank you for connecting with Analytics Avenue Research and Development.",
        "TeleCRM":      "Thank you for your interest in Analytics Avenue.",
        "Instagram":    "Thank you for reaching out via Instagram.",
        "LinkedIn":     "Thank you for connecting with us on LinkedIn.",
        "Referral":     "Thank you for being referred to Analytics Avenue.",
        "Direct":       "Thank you for connecting with Analytics Avenue Research and Development.",
    }
    return lines.get(label, lines["Direct"])


# ---------------------------------------------------------------------------
# Email Service
# ---------------------------------------------------------------------------

class EmailService:
    """
    Async email service using aiosmtplib.

    All public methods are coroutines and safe to call from background tasks.
    They NEVER raise — exceptions are caught, logged, and False is returned.

    Template version: welcome_v2 (Phase 1 / Phase 4 upgrade)
    """

    get_cc_recipients = staticmethod(get_cc_recipients)

    def __init__(self) -> None:
        self._smtp_configured: bool = bool(
            settings.SMTP_HOST and settings.SMTP_USERNAME
        )
        self._last_outcomes: dict[str, dict] = {}

    def _outcome_key(self, lead_id: Optional[int], email: Optional[str]) -> str:
        return f"lead:{lead_id}" if lead_id is not None else f"email:{(email or '').strip().lower()}"

    def _clear_last_outcome(self, lead_id: Optional[int], email: Optional[str]) -> None:
        self._last_outcomes.pop(self._outcome_key(lead_id, email), None)

    def _record_last_outcome(self, lead_id: Optional[int], email: Optional[str], outcome: dict) -> dict:
        self._last_outcomes[self._outcome_key(lead_id, email)] = dict(outcome)
        return outcome

    def get_last_outcome(self, lead_id: Optional[int] = None, email: Optional[str] = None) -> Optional[dict]:
        return self._last_outcomes.get(self._outcome_key(lead_id, email))

    @staticmethod
    def _is_historical_campaign_authorized(
        historical_campaign_id: Optional[str],
        lead_id: Optional[int],
    ) -> tuple[bool, str]:
        """
        Narrow, fail-closed authorization check for the dedicated Historical TeleCRM Campaign.
        Does NOT weaken ordinary outbound protection or catch-up protection.
        """
        if not historical_campaign_id:
            return False, "no_historical_campaign_id"
        if not getattr(settings, "HISTORICAL_TELECRM_CAMPAIGN_ENABLED", False):
            return False, "historical_telecrm_campaign_disabled"
        expected_id = getattr(
            settings,
            "HISTORICAL_TELECRM_CAMPAIGN_ID",
            "telecrm_historical_20261106_20261128",
        )
        if historical_campaign_id != expected_id:
            return False, "historical_campaign_id_mismatch"
        if lead_id is None:
            return False, "lead_id_required_for_historical_campaign"
        return True, "authorized"

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def send_welcome_email(
        self,
        name: Optional[str],
        email: Optional[str],
        source: str = "",
        created_date: str = "",
        lead_id: Optional[int] = None,
        is_catchup_campaign: bool = False,
        cc_email: Optional[Union[str, List[str]]] = None,
        historical_campaign_id: Optional[str] = None,
        retry_on_error: bool = True,
    ) -> bool:
        """
        Send the Analytics Avenue branded welcome email to a new lead.

        Parameters
        ----------
        name         : Lead's display name (raw — normalised internally).
        email        : Lead's email address.
        source       : Lead source string for personalisation (optional).
        created_date : Human-readable creation date for the email footer (optional).
        lead_id      : Internal DB lead ID for context tracking.
        is_catchup_campaign : Whether this send is authorized under dedicated catch-up campaign mode.
        historical_campaign_id : Narrow campaign-scoped authorization for historical TeleCRM campaign.
        retry_on_error : Retry transient SMTP errors internally (set False when called by a scheduler that owns retries).

        Returns
        -------
        bool — True if accepted by SMTP server, False on any failure.
        """
        self._clear_last_outcome(lead_id, email)
        result = await self.send_welcome_email_detailed(
            name=name,
            email=email,
            source=source,
            created_date=created_date,
            lead_id=lead_id,
            is_catchup_campaign=is_catchup_campaign,
            cc_email=cc_email,
            historical_campaign_id=historical_campaign_id,
            retry_on_error=retry_on_error,
        )
        return bool(result.get("success"))

    async def send_welcome_email_detailed(
        self,
        name: Optional[str],
        email: Optional[str],
        source: str = "",
        created_date: str = "",
        lead_id: Optional[int] = None,
        is_catchup_campaign: bool = False,
        cc_email: Optional[Union[str, List[str]]] = None,
        historical_campaign_id: Optional[str] = None,
        retry_on_error: bool = True,
    ) -> dict:
        """
        Send the Analytics Avenue branded welcome email and return structured outcome metadata.
        """
        catchup_authorized = is_catchup_campaign and getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False)
        historical_authorized, hist_auth_reason = self._is_historical_campaign_authorized(
            historical_campaign_id=historical_campaign_id,
            lead_id=lead_id,
        )
        if (
            not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
            and not catchup_authorized
            and not historical_authorized
        ):
            reason = hist_auth_reason if historical_campaign_id else "outbound_automation_disabled"
            logger.warning(
                f"EMAIL_SKIPPED | reason={reason} | recipient_email={mask_email(email or '')}"
            )
            return self._record_last_outcome(
                lead_id,
                email,
                {"success": False, "status": "blocked", "reason": reason, "is_permanent": False, "is_timeout": False},
            )

        missing_smtp = [
            k for k in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM_EMAIL")
            if not getattr(settings, k, "")
        ]
        if not self._smtp_configured or missing_smtp:
            reason_code = (
                f"smtp_not_configured:missing_{','.join(missing_smtp)}"
                if missing_smtp
                else "smtp_not_configured"
            )
            logger.warning(
                f"EMAIL_SKIPPED | reason={reason_code} | "
                f"recipient_email={mask_email(email or '')}"
            )
            return self._record_last_outcome(
                lead_id,
                email,
                {"success": False, "status": "skipped", "reason": reason_code, "is_permanent": False, "is_timeout": False},
            )

        if not validate_email(email):
            logger.warning(
                f"EMAIL_SKIPPED | reason=invalid_email_address | email={mask_email(email or '')!r}"
            )
            return self._record_last_outcome(
                lead_id,
                email,
                {"success": False, "status": "skipped", "reason": "invalid_email_address", "is_permanent": True, "is_timeout": False},
            )

        # Defense in depth for customer-facing welcome emails.
        # Internal admin alerts use lead_id=None and retain their existing path.
        if lead_id is not None:
            eligibility_db = None
            try:
                from app.database import SessionLocal
                from app import crud, models

                eligibility_db = SessionLocal()
                eligibility_lead = crud.get_lead(eligibility_db, lead_id)

                if eligibility_lead is None:
                    logger.warning(
                        f"EMAIL_SKIPPED | reason=lead_not_found | lead_id={lead_id}"
                    )
                    return {"success": False, "status": "skipped", "reason": "lead_not_found", "is_permanent": True, "is_timeout": False}

                suppression_reason = None
                if historical_authorized:
                    if not getattr(eligibility_lead, "historical_import", False):
                        suppression_reason = "not_historical_import"
                    elif getattr(eligibility_lead, "deleted", False):
                        suppression_reason = "lead_deleted"
                    elif getattr(eligibility_lead, "opted_out", False):
                        suppression_reason = "opted_out"
                    elif getattr(eligibility_lead, "marketing_opted_out", False):
                        suppression_reason = "marketing_opted_out"
                    elif getattr(eligibility_lead, "handoff_active", False):
                        suppression_reason = "handoff_active"
                    elif getattr(eligibility_lead, "is_duplicate", False):
                        suppression_reason = "is_duplicate"
                    elif getattr(eligibility_lead, "provider_retry_blocked", False):
                        suppression_reason = "provider_retry_blocked"
                    else:
                        from app.services.historical_telecrm_campaign_service import HistoricalTeleCRMCampaignService
                        run_row = (
                            eligibility_db.query(models.HistoricalCampaignRun)
                            .filter(models.HistoricalCampaignRun.campaign_id == historical_campaign_id)
                            .first()
                        )
                        if not run_row or run_row.status != "RUNNING":
                            suppression_reason = "historical_campaign_not_running"
                        else:
                            consent_eval = HistoricalTeleCRMCampaignService.evaluate_channel_consent(
                                eligibility_db, eligibility_lead, "email"
                            )
                            if not consent_eval.granted:
                                suppression_reason = f"consent_denied_or_unavailable:{consent_eval.status}"
                else:
                    if getattr(eligibility_lead, "historical_import", False):
                        suppression_reason = "historical_import"
                    else:
                        from app.services.consent_service import evaluate_lead_consent
                        consent_res = evaluate_lead_consent(
                            eligibility_db,
                            eligibility_lead,
                            "email",
                            lead_id=lead_id,
                            message_purpose="ENQUIRY_RESPONSE",
                        )
                        if not consent_res.allowed:
                            suppression_reason = consent_res.reason
                        elif not catchup_authorized:
                            from app.services.onboarding_workflow import OnboardingWorkflow
                            if OnboardingWorkflow.is_closed_or_handoff(eligibility_lead):
                                suppression_reason = "closed_or_handoff"

                if suppression_reason:
                    logger.warning(
                        f"EMAIL_SKIPPED | reason={suppression_reason} | lead_id={lead_id}"
                    )
                    return self._record_last_outcome(
                        lead_id,
                        email,
                        {
                            "success": False,
                            "status": "suppressed",
                            "reason": suppression_reason,
                            "is_permanent": True,
                            "is_timeout": False,
                        },
                    )
            except Exception:
                logger.exception(
                    f"EMAIL_SKIPPED | reason=eligibility_check_failed | lead_id={lead_id}"
                )
                return self._record_last_outcome(
                    lead_id,
                    email,
                    {"success": False, "status": "error", "reason": "eligibility_check_failed", "is_permanent": False, "is_timeout": False},
                )
            finally:
                if eligibility_db is not None:
                    eligibility_db.close()

        resolved_name = name
        if (not resolved_name or not str(resolved_name).strip()) and lead_id:
            from app.database import SessionLocal
            from app import crud
            db = SessionLocal()
            try:
                db_lead = crud.get_lead(db, lead_id)
                if db_lead and db_lead.name and str(db_lead.name).strip():
                    resolved_name = db_lead.name
            finally:
                db.close()

        clean_name = normalize_name(resolved_name) if resolved_name and str(resolved_name).strip() else ""
        display_name = clean_name if clean_name and clean_name != "Valued Customer" else "Learner"

        logger.info(
            f"RESOLVED_EMAIL_LEAD_NAME | lead_id={lead_id} | raw_name={name!r} | "
            f"resolved_name={resolved_name!r} | display_name={display_name!r}"
        )

        subject, plain_text, html = _build_welcome_email(
            name=display_name,
            email=email,
            source=source,
            created_date=created_date,
            lead_id=lead_id,
        )

        outcome: dict = {}
        ok = await self._send_with_retry(
            to_email=email,
            to_name=display_name,
            subject=subject,
            plain_text=plain_text,
            html=html,
            event_tag="WELCOME_EMAIL",
            template_name=TEMPLATE_NAME,
            template_version=MESSAGE_VERSION,
            is_catchup_campaign=is_catchup_campaign,
            cc_email=cc_email,
            historical_campaign_id=historical_campaign_id,
            lead_id=lead_id,
            retry_on_error=retry_on_error,
            outcome_out=outcome,
            _consent_verified=bool(lead_id is not None and not historical_authorized),
        )
        outcome["success"] = ok
        outcome.setdefault("subject", subject)
        outcome.setdefault("template_name", TEMPLATE_NAME)
        outcome.setdefault("template_version", MESSAGE_VERSION)
        return self._record_last_outcome(lead_id, email, outcome)

    async def send_conversational_reply(
        self,
        to_email: str,
        to_name: str,
        subject: str,
        plain_text: str,
        html: str,
        in_reply_to: str = "",
        references: str = "",
        thread_id: str = "",
        cc_email: Optional[Union[str, List[str]]] = None,
    ) -> bool:
        """
        Send a conversational reply email with proper RFC 2822 threading headers.

        Parameters
        ----------
        to_email    : Recipient email address.
        to_name     : Recipient display name.
        subject     : Email subject (already includes Re: if needed).
        plain_text  : Plain-text body.
        html        : HTML body.
        in_reply_to : Message-ID of the email being replied to (RFC 2822 In-Reply-To).
        references  : Space-separated chain of Message-IDs in this thread.
        thread_id   : Our internal thread UUID (stored in X-Thread-ID header).
        cc_email    : Optional CC recipient email(s). Defaults to settings.SMTP_CC_EMAIL.

        Returns
        -------
        bool — True on success, False on any failure.
        """
        if not self._smtp_configured:
            logger.warning(
                "EMAIL_REPLY_SKIPPED | reason=smtp_not_configured | "
                f"recipient={to_email}"
            )
            return False

        if not validate_email(to_email):
            logger.warning(
                f"EMAIL_REPLY_SKIPPED | reason=invalid_email | email={to_email!r}"
            )
            return False

        # Respect global opt-out before sending conversational email replies
        try:
            from app.database import SessionLocal
            from app import crud
            _reply_db = SessionLocal()
            try:
                _reply_lead = crud.get_lead_by_email(_reply_db, to_email)
                if _reply_lead and getattr(_reply_lead, "opted_out", False):
                    logger.warning(f"EMAIL_REPLY_SKIPPED | reason=global_opt_out | email={to_email!r}")
                    return False
            finally:
                _reply_db.close()
        except Exception as opt_err:
            logger.warning(f"EMAIL_REPLY_OPT_OUT_CHECK_ERROR | email={to_email!r} | err={opt_err}")

        return await self._send_reply_with_retry(
            to_email=to_email,
            to_name=to_name,
            subject=subject,
            plain_text=plain_text,
            html=html,
            in_reply_to=in_reply_to,
            references=references,
            thread_id=thread_id,
            cc_email=cc_email,
        )

    async def _send_reply_with_retry(
        self,
        to_email: str,
        to_name: str,
        subject: str,
        plain_text: str,
        html: str,
        in_reply_to: str = "",
        references: str = "",
        thread_id: str = "",
        attempt: int = 1,
        cc_email: Optional[Union[str, List[str]]] = None,
    ) -> bool:
        """Send a threaded email reply with exponential backoff retry."""
        try:
            message = self._build_reply_mime(
                to_email, to_name, subject, plain_text, html,
                in_reply_to, references, thread_id,
                cc_email=cc_email,
            )
            cc_log = f" | cc={message['Cc']}" if message.get("Cc") else ""
            await self._smtp_send(message)
            logger.info(
                f"EMAIL_REPLY_SENT | "
                f"to={to_email}{cc_log} | subject={subject!r} | "
                f"thread_id={thread_id!r} | attempt={attempt} | "
                f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
            )
            return True

        except aiosmtplib.SMTPAuthenticationError as exc:
            logger.error(
                f"EMAIL_REPLY_FAILED | reason=smtp_auth_error | "
                f"to={to_email} | error={exc}"
            )
            return False

        except Exception:
            if attempt < MAX_RETRIES:
                delay = RETRY_DELAY_SECONDS * (2 ** (attempt - 1))
                logger.warning(
                    f"EMAIL_REPLY_RETRY | to={to_email} | "
                    f"attempt={attempt}/{MAX_RETRIES} | retrying_in={delay}s"
                )
                import asyncio
                await asyncio.sleep(delay)
                return await self._send_reply_with_retry(
                    to_email, to_name, subject, plain_text, html,
                    in_reply_to, references, thread_id, attempt + 1,
                    cc_email=cc_email,
                )
            import traceback
            logger.error(
                f"EMAIL_REPLY_FAILED | to={to_email} | attempts_exhausted={MAX_RETRIES}\n"
                + traceback.format_exc()
            )
            return False



    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _send_with_retry(
        self,
        to_email: str,
        to_name: str,
        subject: str,
        plain_text: str,
        html: str,
        event_tag: str,
        template_name: Optional[str] = None,
        template_version: Optional[str] = None,
        attempt: int = 1,
        is_catchup_campaign: bool = False,
        cc_email: Optional[Union[str, List[str]]] = None,
        historical_campaign_id: Optional[str] = None,
        lead_id: Optional[int] = None,
        retry_on_error: bool = True,
        outcome_out: Optional[dict] = None,
        _consent_verified: bool = False,
    ) -> bool:
        """
        Attempt to send an email, retrying on transient errors.

        Uses exponential backoff: RETRY_DELAY_SECONDS * 2^(attempt-1).
        """
        if not validate_email(to_email):
            logger.warning(f"RECIPIENT_INVALID | email={to_email!r}")
            if outcome_out is not None:
                outcome_out.update({"status": "skipped", "reason": "invalid_email_address", "is_permanent": True, "is_timeout": False})
            return False

        # Circuit breaker fast-fail
        cb = get_circuit_breakers().smtp
        if cb.is_open():
            logger.warning(
                f"EMAIL_SKIPPED_CIRCUIT_OPEN | to_email={to_email} | "
                f"cooldown_remaining={round(cb.recovery_timeout, 1)}s"
            )
            if outcome_out is not None:
                outcome_out.update({"status": "retry_pending", "reason": "smtp_circuit_open", "is_permanent": False, "is_timeout": False})
            return False

        catchup_authorized = is_catchup_campaign and getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False)
        historical_authorized, hist_auth_reason = self._is_historical_campaign_authorized(
            historical_campaign_id=historical_campaign_id,
            lead_id=lead_id,
        )
        if (
            not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False)
            and not catchup_authorized
            and not historical_authorized
        ):
            reason = hist_auth_reason if historical_campaign_id else "outbound_automation_disabled"
            logger.warning(
                f"EMAIL_BLOCKED | reason={reason} | to_email={mask_email(to_email)}"
            )
            if outcome_out is not None:
                outcome_out.update({"status": "blocked", "reason": reason, "is_permanent": True, "is_timeout": False})
            return False

        # Re-enforce centralized email consent right before SMTP dispatch when not already verified in this call
        if attempt == 1 and not _consent_verified and lead_id is not None and not historical_campaign_id and not is_catchup_campaign:
            from app.services.consent_service import evaluate_lead_consent
            consent_res = evaluate_lead_consent(None, None, "email", lead_id=lead_id)
            if not consent_res.allowed:
                logger.warning(
                    f"EMAIL_BLOCKED | reason={consent_res.reason} | lead_id={lead_id} | to_email={mask_email(to_email)}"
                )
                if outcome_out is not None:
                    outcome_out.update({
                        "status": "suppressed",
                        "reason": consent_res.reason,
                        "is_permanent": True,
                        "is_timeout": False,
                    })
                return False

        effective_template = template_name or TEMPLATE_NAME
        effective_version = template_version or MESSAGE_VERSION

        logger.info(f"RECIPIENT_VALIDATED | email={mask_email(to_email)}")
        logger.info(f"TEMPLATE_RENDERED | template={effective_template} | version={effective_version}")

        try:
            message = self._build_mime(to_email, to_name, subject, plain_text, html, cc_email=cc_email)
            cc_log = " | has_cc=True" if message.get("Cc") else ""
            masked_rec = mask_email(to_email)
            logger.info(f"SMTP_SEND_ATTEMPT | recipient={masked_rec}{cc_log} | attempt={attempt}/{MAX_RETRIES}")
            smtp_response = await self._smtp_send(message)

            cb.record_success()
            logger.info(f"SMTP_ACCEPTED | recipient={masked_rec}{cc_log} | attempt={attempt}")
            logger.info(
                f"{event_tag}_SENT | "
                f"to_email={masked_rec} | "
                f"subject={subject!r} | "
                f"template={effective_template} | "
                f"version={effective_version} | "
                f"attempt={attempt} | "
                f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
            )
            logger.info(f"DELIVERY_LOGGED | channel=email | recipient={masked_rec}{cc_log} | status=SENT")
            if outcome_out is not None:
                outcome_out.update({
                    "status": "sent",
                    "provider_response": str(smtp_response) if smtp_response is not None else "accepted",
                    "message_id": message.get("Message-ID"),
                    "is_permanent": False,
                    "is_timeout": False,
                })
            return True

        except aiosmtplib.SMTPAuthenticationError as exc:
            err_safe = str(exc.message).replace(settings.SMTP_PASSWORD, "[REDACTED]") if settings.SMTP_PASSWORD else str(exc.message)
            logger.error(
                f"EMAIL_FAILED | reason=smtp_auth_error | "
                f"to_email={mask_email(to_email)} | error={err_safe}"
            )
            if outcome_out is not None:
                outcome_out.update({"status": "failed", "reason": f"smtp_auth_error: {err_safe}", "is_permanent": True, "is_timeout": False})
            return False

        except PermanentSMTPError as exc:
            logger.error(
                f"EMAIL_FAILED | reason=permanent_smtp_error | "
                f"to_email={to_email} | error={exc}"
            )
            if outcome_out is not None:
                outcome_out.update({"status": "failed", "reason": str(exc), "is_permanent": True, "is_timeout": False})
            return False

        except Exception as exc:
            cb.record_failure(f"{type(exc).__name__}: {exc}")
            is_timeout = isinstance(exc, (asyncio.TimeoutError, TimeoutError, aiosmtplib.SMTPTimeoutError)) or "timeout" in str(exc).lower() or "timed out" in str(exc).lower()
            if retry_on_error and not is_timeout and attempt < MAX_RETRIES:
                delay = min(30.0, RETRY_DELAY_SECONDS * (2 ** (attempt - 1)) + random.uniform(0.2, 1.0))
                logger.warning(
                    f"EMAIL_RETRY | "
                    f"to_email={to_email} | "
                    f"attempt={attempt}/{MAX_RETRIES} | "
                    f"retrying_in={round(delay, 2)}s"
                )
                await asyncio.sleep(delay)
                return await self._send_with_retry(
                    to_email, to_name, subject, plain_text, html,
                    event_tag, template_name, template_version, attempt + 1,
                    is_catchup_campaign=is_catchup_campaign,
                    cc_email=cc_email,
                    historical_campaign_id=historical_campaign_id,
                    lead_id=lead_id,
                    retry_on_error=retry_on_error,
                    outcome_out=outcome_out,
                )

            logger.error(
                f"EMAIL_FAILED | "
                f"to_email={to_email} | "
                f"attempts_exhausted={attempt} | "
                f"is_timeout={is_timeout} | "
                f"timestamp={datetime.now(tz=timezone.utc).isoformat()}\n"
                + traceback.format_exc()
            )
            if outcome_out is not None:
                outcome_out.update({
                    "status": "uncertain_timeout" if is_timeout else "retry_pending",
                    "reason": f"{type(exc).__name__}: {exc}",
                    "is_permanent": False,
                    "is_timeout": is_timeout,
                })
            return False

    def _build_mime(
        self,
        to_email: str,
        to_name: str,
        subject: str,
        plain_text: str,
        html: str,
        cc_email: Optional[Union[str, List[str]]] = None,
    ) -> MIMEMultipart:
        """Construct a clean MIME multipart/alternative email message without raw attachments."""
        import email.utils
        import uuid as _uuid
        import time as _time
        msg = MIMEMultipart("alternative")
        our_domain = settings.SMTP_FROM_EMAIL.split("@")[-1] if "@" in settings.SMTP_FROM_EMAIL else "analyticsavenue.in"
        msg["Message-ID"] = f"<{_uuid.uuid4().hex}.{int(_time.time())}@{our_domain}>"
        msg["Subject"] = subject
        from_name = settings.SMTP_FROM_NAME or "Analytics Avenue"
        from_email = settings.SMTP_FROM_EMAIL
        msg["From"] = email.utils.formataddr((from_name, from_email)) if from_name else from_email
        clean_name = to_name.strip() if to_name else ""
        msg["To"] = email.utils.formataddr((clean_name, to_email)) if clean_name else to_email

        # CC recipient handling
        cc_recipients = self.get_cc_recipients(to_email=to_email, cc_override=cc_email)
        if cc_recipients:
            msg["Cc"] = ", ".join(cc_recipients)

        msg["List-Unsubscribe"] = (
            f"<mailto:support@analyticsavenue.in?subject=Unsubscribe>"
        )
        msg["X-Entity-Ref-ID"] = "analytics-avenue-email"

        msg.attach(MIMEText(plain_text, "plain", "utf-8"))
        msg.attach(MIMEText(html, "html", "utf-8"))

        return msg

    def _build_reply_mime(
        self,
        to_email: str,
        to_name: str,
        subject: str,
        plain_text: str,
        html: str,
        in_reply_to: str = "",
        references: str = "",
        thread_id: str = "",
        cc_email: Optional[Union[str, List[str]]] = None,
    ) -> MIMEMultipart:
        """
        Construct a MIME message with RFC 2822 threading headers.

        This keeps the reply in the same inbox thread on all major email clients.
        """
        import uuid as _uuid
        import email.utils
        msg = MIMEMultipart("alternative")

        our_domain = settings.SMTP_FROM_EMAIL.split("@")[-1] if "@" in settings.SMTP_FROM_EMAIL else "analyticsavenue.in"
        new_message_id = "<{}.{}@{}>".format(
            _uuid.uuid4().hex,
            int(__import__("time").time()),
            our_domain,
        )
        msg["Message-ID"] = new_message_id

        if not subject.lower().startswith("re:"):
            subject = "Re: " + subject
        msg["Subject"] = subject

        from_name = settings.SMTP_FROM_NAME or "Analytics Avenue"
        from_email = settings.SMTP_FROM_EMAIL
        msg["From"] = email.utils.formataddr((from_name, from_email)) if from_name else from_email
        clean_name = to_name.strip() if to_name else ""
        msg["To"] = email.utils.formataddr((clean_name, to_email)) if clean_name else to_email

        # CC recipient handling
        cc_recipients = self.get_cc_recipients(to_email=to_email, cc_override=cc_email)
        if cc_recipients:
            msg["Cc"] = ", ".join(cc_recipients)

        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if references:
            msg["References"] = references
        if thread_id:
            msg["X-Thread-ID"] = thread_id

        msg["List-Unsubscribe"] = "<mailto:support@analyticsavenue.in?subject=Unsubscribe>"
        msg["X-Entity-Ref-ID"] = "analytics-avenue-conversation"

        msg.attach(MIMEText(plain_text, "plain", "utf-8"))
        msg.attach(MIMEText(html, "html", "utf-8"))
        return msg

    async def _smtp_send(self, message: MIMEMultipart) -> Any:
        """Connect to SMTP server and send the message with granular handshake logging and error handling."""
        host = settings.SMTP_HOST
        port = int(settings.SMTP_PORT)
        username = settings.SMTP_USERNAME
        password = settings.SMTP_PASSWORD
        smtp_tls_flag = bool(settings.SMTP_TLS)
        # Port 465 uses implicit SSL/TLS; port 587 (or SMTP_TLS=true on non-465) uses STARTTLS;
        # otherwise use plain SMTP (e.g. local relay on port 25/1025 with SMTP_TLS=false).
        if port == 465:
            use_tls = True
            use_starttls = False
        elif smtp_tls_flag:
            use_tls = False
            use_starttls = True
        else:
            use_tls = False
            use_starttls = False

        logger.info(f"SMTP_CONNECT | host={host} | port={port} | use_tls={use_tls} | start_tls={use_starttls}")

        try:
            smtp = aiosmtplib.SMTP(
                hostname=host,
                port=port,
                start_tls=use_starttls,
                use_tls=use_tls,
                timeout=20,
            )
            await smtp.connect()
            logger.info(f"SMTP_CONNECTED | host={host} | port={port}")

            logger.info(f"SMTP_AUTH | configured={bool(username)}")
            await smtp.login(username, password)
            logger.info("SMTP_AUTH_SUCCESS")

            cc_log = " | has_cc=True" if message.get("Cc") else ""
            logger.info(f"SMTP_SEND | recipient={mask_email(message['To'])}{cc_log} | subject={message['Subject']!r}")
            response = await smtp.send_message(message)
            logger.info(f"SMTP_RESPONSE | status=accepted | response={response}")
            
            try:
                await smtp.quit()
            except Exception:
                pass
            return response
        except aiosmtplib.SMTPAuthenticationError as exc:
            err_safe = str(exc.message).replace(password, "[REDACTED]") if password else str(exc.message)
            logger.error(f"SMTP_AUTH_FAILED | code={exc.code} | message={err_safe}")
            raise PermanentSMTPError(exc.code, err_safe)
        except (aiosmtplib.SMTPRecipientRefused, aiosmtplib.SMTPRecipientsRefused, aiosmtplib.SMTPSenderRefused) as exc:
            code = getattr(exc, "code", 555)
            logger.error(f"SMTP_RECIPIENT_OR_SENDER_REFUSED | code={code} | error={exc}")
            raise PermanentSMTPError(code, str(exc))
        except aiosmtplib.SMTPResponseException as exc:
            if exc.code in (501, 502, 503, 504, 535, 550, 551, 552, 553, 554, 555):
                logger.error(f"SMTP_PERMANENT_REJECT | code={exc.code} | message={exc.message}")
                raise PermanentSMTPError(exc.code, str(exc.message))
            logger.warning(f"SMTP_RESPONSE_ERROR | code={exc.code} | message={exc.message}")
            raise
        except PermanentSMTPError:
            raise
        except Exception as exc:
            logger.warning(f"SMTP_TRANSIENT_FAILURE | error={exc!r}")
            raise

