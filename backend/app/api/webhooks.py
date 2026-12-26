"""
TeleCRM Async Webhook endpoint.

Receives push events from TeleCRM and:
  1. Authenticates the request (HMAC signature or access-token header).
  2. Validates and logs the full payload.
  3. Normalises it into a NormalisedLead.
  4. Persists or updates the lead in the database.
  5. Dispatches ONE background task that runs concurrently:
       ALL events  → CRM group notification (CRM_NOTIFICATION only)
       lead_created → greeting email + greeting WhatsApp (once, idempotent)
  6. Broadcasts a real-time update over WebSocket.

No polling.  No outbound calls to TeleCRM.

CRITICAL — DB SESSION ISOLATION
---------------------------------
FastAPI's Depends(get_db) closes the SQLAlchemy session BEFORE background
tasks run (it runs in the request context's finally block).  Background
tasks MUST create their own fresh SessionLocal() instance.  Passing the
request-scoped `db` session into a background task is a silent bug that
causes all DB reads/writes in the task to fail on a closed connection.

This file creates all background DB sessions via `_get_fresh_db()`.

BACKGROUND TASK ISOLATION
--------------------------
Each background task is fully independent:
  • Failure of email does NOT stop WhatsApp greeting.
  • Failure of WhatsApp greeting does NOT stop email.
  • Failure of either does NOT affect the CRM group notification.
  • Failure of all three does NOT affect the 200 webhook response.
  • asyncio.gather() is used so all three run SIMULTANEOUSLY.

GROUP PROTECTION
----------------
CRM group messages are sent via WhatsAppService.send_to_group_safe()
with MessageType.CRM_NOTIFICATION — any other type will be rejected
at the service layer.  Greeting messages go directly to the lead's
phone via send_to_phone() and never touch the group.
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import crud, models, schemas
from app.config import settings
from app.database import SessionLocal, get_db
from app.services.email_service import EmailService
from app.services.message_handler import MessageHandler
from app.services.telecrm_service import NormalisedLead, TeleCRMService
from app.utils.comm_utils import mask_email, mask_phone
from app.services.whatsapp_service import WhatsAppService
from app.websocket_manager import manager

# ---------------------------------------------------------------------------
# In-memory webhook health state (Phase 10 + Phase 3 debug extension)
# ---------------------------------------------------------------------------
_webhook_health: dict = {
    "last_webhook_received": None,
    "last_remote_ip": None,          # Phase 3 — IP that last hit /webhooks/telecrm
    "last_event_type": None,
    "last_lead_id": None,
    "last_auth_result": None,        # Phase 5 — 'success' | 'failed' | 'skipped'
    "last_auth_failure_reason": None,# Phase 5 — human-readable reason on failure
    "last_successful_greeting_whatsapp": None,
    "last_successful_greeting_email": None,
    "last_successful_crm_notification": None,
}

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

# Shared service instances (lightweight — stateless except config references)
_email_service = EmailService()
_whatsapp_service = WhatsAppService()

# Strong references to running background tasks to prevent garbage collection
_running_tasks: set[asyncio.Task] = set()

import collections
import time
from app.utils.comm_utils import normalize_phone

def _jid_to_phone(jid: str) -> str:
    if not jid:
        return ""
    if "@" in jid:
        return jid.split("@")[0]
    return jid

class UserMessageQueueManager:
    """
    Per-user message serialization queue with a global worker pool of exactly 4 workers.
    Ensures sequential processing of messages per user, while running multiple users concurrently.
    """
    def __init__(self):
        self._global_queue: Optional[asyncio.Queue] = None
        self._backlogs: dict[str, list] = collections.defaultdict(list)
        self._processing_users: set[str] = set()
        self._user_sequences: dict[str, int] = collections.defaultdict(int)
        self._latest_request_id: dict[str, str] = {}
        
        self._workers = []
        self.num_workers = 4
        
        # Metrics
        self.total_received = 0
        self.duplicate_count = 0
        self.dropped_messages = 0
        self.total_processed = 0
        
        self._enqueue_times = {}
        self._total_wait_time = 0.0
        self._wait_time_count = 0
        self._total_processing_time = 0.0
        self._processing_time_count = 0

    def start(self):
        """Start the background worker tasks."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._global_queue is None:
            self._global_queue = asyncio.Queue()
        if not self._workers:
            for i in range(self.num_workers):
                task = asyncio.create_task(self._worker_loop(i))
                self._workers.append(task)
                _running_tasks.add(task)
                task.add_done_callback(_running_tasks.discard)
            logger.info(f"Started {self.num_workers} global queue workers.")

    def register_inbound(self, user_key: str, request_id: str) -> int:
        """Assign monotonic sequence and record as latest request for user."""
        self._user_sequences[user_key] += 1
        seq = self._user_sequences[user_key]
        self._latest_request_id[user_key] = request_id
        return seq

    def is_latest_request(self, user_key: str, request_id: str) -> bool:
        """Check if request_id is the most recent inbound request for user."""
        latest = self._latest_request_id.get(user_key)
        return latest is None or latest == request_id

    def enqueue_message(self, user_key: str, message_coro, request_id: str):
        """Enqueue a message for processing."""
        self.total_received += 1
        enqueue_time = time.time()
        self._enqueue_times[request_id] = enqueue_time
        
        # Ensure workers are running
        if self._global_queue is None:
            self._global_queue = asyncio.Queue()
        if not self._workers:
            self.start()

        item = (message_coro, request_id, enqueue_time)
        
        if user_key in self._processing_users:
            self._backlogs[user_key].append(item)
            logger.info(f"[{request_id}] QUEUE_BACKLOGGED | user={user_key} | backlog_size={len(self._backlogs[user_key])}")
        else:
            self._processing_users.add(user_key)
            self._global_queue.put_nowait((user_key, item))
            logger.info(f"[{request_id}] QUEUE_ENQUEUED | user={user_key}")

    async def _worker_loop(self, worker_id: int):
        logger.info(f"Queue Worker {worker_id} started.")
        while True:
            try:
                user_key, item = await self._global_queue.get()
                coro, request_id, enqueue_time = item
                
                # Wait metrics
                wait_time = time.time() - enqueue_time
                self._total_wait_time += wait_time
                self._wait_time_count += 1
                
                logger.info(f"[{request_id}] TASK_STARTED | worker={worker_id} | user={user_key} | wait_time={wait_time:.3f}s")
                
                start_time = time.time()
                try:
                    await coro
                    logger.info(f"[{request_id}] TASK_COMPLETED | worker={worker_id} | user={user_key}")
                except Exception as e:
                    self.dropped_messages += 1
                    logger.error(
                        f"[{request_id}] TASK_FAILED | worker={worker_id} | user={user_key} | error={e}\n"
                        + traceback.format_exc()
                    )
                finally:
                    proc_time = time.time() - start_time
                    self._total_processing_time += proc_time
                    self._processing_time_count += 1
                    self.total_processed += 1
                    
                    self._enqueue_times.pop(request_id, None)
                    
                    # Backlog management for per-user serialization
                    backlog = self._backlogs[user_key]
                    if backlog:
                        next_item = backlog.pop(0)
                        self._global_queue.put_nowait((user_key, next_item))
                        logger.info(f"[{request_id}] QUEUE_NEXT_DEQUEUED | user={user_key} | backlog_remaining={len(backlog)}")
                    else:
                        self._processing_users.discard(user_key)
                        self._backlogs.pop(user_key, None)
                        
                    self._global_queue.task_done()
            except asyncio.CancelledError:
                logger.info(f"Queue Worker {worker_id} cancelled.")
                break
            except Exception as ge:
                logger.error(f"Worker {worker_id} loop error: {ge}")
                await asyncio.sleep(0.5)

    def stop(self):
        """Stop background worker tasks."""
        for task in self._workers:
            task.cancel()
            _running_tasks.discard(task)
        self._workers.clear()

    def get_metrics(self) -> dict:
        q_len = (self._global_queue.qsize() if self._global_queue else 0) + sum(len(b) for b in self._backlogs.values())
        oldest_wait = 0.0
        now = time.time()
        if self._enqueue_times:
            oldest_wait = now - min(self._enqueue_times.values())
            
        avg_wait = self._total_wait_time / self._wait_time_count if self._wait_time_count > 0 else 0.0
        avg_proc = self._total_processing_time / self._processing_time_count if self._processing_time_count > 0 else 0.0
        
        return {
            "queue_length": q_len,
            "oldest_message_wait_time_sec": oldest_wait,
            "average_wait_time_sec": avg_wait,
            "average_processing_time_sec": avg_proc,
            "dropped_messages_count": self.dropped_messages,
            "duplicate_count": self.duplicate_count,
            "total_received_count": self.total_received,
            "total_processed_count": self.total_processed,
            "active_users_processing": len(self._processing_users),
        }

_user_queue_manager: Optional[UserMessageQueueManager] = None
AI_WORKERS_READY = False


def initialize_user_queue_manager() -> UserMessageQueueManager:
    """Initialize and start the global user queue manager at application startup."""
    global _user_queue_manager, AI_WORKERS_READY
    if _user_queue_manager is None:
        _user_queue_manager = UserMessageQueueManager()
    _user_queue_manager.start()
    AI_WORKERS_READY = True
    logger.info("AI_WORKERS_READY | UserMessageQueueManager workers initialized and running")
    return _user_queue_manager


def get_user_queue_manager() -> UserMessageQueueManager:
    """Return the global UserMessageQueueManager instance."""
    global _user_queue_manager
    if _user_queue_manager is None:
        _user_queue_manager = UserMessageQueueManager()
    return _user_queue_manager




# ---------------------------------------------------------------------------
# DB session factory for background tasks
# ---------------------------------------------------------------------------

def _get_fresh_db() -> Session:
    """
    Create a fresh SQLAlchemy session for use inside background tasks.

    WHY THIS EXISTS
    ---------------
    FastAPI's Depends(get_db) yields a session that is closed by the
    generator's finally block when the HTTP request context ends — which
    happens BEFORE background tasks run.  Any background task that
    receives the request-scoped session and attempts a DB operation will
    get a closed/invalid connection.

    Background tasks must always call _get_fresh_db() and manage the
    session lifecycle themselves (open → use → close in finally).
    """
    return SessionLocal()


# ---------------------------------------------------------------------------
# Greeting WhatsApp message template
# ---------------------------------------------------------------------------

def _build_greeting_whatsapp(name: str, consultant_name: str = "Avy") -> str:
    """Build the greeting WhatsApp message corresponding to aa_freshlead_welcome_v1."""
    display_name = name.strip() if name and name.strip() else "there"
    consultant = consultant_name or "Avy"
    return (
        f"*Nationwide Data Engineering + GenAI Program*\n\n"
        f"Hi {display_name},\n\n"
        f"At Analytics Avenue, our team of Data Scientists, Data Engineers, and GenAI experts — who have worked with international brands across 11+ sectors — are committed to building the next generation of Data and AI professionals. 🌍\n\n"
        f"Through our nationwide Data Analytics, Data Engineering, and AI programs, we empower 150+ aspiring professionals every year to gain real opportunities in AI.\n\n"
        f"To know more about us: 👉 https://analyticsavenue.in\n\n"
        f"*Do you want to connect with our Chief Data Scientist Panel?*\n"
        f"Let us know here if you'd like to schedule a call! 😊\n\n"
        f"Regards,\n"
        f"{consultant} | Data Consultant\n"
        f"Analytics Avenue"
    )


# ---------------------------------------------------------------------------
# Background Task — unified concurrent runner (lead_created ONLY)
# ---------------------------------------------------------------------------

async def _run_lead_created_tasks(
    lead: NormalisedLead,
    db_lead_id: int,
    telecrm_svc: TeleCRMService,
    request_id: Optional[str] = None,
) -> None:
    """
    Sequential fallback runner when COMMUNICATION_QUEUE_ENABLED=False:
      1. Send internal CRM notification to Crm Testing immediately.
      2. Enroll lead in EmailPacingScheduler (T_ingest + 3 minutes).
      3. Only allow WhatsApp welcome if email is inapplicable/suppressed (never before email succeeds).
    """
    timestamp = datetime.now(tz=timezone.utc).isoformat()
    logger.info(
        "BACKGROUND_TASK_STARTED | "
        f"lead_id={lead.lead_id} | "
        f"event={lead.event_type} | "
        f"db_id={db_lead_id} | "
        f"tasks=crm_notification+sequential_onboarding | "
        f"timestamp={timestamp}"
    )

    db = _get_fresh_db()
    try:
        db_lead = crud.get_lead(db, db_lead_id)
        if db_lead and not getattr(db_lead, "historical_import", False):
            from app.services.onboarding_workflow import OnboardingWorkflow
            OnboardingWorkflow.start_lead_onboarding(
                db,
                db_lead,
                raw_payload=lead.raw_payload,
                request_id=request_id,
                trigger_source="telecrm_webhook_fallback",
            )
    except Exception:
        logger.error(f"FALLBACK_WORKFLOW_START_ERROR | lead_id={lead.lead_id}\n{traceback.format_exc()}")
    finally:
        db.close()

    await _task_crm_notification(lead, db_lead_id, "created", telecrm_svc, request_id)
    logger.info(
        f"BACKGROUND_TASK_COMPLETED | lead_id={lead.lead_id} | "
        f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
    )


async def _run_update_tasks(
    lead: NormalisedLead,
    db_lead_id: int,
    db_action: str,
    telecrm_svc: TeleCRMService,
    request_id: Optional[str] = None,
) -> None:
    """
    Run CRM notification and Status Automation Engine for non-lead_created events.
    """
    timestamp = datetime.now(tz=timezone.utc).isoformat()
    logger.info(
        "BACKGROUND_TASK_STARTED | "
        f"lead_id={lead.lead_id} | "
        f"event={lead.event_type} | "
        f"db_id={db_lead_id} | "
        f"tasks=crm_notification+status_automation | "
        f"timestamp={timestamp}"
    )
    # 1. CRM Notification
    try:
        await _task_crm_notification(lead, db_lead_id, db_action, telecrm_svc, request_id)
    except Exception:
        logger.error(
            "BACKGROUND_TASK_FAILED | "
            f"task=crm_notification | "
            f"lead_id={lead.lead_id} | "
            f"timestamp={datetime.now(tz=timezone.utc).isoformat()}\n"
            + traceback.format_exc()
        )

    # 2. Status Automation Engine (if status provided)
    if lead.status:
        db = _get_fresh_db()
        try:
            from app.services.status_automation_engine import StatusAutomationEngine
            StatusAutomationEngine.process_status_change(
                db,
                lead_id=db_lead_id,
                new_status=lead.status,
                source="telecrm_webhook",
            )
        except Exception:
            logger.error(
                "BACKGROUND_TASK_FAILED | "
                f"task=status_automation | "
                f"lead_id={lead.lead_id} | "
                f"timestamp={datetime.now(tz=timezone.utc).isoformat()}\n"
                + traceback.format_exc()
            )
        finally:
            db.close()



# ---------------------------------------------------------------------------
# Individual task coroutines
# ---------------------------------------------------------------------------

async def _task_crm_notification(
    lead: NormalisedLead,
    db_lead_id: int,
    action: str,
    telecrm_svc: TeleCRMService,
    request_id: Optional[str] = None,
) -> None:
    """
    Task 1 — Send CRM_NOTIFICATION to the Crm Testing group and broadcast via WebSocket.
    Runs for EVERY event type.  NEVER sends greeting/welcome messages.

    FIX BUG#1: Idempotency check — skip if already sent.
    FIX BUG#2: Mark notification_sent + update Notification.sent_to_whatsapp.
    NEW: Persist CommunicationEvent record for timeline.
    """
    from app.services.notification_router import (
        CRMNotificationType,
        resolve_crm_notification_group,
        get_notification_correlation_id,
        log_crm_routing,
    )
    notif_type = CRMNotificationType.NEW_LEAD if action == "created" or lead.event_type == "lead_created" else CRMNotificationType.LEAD_REPLY
    target_group = resolve_crm_notification_group(notif_type)
    cid = get_notification_correlation_id(notif_type, db_lead_id, suffix=request_id)
    log_crm_routing(notif_type, target_group, db_lead_id, cid)

    # ── FIX BUG#1: Idempotency check — use fresh DB session ───────────────
    db = _get_fresh_db()
    try:
        db_lead = crud.get_lead(db, db_lead_id)
        if db_lead is None:
            logger.error(
                f"CRM_NOTIFICATION_SKIPPED | reason=lead_not_in_db | "
                f"db_id={db_lead_id} | lead_id={lead.lead_id}"
            )
            return

        if db_lead.notification_sent:
            logger.info(
                f"CRM_NOTIFICATION_SKIPPED | reason=already_sent | "
                f"lead_id={lead.lead_id} | event={lead.event_type}"
            )
            return

        # For new leads queued in LeadGroupNotificationQueue, prefer durable LeadNotificationScheduler
        if notif_type == CRMNotificationType.NEW_LEAD:
            pending_nq = (
                db.query(models.LeadGroupNotificationQueue)
                .filter(
                    models.LeadGroupNotificationQueue.lead_id == db_lead_id,
                    models.LeadGroupNotificationQueue.status == "PENDING",
                )
                .order_by(models.LeadGroupNotificationQueue.id.desc())
                .first()
            )
            if pending_nq:
                from app.services.lead_notification_scheduler import get_lead_notification_scheduler
                dispatched_ok = await get_lead_notification_scheduler().dispatch_for_lead_now(db_lead_id)
                if dispatched_ok:
                    notif_record = (
                        db.query(models.Notification)
                        .filter(models.Notification.type == lead.event_type)
                        .order_by(models.Notification.created_at.desc())
                        .first()
                    )
                    if notif_record and not notif_record.sent_to_whatsapp:
                        crud.update_notification_whatsapp_status(db, notif_record.id)
                    _webhook_health["last_successful_crm_notification"] = datetime.now(tz=timezone.utc).isoformat()
                return

        # ── Fallback / update CRM notification ────────────────────────────
        try:
            success = await telecrm_svc.send_whatsapp_notification(lead, request_id=request_id)
            if success:
                # FIX BUG#1: Mark notification_sent for idempotency
                crud.mark_notification_sent(db, db_lead_id)

                # FIX BUG#2: Update related Notification record's sent_to_whatsapp flag
                notif_record = (
                    db.query(models.Notification)
                    .filter(
                        models.Notification.type == lead.event_type
                    )
                    .order_by(models.Notification.created_at.desc())
                    .first()
                )
                if notif_record and not notif_record.sent_to_whatsapp:
                    crud.update_notification_whatsapp_status(db, notif_record.id)

                # NEW: Persist CommunicationEvent for timeline
                _now = datetime.now(tz=timezone.utc).isoformat()
                try:
                    crud.create_communication_event(
                        db,
                        schemas.CommunicationEventCreate(
                            lead_id=db_lead_id,
                            channel="crm_group",
                            message_type="CRM_NOTIFICATION",
                            recipient=target_group,
                            message=(
                                f"{lead.event_type.replace('_', ' ').title()}: "
                                f"{lead.name or lead.lead_id} | "
                                f"{'Phone: ' + lead.phone if lead.phone else 'no phone'}"
                            ),
                            delivery_status="sent",
                        ),
                    )
                except Exception:
                    logger.warning(
                        f"CRM_NOTIFICATION_EVENT_PERSIST_FAILED | lead_id={lead.lead_id}\n"
                        + traceback.format_exc()
                    )

                # Update health state
                _webhook_health["last_successful_crm_notification"] = _now

                logger.info(
                    "CRM_NOTIFICATION_SENT | "
                    f"lead_id={lead.lead_id} | "
                    f"event={lead.event_type} | "
                    f"db_id={db_lead_id} | "
                    f"notification_sent=True | "
                    f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                )
            else:
                logger.error(
                    "CRM_NOTIFICATION_FAILED | "
                    f"lead_id={lead.lead_id} | "
                    f"event={lead.event_type} | "
                    "reason=send_returned_false"
                )
        except Exception:
            logger.error(
                "CRM_NOTIFICATION_FAILED | "
                f"lead_id={lead.lead_id} | "
                f"event={lead.event_type} | "
                f"timestamp={datetime.now(tz=timezone.utc).isoformat()}\n"
                + traceback.format_exc()
            )
    finally:
        db.close()

    # WebSocket broadcast (independent of notification success, uses own try/except)
    try:
        await manager.send_lead_update(db_lead_id, action, lead.to_dict())
    except Exception:
        logger.error(
            f"WebSocket broadcast failed for lead_id={lead.lead_id}:\n"
            + traceback.format_exc()
        )


async def _task_greeting_whatsapp(
    lead: NormalisedLead,
    db_lead_id: int,
    request_id: Optional[str] = None,
) -> None:
    """
    Task 2 — Send one-time greeting WhatsApp to the lead's personal number.

    Creates its own fresh DB session.  Checks idempotency flag before sending.
    Only called for lead_created events.
    """
    timestamp = datetime.now(tz=timezone.utc).isoformat()

    # ── Idempotency check requires DB — create a fresh session ──────────
    db = _get_fresh_db()
    try:
        db_lead = crud.get_lead(db, db_lead_id)
        if db_lead is None:
            logger.error(
                f"[{request_id}] WELCOME_WHATSAPP_SKIPPED | reason=lead_not_in_db | "
                f"db_id={db_lead_id} | lead_id={lead.lead_id}"
            )
            return

        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.info(
                f"[{request_id}] WELCOME_WHATSAPP_SKIPPED | reason=outbound_automation_disabled | "
                f"lead_id={lead.lead_id}"
            )
            return

        # GAP-6: Defense-in-depth — historical leads must never receive automated outreach
        # even through the legacy fallback path (COMMUNICATION_QUEUE_ENABLED=False).
        if getattr(db_lead, "historical_import", False):
            logger.info(
                f"[{request_id}] WELCOME_WHATSAPP_SKIPPED | reason=historical_import | "
                f"lead_id={lead.lead_id} | phone={lead.phone}"
            )
            return

        from app.services.consent_service import evaluate_lead_consent
        consent_res = evaluate_lead_consent(db, db_lead, "whatsapp", lead_id=db_lead_id)
        if not consent_res.allowed:
            logger.info(
                f"[{request_id}] WELCOME_WHATSAPP_SKIPPED | reason={consent_res.reason} | "
                f"lead_id={lead.lead_id}"
            )
            return

        if db_lead.welcome_whatsapp_sent:
            logger.info(
                f"[{request_id}] WELCOME_WHATSAPP_SKIPPED | reason=already_sent | "
                f"lead_id={lead.lead_id} | phone={lead.phone}"
            )
            return

        if not lead.phone:
            logger.info(
                f"[{request_id}] WELCOME_WHATSAPP_SKIPPED | reason=no_phone_number | "
                f"lead_id={lead.lead_id}"
            )
            return

        # ── Send greeting via MetaTemplateRegistry ────────────────────────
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
                f"[{request_id}] WELCOME_WHATSAPP_SKIPPED | reason=template_preflight_failed | "
                f"detail={preflight_reason} | lead_id={lead.lead_id}"
            )
            return

        consultant_name = tmpl_params[1] if len(tmpl_params) > 1 else ""
        greeting_msg = _build_greeting_whatsapp(lead.name, consultant_name)
        try:
            from app.services.outbound_queue import get_outbound_queue, QueuePriority
            payload = {
                "phone": lead.phone,
                "message": greeting_msg,
                "welcome_whatsapp": True,
                "lead_id": db_lead_id,
                "template_name": template_name,
                "template_params": tmpl_params,
                "language_code": lang_code,
                "message_version": "1.0",
                "message_type": "template",
            }
            get_outbound_queue().push("whatsapp", payload, request_id, priority=QueuePriority.WELCOME_WHATSAPP)
            _webhook_health["last_successful_greeting_whatsapp"] = timestamp
            logger.info(
                f"[{request_id}] WELCOME_WHATSAPP_QUEUED | "
                f"lead_id={lead.lead_id} | "
                f"phone={lead.phone} | "
                f"template={template_name} | "
                f"params={tmpl_params}"
            )
        except Exception:
            logger.error(
                f"[{request_id}] WHATSAPP_FAILED | "
                f"lead_id={lead.lead_id} | "
                f"phone={lead.phone} | "
                f"timestamp={timestamp}\n"
                + traceback.format_exc()
            )

    finally:
        db.close()


async def _task_greeting_email(
    lead: NormalisedLead,
    db_lead_id: int,
    request_id: Optional[str] = None,
) -> None:
    """
    Task 3 — Send one-time welcome email to the lead's email address.

    Creates its own fresh DB session.  Checks idempotency flag before sending.
    Only called for lead_created events.
    """
    timestamp = datetime.now(tz=timezone.utc).isoformat()

    # ── Idempotency check requires DB — create a fresh session ──────────
    db = _get_fresh_db()
    try:
        db_lead = crud.get_lead(db, db_lead_id)
        if db_lead is None:
            logger.error(
                f"[{request_id}] WELCOME_EMAIL_SKIPPED | reason=lead_not_in_db | "
                f"db_id={db_lead_id} | lead_id={lead.lead_id}"
            )
            return

        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.info(
                f"[{request_id}] WELCOME_EMAIL_SKIPPED | reason=outbound_automation_disabled | "
                f"lead_id={lead.lead_id}"
            )
            return

        if getattr(db_lead, "historical_import", False):
            logger.info(
                f"[{request_id}] WELCOME_EMAIL_SKIPPED | reason=historical_import | "
                f"lead_id={lead.lead_id}"
            )
            return

        from app.services.consent_service import evaluate_lead_consent
        consent_res = evaluate_lead_consent(db, db_lead, "email", lead_id=db_lead_id)
        if not consent_res.allowed:
            logger.info(
                f"[{request_id}] WELCOME_EMAIL_SKIPPED | reason={consent_res.reason} | "
                f"lead_id={lead.lead_id}"
            )
            return

        from app.services.onboarding_workflow import OnboardingWorkflow
        if OnboardingWorkflow.is_closed_or_handoff(db_lead):
            logger.info(
                f"[{request_id}] WELCOME_EMAIL_SKIPPED | reason=closed_or_handoff | "
                f"lead_id={lead.lead_id}"
            )
            return

        if db_lead.welcome_email_sent or OnboardingWorkflow._has_existing_email_send_or_queue(db, db_lead):
            logger.info(
                f"[{request_id}] WELCOME_EMAIL_SKIPPED | reason=already_sent_or_queued | "
                f"lead_id={lead.lead_id} | email={lead.email}"
            )
            return

        from app.utils.comm_utils import validate_email
        if not lead.email or not validate_email(lead.email):
            logger.info(
                f"[{request_id}] WELCOME_EMAIL_SKIPPED | reason=no_or_invalid_email_address | "
                f"lead_id={lead.lead_id}"
            )
            return

        # ── Route through EmailPacingScheduler (never bypass 3-minute pacing) ──
        try:
            from app.services.email_pacing_scheduler import get_email_pacing_scheduler
            entry = get_email_pacing_scheduler().enqueue_lead(
                db_lead_id,
                request_id or f"webhook_email_{db_lead_id}",
            )
            if entry is not None:
                logger.info(
                    f"[{request_id}] WELCOME_EMAIL_PACING_ENQUEUED | "
                    f"lead_id={lead.lead_id} | email={lead.email} | status={entry.status}"
                )
        except Exception:
            logger.error(
                f"[{request_id}] EMAIL_ENQUEUE_FAILED | "
                f"lead_id={lead.lead_id} | "
                f"email={lead.email} | "
                f"timestamp={timestamp}\n"
                + traceback.format_exc()
            )

    finally:
        db.close()


# ---------------------------------------------------------------------------
# POST /webhooks/telecrm  — main TeleCRM Async webhook receiver
# ---------------------------------------------------------------------------

@router.post(
    "/telecrm",
    summary="TeleCRM Async Event Webhook",
    description=(
        "Receives push events from TeleCRM (lead_created, lead_updated, "
        "lead_assigned, status_changed, followup_added, note_added, "
        "call_logged, email_sent, lead_deleted, and any future types). "
        "Authentication is via HMAC-SHA256 signature or access-token header."
    ),
    status_code=status.HTTP_200_OK,
)
async def telecrm_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Entry point for all TeleCRM Async webhook events.

    The endpoint ALWAYS returns 200 to acknowledge receipt even when
    processing fails internally — TeleCRM will retry on non-2xx responses,
    which could cause duplicate processing.  Errors are logged with full
    tracebacks.

    Background tasks dispatched:
      ALL events  : _run_update_tasks()   → CRM group notification
      lead_created: _run_lead_created_tasks() → CRM notification + email + WhatsApp (concurrent)

    IMPORTANT: background tasks create their OWN fresh DB sessions.
    The request-scoped `db` session is ONLY used for the synchronous
    DB upsert before the response is returned.
    """
    import uuid
    request_id = f"wh_{uuid.uuid4().hex[:12]}"

    # ================================================================== #
    # PHASE 4 — FORENSIC RAW ENTRY LOG (pre-auth, pre-body)              #
    # This is the ABSOLUTE FIRST line of the handler.                    #
    # Proves whether TeleCRM is calling the URL at all.                  #
    # ================================================================== #
    _phase1_ts = datetime.now(tz=timezone.utc).isoformat()
    _remote_ip = (
        request.headers.get("x-forwarded-for", "")
        or request.headers.get("x-real-ip", "")
        or (request.client.host if request.client else "unknown")
    )
    _sensitive_hdrs = {
        "authorization", "x-api-key", "cookie", "set-cookie",
        "proxy-authorization", "x-auth-token", "x-telecrm-token",
        "x-webhook-token", "x-hub-signature", "x-hub-signature-256",
        "x-telecrm-signature",
    }
    _auth_hdr_lower = (getattr(settings, "TELECRM_AUTH_HEADER_NAME", "") or "").lower()
    if _auth_hdr_lower:
        _sensitive_hdrs.add(_auth_hdr_lower)
    _redacted_headers = {
        k: ("[REDACTED]" if k.lower() in _sensitive_hdrs else v)
        for k, v in request.headers.items()
    }
    logger.info(
        "\n" + "=" * 70 + "\n"
        "PHASE4_WEBHOOK_HIT — Request received BEFORE any processing\n"
        f"  TIMESTAMP   : {_phase1_ts}\n"
        f"  REMOTE_IP   : {_remote_ip}\n"
        f"  METHOD      : {request.method}\n"
        f"  URL         : {request.url}\n"
        "  HEADERS     :\n"
        + "\n".join(f"    {k}: {v}" for k, v in _redacted_headers.items())
        + "\n" + "=" * 70
    )

    # ------------------------------------------------------------------ #
    # 1. Read raw body (needed for HMAC validation before JSON parsing)   #
    # ------------------------------------------------------------------ #
    raw_body: bytes = await request.body()

    # Phase 4 — Log body metadata without dumping raw PII payloads
    logger.info(f"PHASE4_BODY_READ | request_id={request_id} | bytes={len(raw_body)}")

    # Normalise headers to lowercase for consistent access
    headers_lower: Dict[str, str] = {k.lower(): v for k, v in request.headers.items()}

    # ── RAW_WEBHOOK_RECEIVED structured log ──────────────────────────────────
    global _webhook_health
    body_preview = raw_body.decode("utf-8", errors="replace")[:500]
    import json as _json
    try:
        _raw_payload = _json.loads(raw_body)
        _raw_event = (
            _raw_payload.get("eventName")
            or _raw_payload.get("event")
            or _raw_payload.get("eventType")
            or _raw_payload.get("type")
            or "<not found>"
        )
    except Exception:
        _raw_event = "<parse error>"

    # Update health tracking state (Phase 3 + 4)
    _now_ts = datetime.now(tz=timezone.utc).isoformat()
    _webhook_health["last_webhook_received"] = _now_ts
    _webhook_health["last_remote_ip"] = _remote_ip
    _webhook_health["last_event_type"] = _raw_event

    # ── Phase 5 — Token/auth header metadata log (secrets redacted) ──
    _auth_header_name = settings.TELECRM_AUTH_HEADER_NAME.lower()
    _received_token = headers_lower.get(_auth_header_name, "")
    _expected_token = settings.TELECRM_ACCESS_TOKEN
    _token_length_match = len(_received_token) == len(_expected_token) if _expected_token else None
    _hmac_secret_set = bool(settings.TELECRM_WEBHOOK_SECRET)

    logger.info(
        "PHASE5_AUTH_INSPECT | "
        f"header_name={_auth_header_name!r} | "
        f"received_present={bool(_received_token)} | "
        f"expected_configured={bool(_expected_token)} | "
        f"lengths_match={_token_length_match} | "
        f"hmac_secret_set={_hmac_secret_set}"
    )

    logger.info(
        "WEBHOOK_RECEIVED | "
        f"request_id={request_id} | "
        f"method={request.method} | "
        f"url={request.url} | "
        f"remote_ip={_remote_ip} | "
        f"event={_raw_event!r} | "
        f"body_bytes={len(raw_body)} | "
        f"content-type={headers_lower.get('content-type', 'N/A')} | "
        f"auth-header-present={bool(_received_token)}"
    )

    # ------------------------------------------------------------------ #
    # 2. Guard — is TeleCRM integration enabled?                          #
    # ------------------------------------------------------------------ #
    if not settings.TELECRM_ENABLED:
        logger.info("TeleCRM integration is disabled (TELECRM_ENABLED=false). Ignoring event.")
        return {"status": "ignored", "reason": "telecrm_disabled"}

    telecrm_svc = TeleCRMService()

    # ------------------------------------------------------------------ #
    # 3. Authenticate the request                                         #
    # ------------------------------------------------------------------ #
    is_authentic: bool
    if settings.TELECRM_WEBHOOK_SECRET:
        is_authentic = telecrm_svc.validate_webhook_signature(headers_lower, raw_body)
    else:
        is_authentic = telecrm_svc.validate_webhook_token(headers_lower)

    if not is_authentic:
        _auth_failure_reason = (
            "Webhook credential validation failed"
            if (_expected_token or _hmac_secret_set) else
            "No TELECRM_ACCESS_TOKEN or TELECRM_WEBHOOK_SECRET configured"
        )
        _webhook_health["last_auth_result"] = "failed"
        _webhook_health["last_auth_failure_reason"] = _auth_failure_reason
        logger.warning(
            "WEBHOOK_AUTH_FAILED | "
            f"reason={_auth_failure_reason} | "
            f"header_name={_auth_header_name} | "
            f"received_present={bool(_received_token)} | "
            f"expected_configured={bool(_expected_token)} | "
            f"lengths_match={_token_length_match}"
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook authentication failed.",
        )

    _webhook_health["last_auth_result"] = "success"
    _webhook_health["last_auth_failure_reason"] = None
    logger.info("WEBHOOK_AUTH_SUCCESS | request authenticated")

    # ------------------------------------------------------------------ #
    # 4. Parse JSON payload                                               #
    # ------------------------------------------------------------------ #
    try:
        payload: Dict[str, Any] = await request.json()
    except Exception:
        logger.error(
            "Failed to parse TeleCRM webhook body as JSON:\n" + traceback.format_exc()
        )
        return {"status": "error", "reason": "invalid_json"}

    logger.debug(f"Parsed TeleCRM payload keys: {list(payload.keys())}")

    # ------------------------------------------------------------------ #
    # 5. Normalise payload into NormalisedLead                           #
    # ------------------------------------------------------------------ #
    lead: NormalisedLead | None = telecrm_svc.normalise_payload(payload)

    if lead is None:
        logger.warning(
            "EVENT_IGNORED | reason=payload_normalisation_failed | "
            "cannot process event (missing lead_id). Full payload logged above."
        )
        return {"status": "skipped", "reason": "no_lead_id"}

    logger.info(
        "EVENT_DETECTED | "
        f"event_type={lead.event_type!r} | "
        f"lead_id={lead.lead_id} | "
        f"phone={mask_phone(lead.phone) if lead.phone else None!r} | "
        f"email={mask_email(lead.email) if lead.email else None!r}"
    )
    # Update health state with lead_id
    _webhook_health["last_lead_id"] = lead.lead_id

    # ------------------------------------------------------------------ #
    # 6. Persist / update lead in database (with concurrent webhook lock) #
    # ------------------------------------------------------------------ #
    from sqlalchemy.exc import IntegrityError
    from app.utils.lock_manager import DBLockManager

    ingest_lock_key = f"telecrm_ingest_{lead.lead_id}"
    ingest_locked = await DBLockManager.acquire_job_lock(
        db, ingest_lock_key, ttl_seconds=60, timeout_seconds=5
    )
    try:
        existing_lead = crud.get_lead_by_external_id(db, lead.lead_id)

        if not existing_lead:
            _sync_db = _get_fresh_db()
            try:
                sync_state = crud.get_sync_state(_sync_db)
                _sync_completed = sync_state.initial_sync_completed if sync_state else False
                _lock_state = getattr(sync_state, "lock_state", "LIVE_MODE") if sync_state else "LIVE_MODE"
                _is_live_mode = _sync_completed and (_lock_state == "LIVE_MODE")
            finally:
                _sync_db.close()

            lead_create = schemas.LeadCreate(
                lead_id=lead.lead_id,
                name=lead.name or None,
                phone=lead.phone or None,
                email=lead.email or None,
                status=lead.status or "new",
                source=lead.source or "telecrm",
                source_normalized=getattr(lead, "source_normalized", None),
                fb_campaign_id=getattr(lead, "fb_campaign_id", None),
                fb_ad_id=getattr(lead, "fb_ad_id", None),
                fb_form_id=getattr(lead, "fb_form_id", None),
                source_timestamp=getattr(lead, "source_timestamp", None),
                permission_evidence=getattr(lead, "permission_evidence", None),
                data=lead.to_dict(),
            )
            try:
                if not _is_live_mode:
                    db_lead = crud.create_historical_lead(db, lead_create)
                    db_action = "created_historical"
                    logger.info(
                        "LEAD_CREATED_HISTORICAL_VIA_WEBHOOK | "
                        f"db_id={db_lead.id} | lead_id={lead.lead_id} | "
                        f"phone={mask_phone(lead.phone) if lead.phone else None} | "
                        f"reason=sync_or_lock_in_progress | lock_state={_lock_state} | "
                        f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                    )
                else:
                    db_lead = crud.create_lead(db, lead_create)
                    db_action = "created"
                    if not getattr(db_lead, "historical_import", False):
                        from app.services.consent_service import ConsentService
                        consent_payload = dict(lead.raw_payload) if isinstance(lead.raw_payload, dict) else {}
                        if isinstance(payload, dict):
                            for ck in (
                                "email_consent", "email_opt_in", "email_optin", "opt_in_email",
                                "whatsapp_consent", "whatsapp_opt_in", "whatsapp_optin", "opt_in_whatsapp",
                                "wa_consent", "wa_opt_in", "wa_optin",
                                "marketing_consent", "consent", "consented_channels",
                                "opted_out", "marketing_opted_out",
                                "email_consent_source", "email_consent_timestamp", "email_consent_at",
                                "email_revoked_at", "email_permission_text",
                                "whatsapp_consent_source", "whatsapp_consent_timestamp", "whatsapp_consent_at",
                                "wa_consent_source", "wa_consent_timestamp", "wa_consent_at",
                                "whatsapp_revoked_at", "wa_revoked_at", "whatsapp_permission_text",
                                "consent_source", "consent_timestamp", "consent_given_at", "revoked_at",
                                "email_consent_evidence", "whatsapp_consent_evidence", "consent_evidence",
                                "field_data", "form_fields", "custom_fields", "form_data",
                                "fb_campaign_id", "fb_ad_id", "fb_form_id", "leadgen_form_id", "form_id",
                                "leadgen_created_time", "form_submitted_at", "source_timestamp",
                            ):
                                if ck in payload and ck not in consent_payload:
                                    consent_payload[ck] = payload[ck]
                        ConsentService.sync_explicit_consent_from_payload(db, db_lead, consent_payload)
                        try:
                            ConsentService.create_consent_capture_link(db, db_lead.id)
                        except Exception as link_err:
                            logger.warning(f"[{request_id}] CONSENT_LINK_CREATE_WARN | lead_id={db_lead.id} | err={link_err}")
                    logger.info(
                        "LEAD_CREATED_DB | "
                        f"db_id={db_lead.id} | "
                        f"lead_id={lead.lead_id} | "
                        f"phone={mask_phone(lead.phone) if lead.phone else None} | "
                        f"email={mask_email(lead.email) if lead.email else None} | "
                        f"event_type={lead.event_type} | "
                        f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
                    )

                notification = schemas.NotificationBase(
                    type=lead.event_type,
                    title=f"New Lead: {lead.name or lead.lead_id}",
                    message=(
                        f"TeleCRM event '{lead.event_type}' — "
                        f"Lead {lead.name or lead.lead_id} "
                        f"({'phone: ' + lead.phone if lead.phone else 'no phone'})"
                    ),
                    data=lead.to_dict(),
                )
                crud.create_notification(db, notification)
            except IntegrityError:
                db.rollback()
                existing_lead = crud.get_lead_by_external_id(db, lead.lead_id)
                if not existing_lead:
                    raise
                db_lead = existing_lead
                db_action = "updated"
                logger.info(
                    "LEAD_CONCURRENT_WEBHOOK_DEDUPED | "
                    f"db_id={db_lead.id} | lead_id={lead.lead_id} | request_id={request_id}"
                )
        else:
            # --- Update existing lead (preserves prior explicit consent evidence & revocations) ---
            from app.services.consent_service import ConsentService
            from app.utils.comm_utils import extract_source_and_permission_metadata

            incoming_raw = dict(lead.raw_payload) if isinstance(lead.raw_payload, dict) else {}
            if isinstance(payload, dict):
                for ck in (
                    "email_consent", "email_opt_in", "email_optin", "opt_in_email",
                    "whatsapp_consent", "whatsapp_opt_in", "whatsapp_optin", "opt_in_whatsapp",
                    "wa_consent", "wa_opt_in", "wa_optin",
                    "marketing_consent", "consent", "consented_channels",
                    "opted_out", "marketing_opted_out",
                    "email_consent_source", "email_consent_timestamp", "email_consent_at",
                    "email_revoked_at", "email_permission_text",
                    "whatsapp_consent_source", "whatsapp_consent_timestamp", "whatsapp_consent_at",
                    "wa_consent_source", "wa_consent_timestamp", "wa_consent_at",
                    "whatsapp_revoked_at", "wa_revoked_at", "whatsapp_permission_text",
                    "consent_source", "consent_timestamp", "consent_given_at", "revoked_at",
                    "email_consent_evidence", "whatsapp_consent_evidence", "consent_evidence",
                    "field_data", "form_fields", "custom_fields", "form_data",
                    "fb_campaign_id", "fb_ad_id", "fb_form_id", "leadgen_form_id", "form_id",
                    "leadgen_created_time", "form_submitted_at", "source_timestamp",
                ):
                    if ck in payload and ck not in incoming_raw:
                        incoming_raw[ck] = payload[ck]

            existing_inner = existing_lead.data if isinstance(existing_lead.data, dict) else None
            if (
                isinstance(existing_inner, dict)
                and isinstance(existing_inner.get("raw_payload"), dict)
                and "fields" not in existing_inner
                and "consent" not in existing_inner
            ):
                existing_inner = existing_inner["raw_payload"]

            merged_raw = ConsentService.merge_preserving_consent_data(existing_inner, incoming_raw)
            src_meta = extract_source_and_permission_metadata(
                lead.source or existing_lead.source,
                merged_raw if isinstance(merged_raw, dict) else incoming_raw,
            )
            src_ts_val = getattr(lead, "source_timestamp", None)
            if src_ts_val is None and src_meta.get("source_timestamp"):
                try:
                    src_ts_val = datetime.fromisoformat(str(src_meta["source_timestamp"]).replace("Z", "+00:00"))
                except Exception:
                    src_ts_val = None

            lead_dict_merged = lead.to_dict()
            lead_dict_merged["raw_payload"] = merged_raw if isinstance(merged_raw, dict) else incoming_raw

            update_fields: Dict[str, Any] = {}
            if lead.name:
                update_fields["name"] = lead.name
            if lead.phone:
                update_fields["phone"] = lead.phone
            if lead.email:
                update_fields["email"] = lead.email
            if lead.status:
                update_fields["status"] = lead.status
            if lead.source:
                update_fields["source"] = lead.source
            update_fields["source_normalized"] = getattr(lead, "source_normalized", None) or src_meta.get("source_normalized") or existing_lead.source_normalized
            update_fields["fb_campaign_id"] = getattr(lead, "fb_campaign_id", None) or src_meta.get("fb_campaign_id") or existing_lead.fb_campaign_id
            update_fields["fb_ad_id"] = getattr(lead, "fb_ad_id", None) or src_meta.get("fb_ad_id") or existing_lead.fb_ad_id
            update_fields["fb_form_id"] = getattr(lead, "fb_form_id", None) or src_meta.get("fb_form_id") or existing_lead.fb_form_id
            update_fields["source_timestamp"] = existing_lead.source_timestamp or src_ts_val
            update_fields["permission_evidence"] = src_meta.get("permission_evidence") or existing_lead.permission_evidence
            update_fields["data"] = lead_dict_merged

            db_lead = crud.update_lead(db, existing_lead.id, update_fields)
            db_action = "updated"
            if not getattr(db_lead, "historical_import", False):
                ConsentService.sync_explicit_consent_from_payload(
                    db, db_lead, merged_raw if isinstance(merged_raw, dict) else incoming_raw
                )
            logger.info(
                "LEAD_UPDATED_DB | "
                f"db_id={existing_lead.id} | "
                f"lead_id={lead.lead_id} | "
                f"event_type={lead.event_type} | "
                f"timestamp={datetime.now(tz=timezone.utc).isoformat()}"
            )

    except Exception:
        logger.error(
            f"LEAD_DB_FAILED | lead_id={lead.lead_id}:\n"
            + traceback.format_exc()
        )
        return {
            "status": "error",
            "reason": "database_failure",
            "lead_id": lead.lead_id,
        }
    finally:
        if ingest_locked:
            DBLockManager.release_job_lock(db, ingest_lock_key)

    # ------------------------------------------------------------------ #
    # 7. Dispatch background tasks                                        #
    #                                                                     #
    # lead_created → _run_lead_created_tasks()                           #
    #   Runs 3 concurrent tasks via asyncio.gather():                     #
    #     • CRM group notification                                        #
    #     • Greeting WhatsApp to lead's phone                            #
    #     • Welcome email to lead's email                                 #
    #                                                                     #
    # All other events → _run_update_tasks()                             #
    #   Runs CRM group notification only.                                 #
    #                                                                     #
    # IMPORTANT: Background tasks create FRESH DB sessions internally.   #
    # The request-scoped `db` is NOT passed to background tasks.         #
    # ------------------------------------------------------------------ #

    db_lead_id = db_lead.id  # capture ID before session potentially closes

    if lead.event_type == "lead_created":
        if db_action == "created_historical" or getattr(db_lead, "historical_import", False):
            logger.info(
                "COMMUNICATION_QUEUE_SKIPPED_HISTORICAL | "
                f"lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"reason=initial_sync_in_progress"
            )
        elif db_action == "updated":
            logger.info(
                "DUPLICATE_LEAD_CREATED_WEBHOOK_IGNORED | "
                f"lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"reason=lead_already_exists | request_id={request_id}"
            )
        elif settings.COMMUNICATION_QUEUE_ENABLED:
            from app.services.onboarding_workflow import OnboardingWorkflow
            onb_res = OnboardingWorkflow.start_lead_onboarding(
                db,
                db_lead,
                raw_payload=lead.raw_payload,
                request_id=request_id,
                trigger_source="telecrm_webhook",
            )
            # Fire immediate internal CRM group notification cleanly (idempotent & lock-guarded)
            background_tasks.add_task(
                _task_crm_notification,
                lead,
                db_lead_id,
                db_action,
                telecrm_svc,
                request_id,
            )
            logger.info(
                "SEQUENTIAL_ONBOARDING_STARTED | "
                f"lead_id={lead.lead_id} | db_id={db_lead_id} | "
                f"stage={onb_res.get('workflow_stage')} | email_scheduled={onb_res.get('email_scheduled')} | "
                f"whatsapp_scheduled={onb_res.get('whatsapp_scheduled')} | request_id={request_id}"
            )
        else:
            background_tasks.add_task(
                _run_lead_created_tasks,
                lead,
                db_lead_id,
                telecrm_svc,
                request_id,
            )
            logger.info(
                "CRM_NOTIFICATION_TRIGGERED | "
                f"lead_id={lead.lead_id} | "
                f"tasks=crm_notification+sequential_onboarding | "
                f"email={mask_email(lead.email) if lead.email else 'N/A'} | "
                f"phone={mask_phone(lead.phone) if lead.phone else 'N/A'} | "
                f"request_id={request_id}"
            )

    else:
        background_tasks.add_task(
            _run_update_tasks,
            lead,
            db_lead_id,
            db_action,
            telecrm_svc,
            request_id,
        )
        logger.info(
            "CRM_NOTIFICATION_TRIGGERED | "
            f"event={lead.event_type} | "
            f"lead_id={lead.lead_id} | "
            f"tasks=crm_notification_only | "
            f"request_id={request_id}"
        )

    logger.info(
        f"WEBHOOK_PROCESSED | lead_id={lead.lead_id} "
        f"db_id={db_lead.id} action={db_action} event={lead.event_type}"
    )

    return {
        "status": "success",
        "event_type": lead.event_type,
        "lead_id": lead.lead_id,
        "action": db_action,
    }


# ---------------------------------------------------------------------------
# POST /webhooks/whatsapp/incoming  — inbound WhatsApp messages
# ---------------------------------------------------------------------------

@router.post(
    "/whatsapp/incoming",
    summary="Incoming WhatsApp Message",
    description=(
        "Receives inbound WhatsApp messages from the bridge, processes "
        "with AI, and replies to the SENDER'S personal number. "
        "AI responses are NEVER sent to the Crm Testing group. "
        "Group messages are rejected immediately at this layer."
    ),
)
async def whatsapp_incoming(
    request: Request,
) -> Dict[str, str]:
    """Handle incoming WhatsApp messages from the bridge.

    CRITICAL FIX — DB SESSION ISOLATION
    ------------------------------------
    This endpoint previously used background_tasks.add_task() with
    Depends(get_db).  FastAPI closes the request-scoped DB session BEFORE
    background tasks run — causing every process_incoming_message() call to
    crash silently at the lead lookup stage (closed SQLAlchemy connection).

    Fix: Use asyncio.create_task() so the coroutine runs in the same event
    loop.  MessageHandler.process_incoming_message() creates its OWN fresh
    SessionLocal() and manages its own session lifecycle.  The request-scoped
    db is NOT used at all in this endpoint.

    LAYER 2 — GROUP PROTECTION (Defense-in-Depth, second gate)
    -----------------------------------------------------------
    Even if the bridge mistakenly forwards a group message, this endpoint
    checks the ``isGroup`` field and drops it before scheduling any
    background work.  No AI pipeline runs. No database writes occur.
    """
    _recv_ts = datetime.now(tz=timezone.utc).isoformat()

    try:
        data: Dict[str, Any] = await request.json()
        message: str = data.get("message", "").strip()
        from_number: str = data.get("from", "").strip()
        sender: str = data.get("sender", "unknown")
        timestamp: str = data.get("timestamp", _recv_ts)
        message_id: str = data.get("message_id", "").strip()

        # ── LID Identity Resolution fields (forwarded by bridge) ────────────
        resolved_phone: str = data.get("phone", "").strip()
        raw_lid: str = data.get("lid", "").strip()
        resolve_method: str = data.get("resolve_method", "unknown")

        # Generate Request ID for trace logs
        import uuid
        request_id = f"wa_{message_id}" if message_id else f"req_{uuid.uuid4().hex[:12]}"

        logger.info(f"[{request_id}] [WEBHOOK_RECEIVED] | timestamp={_recv_ts} | from={from_number} | message_id={message_id}")

        # ── Forensic entry log ──────────────────────────────────────────────
        logger.info(
            "\n" + "─" * 60 + "\n"
            f"[{request_id}] MESSAGE_RECEIVED | Layer 2 — Webhook Entry\n"
            f"  timestamp      : {_recv_ts}\n"
            f"  from           : {from_number}\n"
            f"  message_id     : {message_id}\n"
            f"  phone          : {resolved_phone or 'NOT_RESOLVED'}\n"
            f"  lid            : {raw_lid or 'N/A'}\n"
            f"  resolve_method : {resolve_method}\n"
            f"  sender         : {sender}\n"
            f"  msg_preview    : {message[:120]!r}\n"
            + "─" * 60
        )

        if not message:
            logger.info(
                f"[{request_id}] MESSAGE_EMPTY_IGNORED | from={from_number} | "
                "reason=empty_message_body"
            )
            return {"status": "ignored", "reason": "empty_message"}

        if not from_number:
            logger.warning(
                f"[{request_id}] MESSAGE_NO_SENDER | reason=from_number_missing — dropping"
            )
            return {"status": "ignored", "reason": "no_sender"}

        # ── LAYER 2: Group protection gate ─────────────────────────────────
        is_group: bool = bool(data.get("isGroup", False))
        jid_is_group: bool = from_number.endswith("@g.us")

        if is_group or jid_is_group:
            logger.warning(
                f"[{request_id}] GROUP_MESSAGE_IGNORED | Layer 2 group gate\n"
                f"  timestamp  : {_recv_ts}\n"
                f"  jid        : {from_number}\n"
                f"  sender     : {sender}\n"
                f"  isGroup    : {is_group}\n"
                f"  jid_suffix : {'@g.us' if jid_is_group else 'N/A'}\n"
                "  action     : REJECTED — AI pipeline NOT started"
            )
            return {"status": "ignored", "reason": "group_message"}

        logger.info(
            f"[{request_id}] IDENTITY_RESOLVED | bridge identity resolution result\n"
            f"  jid            : {from_number}\n"
            f"  phone          : {resolved_phone or 'UNRESOLVED — will use JID fallback'}\n"
            f"  lid            : {raw_lid or 'N/A'}\n"
            f"  resolve_method : {resolve_method}"
        )

        logger.info(
            f"[{request_id}] INDIVIDUAL_MESSAGE_ACCEPTED | scheduling AI pipeline\n"
            f"  from={from_number} | phone={resolved_phone or 'JID_FALLBACK'} | sender={sender}"
        )

        # Consistently resolve and normalize user_key (phone format) to consolidate queues
        temp_phone = resolved_phone or _jid_to_phone(from_number)
        user_key = normalize_phone(temp_phone) if temp_phone else from_number

        # ── Immediate Typing Indicator Dispatch Upon Webhook Receipt ──
        if temp_phone:
            try:
                from app.services.whatsapp_client import WhatsAppClient
                asyncio.create_task(
                    WhatsAppClient().send_typing_indicator(
                        to=temp_phone,
                        is_typing=True,
                        message_id=message_id or None,
                        request_id=request_id,
                    )
                )
                logger.info(f"[{request_id}] WEBHOOK_IMMEDIATE_TYPING_SENT | to={temp_phone}")
            except Exception as _type_err:
                logger.debug(f"[{request_id}] Webhook early typing indicator dispatch error: {_type_err}")

        logger.info(
            f"[{request_id}] TASK_CREATED | user={user_key} | from={from_number} | "
            f"msg_len={len(message)}"
        )

        # Create initial MessageLifecycle record (RECEIVED and QUEUED)
        db_lifecycle = SessionLocal()
        try:
            from app.services.lifecycle import MessageLifecycleTracker
            MessageLifecycleTracker.create_lifecycle(
                db_lifecycle,
                message_id=message_id,
                phone=user_key,
                request_id=request_id,
                status="RECEIVED"
            )
            MessageLifecycleTracker.update_lifecycle(db_lifecycle, request_id, "NORMALIZED")
            MessageLifecycleTracker.update_lifecycle(db_lifecycle, request_id, "IDENTIFIED")
            MessageLifecycleTracker.update_lifecycle(db_lifecycle, request_id, "QUEUED")
        except Exception as le:
            logger.warning(f"Failed to record message lifecycle: {le}")
        finally:
            db_lifecycle.close()

        # Enqueue in the global worker pool
        _user_queue_manager.enqueue_message(
            user_key=user_key,
            message_coro=MessageHandler.process_incoming_message(
                from_number=from_number,
                message=message,
                is_group=False,
                phone=resolved_phone or None,  # None triggers JID fallback in handler
                message_id=message_id or None,
                request_id=request_id,
            ),
            request_id=request_id
        )

        return {"status": "received"}

    except Exception:
        # IMPORTANT: Always return 200 even on internal errors.
        # TeleCRM retries on any non-2xx response — a 500 here would cause
        # duplicate re-deliveries and potentially infinite retry loops.
        # The error is fully logged; operators should alert on WEBHOOK_INCOMING_ERROR.
        logger.error(
            "WEBHOOK_INCOMING_ERROR | unhandled exception — returning 200 to prevent TeleCRM retry:\n"
            + traceback.format_exc()
        )
        return {"status": "error_acknowledged", "detail": "Internal processing error — message acknowledged to prevent retry"}


# ---------------------------------------------------------------------------
# GET /webhooks/debug  — Phase 3: last request debug snapshot
# ---------------------------------------------------------------------------

@router.get(
    "/debug",
    summary="Webhook Debug Snapshot",
    tags=["webhooks"],
    description=(
        "Returns a real-time snapshot of the last webhook request received by "
        "POST /webhooks/telecrm. Useful for confirming whether TeleCRM is "
        "actually delivering requests to this server."
    ),
)
async def webhook_debug() -> Dict[str, Any]:
    """
    GET /webhooks/debug

    Returns:
      last_webhook_received  : ISO timestamp of last hit (None = never hit)
      last_remote_ip         : IP address of the last caller
      last_event_type        : event name from the last payload
      last_lead_id           : lead_id extracted from the last payload
      last_auth_result       : 'success' | 'failed' | 'skipped' | None
      last_auth_failure_reason : why auth failed (None if success)
    """
    return {
        "last_webhook_received": _webhook_health["last_webhook_received"],
        "last_remote_ip": _webhook_health["last_remote_ip"],
        "last_event_type": _webhook_health["last_event_type"],
        "last_lead_id": _webhook_health["last_lead_id"],
        "last_auth_result": _webhook_health["last_auth_result"],
        "last_auth_failure_reason": _webhook_health["last_auth_failure_reason"],
        "hint": (
            "If last_webhook_received is None, TeleCRM has never reached this server. "
            "Check: (1) Is the backend running? (2) Is the tunnel active? "
            "(3) Is the webhook URL in TeleCRM correct?"
        ),
    }


# ---------------------------------------------------------------------------
# POST /webhooks/telecrm/test  — Phase 7: no-auth connectivity test endpoint
# ---------------------------------------------------------------------------

@router.post(
    "/telecrm/test",
    summary="TeleCRM Connectivity Test (No Auth)",
    tags=["webhooks"],
    description=(
        "Temporary test endpoint — NO authentication required. "
        "Logs the full request body and headers. "
        "Use this to verify TeleCRM can reach this server before debugging auth issues."
    ),
)
async def telecrm_webhook_test(request: Request) -> Dict[str, Any]:
    """
    POST /webhooks/telecrm/test

    No authentication. Logs everything. Use this endpoint in TeleCRM's webhook
    URL temporarily to prove connectivity without auth complications.

    Once connectivity is confirmed, switch back to /webhooks/telecrm.
    """
    _ts = datetime.now(tz=timezone.utc).isoformat()
    _ip = (
        request.headers.get("x-forwarded-for", "")
        or request.headers.get("x-real-ip", "")
        or (request.client.host if request.client else "unknown")
    )

    raw_body = await request.body()
    headers_dict = dict(request.headers)

    import json as _json
    try:
        body_parsed = _json.loads(raw_body)
    except Exception:
        body_parsed = raw_body.decode("utf-8", errors="replace")

    _test_sensitive = {
        "authorization", "x-api-key", "cookie", "set-cookie",
        "proxy-authorization", "x-auth-token", "x-telecrm-token",
        "x-webhook-token", "x-hub-signature", "x-hub-signature-256",
        "x-telecrm-signature",
    }
    _redacted_test_headers = {
        k: ("[REDACTED]" if k.lower() in _test_sensitive else v)
        for k, v in headers_dict.items()
    }
    logger.info(
        "\n" + "=" * 70 + "\n"
        "TEST_ENDPOINT_HIT — /webhooks/telecrm/test (NO AUTH) — Phase 7\n"
        f"  TIMESTAMP   : {_ts}\n"
        f"  REMOTE_IP   : {_ip}\n"
        f"  METHOD      : {request.method}\n"
        f"  URL         : {request.url}\n"
        "  HEADERS     :\n"
        + "\n".join(f"    {k}: {v}" for k, v in _redacted_test_headers.items())
        + "\n"
        f"  BODY ({len(raw_body)} bytes): {raw_body.decode('utf-8', errors='replace')[:3000]!r}\n"
        + "=" * 70
    )

    # Update debug health state
    _webhook_health["last_webhook_received"] = _ts
    _webhook_health["last_remote_ip"] = _ip

    return {
        "status": "TEST_RECEIVED",
        "timestamp": _ts,
        "remote_ip": _ip,
        "body_bytes": len(raw_body),
        "body_preview": raw_body.decode("utf-8", errors="replace")[:500],
        "message": "This is the no-auth test endpoint. TeleCRM connectivity confirmed.",
    }


# ---------------------------------------------------------------------------
# GET /webhooks/telecrm/status  — Webhook health monitor (Phase 10)
# ---------------------------------------------------------------------------

@router.get(
    "/telecrm/status",
    summary="TeleCRM Webhook Health Monitor",
    tags=["webhooks"],
    description=(
        "Diagnostics endpoint for the TeleCRM webhook pipeline. "
        "Returns timestamps of the last received webhook, last successful "
        "greeting WhatsApp, email, and CRM group notification. "
        "Also reports live WhatsApp bridge connection status."
    ),
)
async def telecrm_webhook_status(
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    GET /webhooks/telecrm/status

    Returns the current health state of the TeleCRM webhook pipeline:
      - last_webhook_received              : ISO timestamp of most recent webhook
      - last_event_type                    : event type of most recent webhook
      - last_lead_id                       : lead_id from most recent webhook
      - last_successful_greeting_whatsapp  : ISO timestamp of last welcome WhatsApp sent
      - last_successful_greeting_email     : ISO timestamp of last welcome email sent
      - last_successful_crm_notification   : ISO timestamp of last CRM group notification sent
      - bridge_status                      : 'connected' | 'disconnected'
      - bridge_group_found                 : true if Crm Testing group is found in bridge
      - total_leads                        : total leads in database
      - total_communication_events         : total persisted communication records
    """
    import httpx as _httpx
    from app.models import CommunicationEvent as _CommEvent

    # DB counts
    total_leads = db.query(models.Lead).count()
    total_comm  = db.query(_CommEvent).count()

    # Bridge status — check live (non-blocking, 3s timeout)
    bridge_status = "unknown"
    bridge_group_found = False
    try:
        raw = await _whatsapp_service.get_connection_status()
        bridge_status = raw
        if raw == "connected":
            async with _httpx.AsyncClient() as client:
                g = await client.get(
                    f"{_whatsapp_service.bridge_url}/status", timeout=3.0
                )
                gdata = g.json()
                bridge_group_found = bool(gdata.get("groupId"))
    except Exception:
        bridge_status = "disconnected"

    return {
        **_webhook_health,
        "bridge_status": bridge_status,
        "bridge_group_found": bridge_group_found,
        "crm_group_name": settings.CRM_UPDATES_GROUP_NAME,
        "telecrm_enabled": settings.TELECRM_ENABLED,
        "total_leads": total_leads,
        "total_communication_events": total_comm,
    }