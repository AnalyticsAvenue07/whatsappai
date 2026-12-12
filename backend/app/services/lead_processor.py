"""
Lead Processing Service — Shared task logic.

Extracted from webhooks.py to be reused by both:
  • Webhook handler (legacy support)
  • Lead sync scheduler (primary ingestion method)

Tasks triggered for new leads:
  1. CRM group notification (Phases 7 & 3)
  2. Greeting WhatsApp message — AA_freshlead_welcome Day 1 (Avy campaign)
  3. Greeting email to lead's email (Phases 1 & 3)

All tasks run concurrently and are idempotent (check DB flags before sending).
After Day 1 welcome is sent, campaign_day_sent=1 and campaign_started_at are
stamped so the CampaignScheduler can queue Day 2, 3, 5, 7 follow-ups.

Template versions
-----------------
  WhatsApp greeting  : aa_freshlead_welcome_v1 / 1.0
  CRM notification   : crm_notification_v2     / 2.0
  Email              : welcome_v2              / 2.0
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from datetime import datetime, timezone

from app import crud, models, schemas
from app.config import settings
from app.database import SessionLocal
from app.services.email_service import EmailService, TEMPLATE_NAME as EMAIL_TEMPLATE_NAME, MESSAGE_VERSION as EMAIL_MESSAGE_VERSION
from app.services.telecrm_service import NormalisedLead
from app.services.whatsapp_service import WhatsAppService
from app.services.message_types import MessageType
from app.utils.comm_utils import (
    normalize_name,
    normalize_phone,
    validate_email,
    get_source_label,
    get_whatsapp_source_line,
    load_template_or_inline,
    mask_phone,
)

logger = logging.getLogger(__name__)

# Service instances (lightweight — stateless except config references)
_email_service    = EmailService()
_whatsapp_service = WhatsAppService()

# ── Template version constants ─────────────────────────────────────────────────
_WA_GREETING_TEMPLATE_NAME    = "aa_freshlead_welcome_v1"
_WA_GREETING_MESSAGE_VERSION  = "1.0"
_CRM_NOTIF_TEMPLATE_NAME      = "crm_notification_v2"
_CRM_NOTIF_MESSAGE_VERSION    = "2.0"


# ── Inline fallback templates (used if .txt files cannot be loaded) ────────────

_WA_GREETING_FALLBACK = """\
*Nationwide Data Engineering + GenAI Program*

Hi {{lead_name}},

At Analytics Avenue, our team of Data Scientists, Data Engineers, and GenAI experts — who have worked with international brands across 11+ sectors — are committed to building the next generation of Data and AI professionals. 🌍

Through our nationwide Data Analytics, Data Engineering, and AI programs, we empower 150+ aspiring professionals every year to gain real opportunities in AI.

To know more about us: 👉 https://analyticsavenue.in

*Do you want to connect with our Chief Data Scientist Panel?*
Let us know here if you'd like to schedule a call! 😊

Regards,
{{consultant_name}} | Data Consultant
Analytics Avenue\
"""


_CRM_NOTIF_FALLBACK = """\
🔔 *NEW LEAD RECEIVED*
━━━━━━━━━━━━━━━━━━━━

👤 *Name:*      {{lead_name}}
📱 *Phone:*     {{lead_phone}}
📧 *Email:*     {{lead_email}}
🌐 *Source:*    {{lead_source}}
🕐 *Created:*   {{created_at}}

📌 *Status:*    {{lead_status}}\
"""


# ---------------------------------------------------------------------------
# Main Entry Point
# ---------------------------------------------------------------------------

async def process_new_lead(lead: NormalisedLead, db_lead_id: int, request_id: Optional[str] = None) -> None:
    """
    Process a newly created lead — trigger all 3 concurrent tasks.

    Called by:
      - Lead sync scheduler (polling mode)
      - Webhook handler (legacy support)

    Tasks:
      1. CRM group notification
      2. Greeting WhatsApp message
      3. Greeting email
    """
    if not request_id:
        import time
        request_id = f"proc_new_{db_lead_id}_{int(time.time())}"

    timestamp = datetime.now(tz=timezone.utc).isoformat()
    logger.info(
        f"[{request_id}] LEAD_CREATED | "
        f"lead_id={lead.lead_id} | "
        f"db_id={db_lead_id} | "
        f"timestamp={timestamp}"
    )

    # ── Admission Controller Checkpoint ──
    db = SessionLocal()
    try:
        logger.info(f"[{request_id}] LEAD_ELIGIBILITY_CHECK | lead_id={lead.lead_id} | db_id={db_lead_id}")
        from app.services.communication_admission_controller import get_admission_controller
        admission = get_admission_controller().evaluate_admission(
            db, db_lead_id, channel="queue_admission", trigger_source="process_new_lead"
        )
        if not admission.allowed:
            logger.warning(
                f"[{request_id}] QUEUE_ADMISSION_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"rule=general_eligibility | decision=REJECTED | reason={admission.reason}"
            )
            # Run CRM notification only for auditing
            await _task_crm_notification(lead, db_lead_id, request_id)
            return

        logger.info(
            f"[{request_id}] QUEUE_ADMISSION_SUCCESS | lead_id={lead.lead_id} | db_id={db_lead_id} | "
            f"rule=general_eligibility | decision=ALLOWED"
        )

        db_lead = crud.get_lead(db, db_lead_id)
        if db_lead and db_lead.conversation_state != "NEW":
            logger.info(
                f"[{request_id}] LEAD_PROCESSOR_SKIP_GREETINGS | "
                f"reason=state_is_{db_lead.conversation_state} | lead_id={lead.lead_id}"
            )
            await _task_crm_notification(lead, db_lead_id, request_id)
            return
    finally:
        db.close()

    # Run all 4 tasks concurrently — failures are caught inside each coroutine
    results = await asyncio.gather(
        _task_crm_notification(lead, db_lead_id, request_id),
        _task_greeting_whatsapp(lead, db_lead_id, request_id),
        _task_greeting_email(lead, db_lead_id, request_id),
        _task_awareness_sequence_init(lead, db_lead_id, request_id),
        return_exceptions=True,
    )

    # Log any unexpected exceptions that leaked through gather
    task_names = ["crm_notification", "greeting_whatsapp", "greeting_email", "awareness_sequence_init"]
    all_ok = True
    for name, result in zip(task_names, results):
        if isinstance(result, Exception):
            all_ok = False
            logger.error(
                f"[{request_id}] LEAD_PROCESSOR_TASK_FAILED | "
                f"task={name} | "
                f"lead_id={lead.lead_id} | "
                f"error={result!r} | "
                f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
            )

    status_tag = "LEAD_PROCESSOR_COMPLETE" if all_ok else "LEAD_PROCESSOR_PARTIAL"
    logger.info(
        f"[{request_id}] {status_tag} | "
        f"lead_id={lead.lead_id} | "
        f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
    )


# ---------------------------------------------------------------------------
# Greeting WhatsApp Builder (Phase 2 & 3)
# ---------------------------------------------------------------------------

def _build_greeting_whatsapp(name: str, lead_db_id: int = 0, source: str = "") -> str:
    """
    Build the personalised Day 1 WhatsApp greeting (AA_freshlead_welcome).

    Loads from templates/whatsapp/greeting.txt with inline fallback.
    Injects lead name and the deterministically assigned consultant name.
    """
    from app.services.knowledge_base import AvyKnowledgeProvider
    display_name    = normalize_name(name)
    consultant_name = AvyKnowledgeProvider.get_consultant_name(lead_db_id)

    context = {
        "lead_name":        display_name,
        "consultant_name":  consultant_name,
        # Keep source_intro_line for backward compat with any existing template files
        "source_intro_line": get_whatsapp_source_line(source),
    }

    return load_template_or_inline(
        "whatsapp/greeting.txt",
        context,
        _WA_GREETING_FALLBACK,
    )



# ---------------------------------------------------------------------------
# CRM Notification Builder (Phase 7 & 3)
# ---------------------------------------------------------------------------

def _build_crm_notification(lead: NormalisedLead) -> str:
    """
    Build the internal CRM group notification message.

    Format:
        🔔 *NEW LEAD RECEIVED*
        ━━━━━━━━━━━━━━━━━━━━

        👤 *Name:*    ...
        📱 *Phone:*   ...
        📧 *Email:*   ...
        🌐 *Source:*  ...
        🕐 *Created:* ...

        📌 *Status:*  Fresh Lead

    Loads from templates/whatsapp/crm_notification.txt with inline fallback.
    Operational-only — no marketing content.
    """
    # ── Created-at timestamp in IST (UTC+5:30) ────────────────────────────
    if lead.created_at:
        from datetime import timedelta
        ist_offset = timedelta(hours=5, minutes=30)
        ist_dt = lead.created_at.astimezone(timezone.utc) + ist_offset
        created_str = ist_dt.strftime("%d %b %Y, %H:%M IST").lstrip("0")
    else:
        from datetime import timedelta
        now_utc = datetime.now(tz=timezone.utc)
        ist_offset = timedelta(hours=5, minutes=30)
        created_str = (now_utc + ist_offset).strftime("%d %b %Y, %H:%M IST").lstrip("0")

    # ── Phone formatting for display ─────────────────────────────────────
    display_phone = _format_phone_display(lead.phone)

    context = {
        "lead_name":   normalize_name(lead.name) if lead.name else "N/A",
        "lead_phone":  display_phone or "N/A",
        "lead_email":  lead.email or "N/A",
        "lead_source": get_source_label(lead.source),
        "created_at":  created_str,
        "lead_status": lead.status or "Fresh Lead",
    }

    return load_template_or_inline(
        "whatsapp/crm_notification.txt",
        context,
        _CRM_NOTIF_FALLBACK,
    )


def _format_phone_display(phone: str) -> str:
    """
    Format a phone number for human-readable display.

    Examples:
        "919876543210"  → "+91 98765 43210"
        "919876543210"  → "+91 98765 43210"
        "+1234567890"   → "+1234567890"  (non-Indian — no reformatting)
    """
    if not phone:
        return ""
    clean = normalize_phone(phone)
    # Indian 12-digit number starting with 91
    if len(clean) == 12 and clean.startswith("91") and clean.isdigit():
        local = clean[2:]   # 10 digits
        return f"+91 {local[:5]} {local[5:]}"
    # Fallback — just prefix +
    if clean and not clean.startswith("+"):
        return "+" + clean
    return clean


# ---------------------------------------------------------------------------
# Task 1: CRM Group Notification (Phase 7)
# ---------------------------------------------------------------------------

async def _task_crm_notification(lead: NormalisedLead, db_lead_id: int, request_id: str) -> None:
    """
    Send CRM_NOTIFICATION to the Crm Testing group.
    """
    timestamp = datetime.now(tz=timezone.utc).isoformat()

    db = SessionLocal()
    try:
        db_lead = crud.get_lead(db, db_lead_id)
        if db_lead is None:
            logger.error(
                f"[{request_id}] CRM_NOTIFICATION_SKIPPED | reason=lead_not_in_db | "
                f"db_id={db_lead_id} | lead_id={lead.lead_id}"
            )
            return

        if db_lead.notification_sent:
            logger.info(
                f"[{request_id}] CRM_NOTIFICATION_SKIPPED | reason=already_sent | "
                f"lead_id={lead.lead_id}"
            )
            return

        # Check Admission Controller for CRM Group Notification
        from app.services.communication_admission_controller import get_admission_controller
        admission = get_admission_controller().evaluate_admission(
            db, db_lead_id, channel="crm_notification", trigger_source="crm_notification_worker"
        )
        if not admission.allowed:
            logger.info(
                f"[{request_id}] CRM_NOTIFICATION_SKIPPED | reason={admission.reason} | lead_id={lead.lead_id}"
            )
            return

        # ── Global Idempotency Layer Check ──
        _, rec_gen = crud.get_recovery_watermark(db)
        idemp_key = f"wa_crm_notif_{db_lead_id}_gen{rec_gen}_{_CRM_NOTIF_MESSAGE_VERSION}"
        if not crud.check_and_set_idempotency_key(db, idemp_key):
            from app.services.metrics import get_metrics_registry
            get_metrics_registry().increment("duplicates_ignored_count")
            logger.info(
                f"[{request_id}] CRM_NOTIFICATION_SKIPPED | reason=idempotency_key_exists | "
                f"lead_id={lead.lead_id}"
            )
            return

        # Build notification message
        message = _build_crm_notification(lead)

        # Route to dedicated new lead group (Crm Testing)
        from app.services.notification_router import (
            CRMNotificationType,
            resolve_crm_notification_group,
            get_notification_correlation_id,
            log_crm_routing,
        )
        target_group = resolve_crm_notification_group(CRMNotificationType.NEW_LEAD)
        correlation_id = get_notification_correlation_id(CRMNotificationType.NEW_LEAD, db_lead_id, suffix=request_id)
        log_crm_routing(CRMNotificationType.NEW_LEAD, target_group, db_lead_id, correlation_id)

        # Push to Outbound Queue
        from app.services.outbound_queue import get_outbound_queue, QueuePriority
        payload = {
            "group_name": target_group,
            "message": message,
            "message_type": MessageType.CRM_NOTIFICATION,
            "crm_notification": True,
            "lead_id": db_lead_id,
            "correlation_id": correlation_id,
            "template_name": _CRM_NOTIF_TEMPLATE_NAME,
            "message_version": _CRM_NOTIF_MESSAGE_VERSION,
        }
        get_outbound_queue().push("whatsapp", payload, request_id, priority=QueuePriority.CRM_NOTIFICATION)
        logger.info(f"[{request_id}] CRM_NOTIFICATION_QUEUED | target_group={target_group} | lead_id={lead.lead_id}")

    finally:
        db.close()


# ---------------------------------------------------------------------------
# Task 2: Greeting WhatsApp (Phase 2 & 3)
# ---------------------------------------------------------------------------

async def _task_greeting_whatsapp(lead: NormalisedLead, db_lead_id: int, request_id: str) -> None:
    """Send one-time personalised WhatsApp greeting to the lead's personal number."""
    timestamp = datetime.now(tz=timezone.utc).isoformat()

    db = SessionLocal()
    try:
        db_lead = crud.get_lead(db, db_lead_id)
        if db_lead is None:
            logger.error(
                f"[{request_id}] LEAD_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"channel=whatsapp | rejection_reason=lead_not_in_db | timestamp={timestamp}"
            )
            return

        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.info(
                f"[{request_id}] LEAD_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"channel=whatsapp | rejection_reason=outbound_automation_disabled | timestamp={timestamp}"
            )
            return

        # Check Admission Controller specifically for WhatsApp Channel
        from app.services.communication_admission_controller import get_admission_controller
        admission = get_admission_controller().evaluate_admission(
            db, db_lead_id, channel="whatsapp", trigger_source="whatsapp_worker"
        )
        if not admission.allowed:
            logger.info(
                f"[{request_id}] LEAD_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"channel=whatsapp | rejection_reason={admission.reason} | timestamp={timestamp}"
            )
            return

        if db_lead.welcome_whatsapp_sent or db_lead.conversation_state != "NEW":
            logger.info(
                f"[{request_id}] LEAD_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"channel=whatsapp | rejection_reason=already_sent_or_not_new | phone={lead.phone} | state={db_lead.conversation_state}"
            )
            return

        from app.utils.comm_utils import validate_phone_number
        is_valid_phone, clean_phone, phone_err = validate_phone_number(lead.phone)
        if not is_valid_phone:
            logger.warning(
                f"[{request_id}] LEAD_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"channel=whatsapp | rejection_reason={phone_err} | phone={lead.phone} | timestamp={timestamp}"
            )
            return
        lead.phone = clean_phone

        # ── Global Idempotency Layer Check ──
        _, rec_gen = crud.get_recovery_watermark(db)
        idemp_key = f"wa_welcome_{db_lead_id}_gen{rec_gen}_{_WA_GREETING_MESSAGE_VERSION}"
        if not crud.check_and_set_idempotency_key(db, idemp_key):
            from app.services.metrics import get_metrics_registry
            get_metrics_registry().increment("duplicates_ignored_count")
            logger.info(
                f"[{request_id}] WELCOME_WHATSAPP_SKIPPED | reason=idempotency_key_exists | "
                f"lead_id={lead.lead_id}"
            )
            return

        # Build personalised Day 1 greeting (Fresh Lead Welcome Template) via MetaTemplateRegistry
        from app.services.meta_template_registry import MetaTemplateRegistry

        template_name = (
            getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
            or "aa_freshlead_welcome_v1"
        ).strip()
        spec, tmpl_params = MetaTemplateRegistry.extract_parameters_for_template(template_name, db_lead)
        lang_code = getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", None) or spec.language
        preflight_ok, preflight_reason = MetaTemplateRegistry.validate_preflight(
            template_name=template_name,
            language_code=lang_code,
            params=tmpl_params,
            stage=spec.stage,
            lead_id=db_lead_id,
            request_id=request_id,
        )
        if not preflight_ok:
            logger.error(
                f"[{request_id}] WELCOME_WHATSAPP_SKIPPED | lead_id={lead.lead_id} | "
                f"reason=template_preflight_failed | detail={preflight_reason}"
            )
            return

        consultant_name = tmpl_params[1] if len(tmpl_params) > 1 else ""
        greeting_msg = _build_greeting_whatsapp(lead.name, db_lead_id, lead.source)

        # Push to Outbound Queue with approved Meta Cloud API template details
        from app.services.outbound_queue import get_outbound_queue, QueuePriority
        payload = {
            "phone": lead.phone,
            "message": greeting_msg,
            "welcome_whatsapp": True,
            "lead_id": db_lead_id,
            "template_name": template_name,
            "template_params": tmpl_params,
            "language_code": lang_code,
            "message_version": _WA_GREETING_MESSAGE_VERSION,
            "message_type": "template",
        }
        get_outbound_queue().push("whatsapp", payload, request_id, priority=QueuePriority.WELCOME_WHATSAPP)
        crud.update_lead_campaign_day(db, db_lead_id, day=1)
        logger.info(f"[{request_id}] WELCOME_WHATSAPP_QUEUED | lead_id={lead.lead_id} | phone={mask_phone(lead.phone)} | template={template_name} | consultant={consultant_name}")

    finally:
        db.close()


# ---------------------------------------------------------------------------
# Task 3: Greeting Email (Phase 1 & 3)
# ---------------------------------------------------------------------------

async def _task_greeting_email(lead: NormalisedLead, db_lead_id: int, request_id: str) -> None:
    """Send one-time branded welcome email to the lead's email address (Channel Independent)."""
    timestamp = datetime.now(tz=timezone.utc).isoformat()

    db = SessionLocal()
    try:
        db_lead = crud.get_lead(db, db_lead_id)
        if db_lead is None:
            logger.error(
                f"[{request_id}] LEAD_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"rejection_reason=lead_not_in_db | timestamp={timestamp}"
            )
            return

        # Check Admission Controller specifically for Email Channel (ignores WhatsApp state)
        from app.services.communication_admission_controller import get_admission_controller
        admission = get_admission_controller().evaluate_admission(
            db, db_lead_id, channel="email", trigger_source="email_worker"
        )
        if not admission.allowed:
            logger.info(
                f"[{request_id}] LEAD_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"channel=email | rejection_reason={admission.reason} | timestamp={timestamp}"
            )
            return

        if db_lead.welcome_email_sent:
            logger.info(
                f"[{request_id}] LEAD_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"channel=email | rejection_reason=welcome_email_already_sent | timestamp={timestamp}"
            )
            return

        if not lead.email:
            logger.info(
                f"[{request_id}] LEAD_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"channel=email | rejection_reason=no_email_address | timestamp={timestamp}"
            )
            return

        # Pre-validate email before passing to service
        if not validate_email(lead.email):
            logger.warning(
                f"[{request_id}] LEAD_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"channel=email | rejection_reason=invalid_email | email={lead.email!r} | timestamp={timestamp}"
            )
            return

        logger.info(
            f"[{request_id}] LEAD_CLASSIFIED | lead_id={lead.lead_id} | status={lead.status or 'Fresh Lead'} | "
            f"source={lead.source or 'manual'} | timestamp={timestamp}"
        )
        logger.info(
            f"[{request_id}] LEAD_ELIGIBLE | lead_id={lead.lead_id} | channel=email | timestamp={timestamp}"
        )

        # ── Email Deduplication Check ──
        from app.services.email_service import MESSAGE_VERSION as EMAIL_MESSAGE_VERSION
        if crud.has_sent_email(db, db_lead_id, campaign_type="welcome", template_version=EMAIL_MESSAGE_VERSION):
            from app.services.metrics import get_metrics_registry
            get_metrics_registry().increment("duplicates_emails_prevented")
            logger.info(
                f"[{request_id}] LEAD_REJECTED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"channel=email | rejection_reason=idempotency_check_failed | timestamp={timestamp}"
            )
            return

        # Build human-readable created_date in IST
        if lead.created_at:
            from datetime import timedelta
            ist_offset = timedelta(hours=5, minutes=30)
            ist_dt = lead.created_at.astimezone(timezone.utc) + ist_offset
            created_date = ist_dt.strftime("%d %b %Y, %H:%M IST").lstrip("0")
        else:
            created_date = datetime.now(tz=timezone.utc).strftime("%d %b %Y, %H:%M UTC").lstrip("0")

        # Enqueue in EmailPacingScheduler for dedicated 3-minute sequential welcome email pacing
        from app.services.email_pacing_scheduler import get_email_pacing_scheduler
        get_email_pacing_scheduler().enqueue_lead(db_lead_id, request_id)
        logger.info(f"[{request_id}] EMAIL_PACING_ENQUEUED | lead_id={lead.lead_id} | email={lead.email} | timestamp={timestamp}")

    except Exception as exc:
        err_str = str(exc)
        logger.error(
            f"[{request_id}] EMAIL_FAILED | lead_id={lead.lead_id} | db_id={db_lead_id} | "
            f"error={err_str} | timestamp={timestamp}"
        )
        raise
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Task 4: Awareness Email Sequence Initialisation
# ---------------------------------------------------------------------------

async def _task_awareness_sequence_init(
    lead: NormalisedLead,
    db_lead_id: int,
    request_id: str,
) -> None:
    """
    Seed the 5-stage awareness email follow-up sequence for a new lead.

    - If the lead has no email address, logs a warning and exits (no rows created).
    - Creates rows for all 5 stages in `lead_email_followups`.
    - If the current IST time is already within the send window AND Stage 0 is
      due now, immediately triggers a scheduler cycle so Stage 0 is sent without
      waiting up to 15 minutes for the next scheduled poll.
    """
    if not lead.email:
        logger.info(
            f"[{request_id}] AWARENESS_INIT_SKIP | reason=no_email | lead_id={lead.lead_id}"
        )
        return

    from app.utils.comm_utils import validate_email
    if not validate_email(lead.email):
        logger.warning(
            f"[{request_id}] AWARENESS_INIT_SKIP | reason=invalid_email | "
            f"lead_id={lead.lead_id} | email={lead.email!r}"
        )
        return

    from app.database import SessionLocal
    db = SessionLocal()
    try:
        db_lead = crud.get_lead(db, db_lead_id)
        if db_lead is None:
            logger.error(
                f"[{request_id}] AWARENESS_INIT_SKIP | reason=lead_not_in_db | db_id={db_lead_id}"
            )
            return

        from app.config import settings as _settings
        if not getattr(_settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.info(
                f"[{request_id}] AWARENESS_INIT_SKIP | reason=outbound_automation_disabled | lead_id={lead.lead_id}"
            )
            return

        from app.services.consent_service import evaluate_lead_consent
        consent_res = evaluate_lead_consent(db, db_lead, "email", lead_id=db_lead_id)
        if not consent_res.allowed:
            logger.info(
                f"[{request_id}] AWARENESS_INIT_SKIP | reason={consent_res.reason} | lead_id={lead.lead_id}"
            )
            return

        base_utc = db_lead.created_at or datetime.now(tz=timezone.utc)
        rows = crud.create_awareness_followup_sequence(
            db,
            lead_id=db_lead_id,
            lead_created_at=base_utc,
            window_start_hour=_settings.AWARENESS_SEND_WINDOW_START_HOUR,
            window_end_hour=_settings.AWARENESS_SEND_WINDOW_END_HOUR,
        )
        logger.info(
            f"[{request_id}] AWARENESS_SEQUENCE_SEEDED | lead_id={lead.lead_id} | "
            f"db_id={db_lead_id} | rows={len(rows)}"
        )
    finally:
        db.close()

    # Immediately trigger a scheduler cycle if we're inside the IST send window,
    # so Stage 0 goes out right away instead of waiting up to 15 minutes.
    from datetime import timedelta as _td
    from app.config import settings as _settings
    _IST_OFFSET = _td(hours=5, minutes=30)
    ist_now = datetime.now(tz=timezone.utc) + _IST_OFFSET

    if _settings.AWARENESS_SEND_WINDOW_START_HOUR <= ist_now.hour < _settings.AWARENESS_SEND_WINDOW_END_HOUR:
        logger.info(
            f"[{request_id}] AWARENESS_STAGE0_IMMEDIATE | lead_id={lead.lead_id} | "
            f"ist_hour={ist_now.hour} | triggering immediate scheduler cycle"
        )
        try:
            from app.services.awareness_email_scheduler import get_awareness_scheduler
            asyncio.create_task(get_awareness_scheduler()._run_cycle())
        except Exception as exc:
            logger.warning(
                f"[{request_id}] AWARENESS_STAGE0_IMMEDIATE_ERROR | error={exc} | "
                "scheduler will send on next poll cycle"
            )
    else:
        logger.info(
            f"[{request_id}] AWARENESS_STAGE0_QUEUED | lead_id={lead.lead_id} | "
            f"reason=outside_window | ist_hour={ist_now.hour} | "
            f"will_send_at={_settings.AWARENESS_SEND_WINDOW_START_HOUR}:00 IST"
        )

