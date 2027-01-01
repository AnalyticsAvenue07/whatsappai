import asyncio
import heapq
import logging
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple
from app.database import SessionLocal
import app.crud as crud
import app.schemas as schemas
from app.services.metrics import get_metrics_registry
from app.config import settings
from app.utils.comm_utils import mask_phone

# ── QUEUE-1: Lanes and Priority levels ──────────────────────────────────────────
class QueueLane:
    CUSTOMER_META = "CUSTOMER_WHATSAPP_META"
    CRM_BAILEYS   = "CRM_INTERNAL_BAILEYS"
    EMAIL         = "EMAIL"

class QueuePriority:
    """Lower number = higher priority."""
    USER_REPLY         = 0   # Direct AI / candidate inbound reply (P0, zero delay)
    AI_REPLY           = 0   # Alias for USER_REPLY
    WELCOME_EMAIL      = 1   # Welcome Email (top priority)
    WELCOME_WHATSAPP   = 1   # Welcome WhatsApp greeting (P1)
    GREETING           = 1   # Legacy greeting tag -> P1
    CAMPAIGN           = 2   # Drip campaign messages (P2)
    CONSULTATION       = 2   # Consultation confirmation
    INITIAL_FOLLOWUP   = 3   # Initial follow-ups (P3)
    CRM_NOTIFICATION   = 5   # Internal CRM notification (P5)
    RECOVERED_TASK     = 5   # Fallback recovered task priority if unknown
    BROADCAST          = 5   # Mass broadcasts
    AWARENESS_SEQUENCE = 6   # Email awareness follow-ups

logger = logging.getLogger(__name__)

class OutboundQueue:
    """
    Production-grade Dual-Lane Priority Outbound Message Queue.

    Lanes:
      - CUSTOMER_META: Candidate Meta WhatsApp traffic (P0 user replies, P1 greetings, P2 campaigns, P3 follow-ups).
      - CRM_BAILEYS: Internal CRM alerts (Crm Testing, Crm Updates). Isolated pacing (WhatsAppPacingState id=2).
      - EMAIL: Asynchronous email delivery.
    """
    MAX_CONCURRENT_SENDS = 3

    def __init__(self):
        self._send_semaphore = asyncio.Semaphore(self.MAX_CONCURRENT_SENDS)
        self._customer_queue: List[Tuple] = []
        self._crm_queue: List[Tuple] = []
        self._email_queue: List[Tuple] = []
        # Backwards compatibility: _priority_queue references _customer_queue
        self._priority_queue = self._customer_queue
        self._sequence = 0
        self._queue_lock = asyncio.Lock()

        self._customer_event = asyncio.Event()
        self._crm_event = asyncio.Event()
        self._email_event = asyncio.Event()
        # Backwards compatibility alias
        self._queue_event = self._customer_event

        self.customer_worker_task = None
        self.crm_worker_task = None
        self.email_worker_task = None
        self.worker_task = None  # Backwards compatibility alias

        self.running = False
        self._pending_tasks: Set[str] = set()
        self._paused = True  # Tracks WhatsApp bridge state (does NOT pause email delivery)
        self._total_pushed = 0
        self._total_sent = 0
        self._total_failed = 0
        self._total_dlq = 0
        self._customer_sent = 0
        self._customer_accepted = 0
        self._customer_delivered = 0
        self._customer_failed = 0
        self._crm_sent = 0
        self._email_sent = 0
        self._last_processed_timestamp: Optional[str] = None
        self._last_error_str: Optional[str] = None
        self._active_customer_event_ids: Set[int] = set()
        self._customer_path_observed = False
        self._customer_last_enqueued_at: Optional[str] = None
        self._customer_last_dispatched_at: Optional[str] = None
        self._customer_last_delivered_at: Optional[str] = None
        self.heartbeat_task = None
        self.catchup_poller_task = None

    def mark_customer_accepted(self):
        """Record customer send acceptance count."""
        self._customer_accepted += 1

    def mark_customer_delivered(self, dt: Optional[datetime] = None):
        """Record customer delivery timestamp and count from webhook."""
        self._customer_delivered += 1
        self._customer_last_delivered_at = (dt or datetime.now(tz=timezone.utc)).isoformat()

    def mark_customer_failed(self):
        """Record customer delivery failure count."""
        self._customer_failed += 1

    def pause(self):
        """Pause processing of outbound messages."""
        if not self._paused:
            self._paused = True
            logger.info("PIPELINE_PAUSED | channel=whatsapp | previous_state=running | new_state=paused | trigger=bridge_unready")

    def resume(self):
        """Resume processing of outbound messages."""
        if self._paused:
            self._paused = False
            self._customer_event.set()
            self._crm_event.set()
            self._queue_event.set()
            logger.info("PIPELINE_RESUMED | channel=whatsapp | previous_state=paused | new_state=running | trigger=bridge_ready")

    def is_paused(self) -> bool:
        return self._paused

    def get_candidate_queue_depth(self) -> int:
        return len(self._customer_queue)

    def get_crm_queue_depth(self) -> int:
        return len(self._crm_queue)

    def get_email_queue_depth(self) -> int:
        return len(self._email_queue)

    def get_queue_depth(self) -> int:
        """Return total depth across all lanes."""
        return len(self._customer_queue) + len(self._crm_queue) + len(self._email_queue)

    def get_depth(self, lane: Optional[str] = None) -> int:
        """Return depth for a specific lane or total depth."""
        if lane == QueueLane.CUSTOMER_META:
            return len(self._customer_queue)
        elif lane == QueueLane.CRM_BAILEYS:
            return len(self._crm_queue)
        elif lane == QueueLane.EMAIL:
            return len(self._email_queue)
        return self.get_queue_depth()

    def qsize(self) -> int:
        """Alias for compatibility with standard Queue interface."""
        return self.get_queue_depth()

    def _log_queue_transition(
        self,
        *,
        lane: str,
        event_id: Optional[int],
        lead_id: Optional[int],
        from_state: str,
        to_state: str,
        reason: Optional[str] = None,
        request_id: Optional[str] = None,
        meta_called: Optional[bool] = None,
    ) -> None:
        """Emit a single structured observability line for every queue state transition."""
        prefix = f"[{request_id}] " if request_id else ""
        meta_str = "none" if meta_called is None else str(bool(meta_called)).lower()
        logger.info(
            f"{prefix}QUEUE_TRANSITION | from={from_state} | to={to_state} | lane={lane} | "
            f"lead_id={lead_id} | event_id={event_id} | reason={reason or 'none'} | "
            f"meta_called={meta_str} | candidate_depth={len(self._customer_queue)} | "
            f"crm_depth={len(self._crm_queue)} | email_depth={len(self._email_queue)}"
        )

    def _restore_pacing_state_if_unsent(
        self,
        payload: Dict[str, Any],
        request_id: str,
        reason: str,
    ) -> None:
        """
        Restore WhatsAppPacingState(id=1).last_send_at when a popped CUSTOMER_META task
        was rejected locally BEFORE calling Meta Cloud API (e.g. CONSENT_REVOKED_OR_DENIED,
        opt-out, invalid phone, duplicate claim). Avoids stalling the queue for 300s
        when nothing was dispatched to Meta.
        """
        if payload.get("_meta_call_attempted"):
            return
        prestamp = payload.get("_pacing_prestamp_at")
        if prestamp is None:
            return
        prev_last_send = payload.get("_pacing_prev_last_send_at")
        db_rst = SessionLocal()
        try:
            from app.models import WhatsAppPacingState
            pstate = db_rst.query(WhatsAppPacingState).filter(WhatsAppPacingState.id == 1).first()
            if pstate and pstate.last_send_at:
                cur_dt = pstate.last_send_at if pstate.last_send_at.tzinfo else pstate.last_send_at.replace(tzinfo=timezone.utc)
                pre_dt = prestamp if prestamp.tzinfo else prestamp.replace(tzinfo=timezone.utc)
                # Only revert if our own pre-stamp is still the active timestamp (never clobber another worker)
                if abs((cur_dt - pre_dt).total_seconds()) < 1.0:
                    pstate.last_send_at = prev_last_send
                    db_rst.commit()
                    logger.info(
                        f"[{request_id}] CUSTOMER_META_PACING_RELEASED | "
                        f"lead_id={payload.get('lead_id')} | event_id={payload.get('event_id')} | "
                        f"reason={reason} | restored_last_send_at={prev_last_send.isoformat() if prev_last_send else 'none'}"
                    )
        except Exception as rst_err:
            logger.warning(f"[{request_id}] Failed releasing pacing prestamp: {rst_err}")
            try:
                db_rst.rollback()
            except Exception:
                pass
        finally:
            db_rst.close()
        payload["_pacing_prestamp_at"] = None

    def get_live_customer_event_ids(self) -> Set[int]:
        """Return CommunicationEvent IDs genuinely waiting in memory or actively dispatching."""
        ids: Set[int] = set(self._active_customer_event_ids)
        for item in self._customer_queue:
            if len(item) >= 4 and isinstance(item[3], dict):
                ev_id = item[3].get("event_id") or item[3].get("communication_event_id")
                if ev_id is not None:
                    ids.add(int(ev_id))
        return ids

    def get_queue_audit_snapshot(self, db: Any) -> Dict[str, Any]:
        """
        Compare DB CommunicationEvent rows in QUEUED/PROCESSING against actual
        in-memory and durable queue membership.
        """
        from app.models import CommunicationEvent, LeadCommunicationQueue
        from sqlalchemy import or_

        live_mem_ids = {
            int(item[3].get("event_id") or item[3].get("communication_event_id"))
            for item in self._customer_queue
            if len(item) >= 4 and isinstance(item[3], dict) and (item[3].get("event_id") or item[3].get("communication_event_id")) is not None
        }
        active_ids = set(self._active_customer_event_ids)
        durable_pending_lead_ids = {
            r[0]
            for r in db.query(LeadCommunicationQueue.lead_id)
            .filter(LeadCommunicationQueue.status.in_(["PENDING", "PROCESSING"]))
            .all()
        }

        rows = (
            db.query(CommunicationEvent)
            .filter(
                CommunicationEvent.channel == "whatsapp",
                CommunicationEvent.delivery_status.in_(["QUEUED", "PROCESSING"]),
                or_(
                    CommunicationEvent.queue_lane == QueueLane.CUSTOMER_META,
                    CommunicationEvent.queue_lane.is_(None),
                ),
            )
            .order_by(CommunicationEvent.created_at.asc(), CommunicationEvent.id.asc())
            .all()
        )

        counts = {
            "total_db_queued_or_processing": len(rows),
            "live_in_memory": 0,
            "processing_active": 0,
            "live_durable_queue": 0,
            "stale_orphaned": 0,
        }
        classifications: Dict[int, str] = {}
        for ev in rows:
            if ev.id in active_ids:
                classifications[ev.id] = "PROCESSING_ACTIVE"
                counts["processing_active"] += 1
            elif ev.id in live_mem_ids:
                classifications[ev.id] = "LIVE_IN_MEMORY"
                counts["live_in_memory"] += 1
            elif ev.lead_id in durable_pending_lead_ids and ev.message_type in ("WELCOME_WHATSAPP", "template"):
                classifications[ev.id] = "LIVE_DURABLE_QUEUE"
                counts["live_durable_queue"] += 1
            else:
                classifications[ev.id] = "STALE_ORPHANED"
                counts["stale_orphaned"] += 1

        return {
            **counts,
            "live_total": counts["live_in_memory"] + counts["processing_active"] + counts["live_durable_queue"],
            "memory_queue_depth": len(self._customer_queue),
            "classifications": classifications,
            "events": rows,
        }

    def reconcile_queued_events(
        self,
        db: Any,
        *,
        dry_run: bool = True,
        requeue_eligible: bool = False,
        message_type_filter: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Independently verify every QUEUED/PROCESSING customer WhatsApp CommunicationEvent:
          - lead existence / deleted / duplicate / historical_import
          - opt-out & current WhatsApp marketing consent (fail-closed; never fabricates/overrides)
          - human handoff / closed status / incoming reply
          - existing wamid / already-sent duplicate
          - valid phone number
          - approved Meta template & language contract
        Marks ineligible events SUPPRESSED/OPTED_OUT with an accurate reason (when dry_run=False).
        Never marks unsent records as SENT. Never bulk-sends without eligibility checks.
        """
        from app.models import CommunicationEvent, Lead
        from app.services.consent_service import evaluate_lead_consent
        from app.services.meta_template_registry import MetaTemplateRegistry
        from app.services.onboarding_workflow import OnboardingWorkflow
        from app.utils.comm_utils import validate_phone_number

        snapshot = self.get_queue_audit_snapshot(db)
        rows = snapshot["events"]
        classifications = snapshot["classifications"]

        summary: Dict[str, Any] = {
            "dry_run": dry_run,
            "requeue_eligible": requeue_eligible,
            "total_inspected": 0,
            "live_queued": 0,
            "stale_queued": 0,
            "eligible": 0,
            "requeued": 0,
            "suppressed": 0,
            "opted_out": 0,
            "already_sent_skipped": 0,
            "wamid_reconciled_sent": 0,
            "failed_validation": 0,
            "by_reason": {},
            "items": [],
        }

        def _bump(reason: str) -> None:
            summary["by_reason"][reason] = summary["by_reason"].get(reason, 0) + 1

        for ev in rows:
            if message_type_filter and ev.message_type != message_type_filter:
                continue
            summary["total_inspected"] += 1
            q_state = classifications.get(ev.id, "STALE_ORPHANED")
            if q_state == "STALE_ORPHANED":
                summary["stale_queued"] += 1
            else:
                summary["live_queued"] += 1

            lead = db.query(Lead).filter(Lead.id == ev.lead_id).first()
            action = "keep_live"
            target_status = ev.delivery_status
            reason = "ok"

            # 1. If THIS exact event already has a provider WAMID, Meta already received it.
            if ev.wamid:
                from app.utils.comm_utils import resolve_meta_delivery_status
                eff_st = resolve_meta_delivery_status(ev.provider_status)
                action = "reconcile_wamid_held" if eff_st == "HELD_FOR_QUALITY_ASSESSMENT" else "reconcile_wamid_sent"
                target_status = eff_st
                reason = "existing_wamid_present"
                summary["wamid_reconciled_sent"] += 1
                if not dry_run:
                    ev.delivery_status = eff_st
                    ev.whatsapp_status = eff_st
                    ev.provider_status = ev.provider_status or "accepted"
            elif not lead:
                action = "suppress"
                target_status = "SUPPRESSED"
                reason = "LEAD_NOT_FOUND"
                summary["suppressed"] += 1
            elif getattr(lead, "deleted", False):
                action = "suppress"
                target_status = "SUPPRESSED"
                reason = "LEAD_DELETED"
                summary["suppressed"] += 1
            elif getattr(lead, "is_duplicate", False):
                action = "suppress"
                target_status = "SUPPRESSED"
                reason = "DUPLICATE_LEAD"
                summary["suppressed"] += 1
            elif getattr(lead, "historical_import", False):
                action = "suppress"
                target_status = "SKIPPED_HISTORICAL"
                reason = "HISTORICAL_IMPORT"
                summary["suppressed"] += 1
            else:
                # Check if another event of same type/channel already succeeded for this lead
                # Treat WELCOME_WHATSAPP and legacy WELCOME_MESSAGE as one logical welcome message.
                dup_types = (
                    ["WELCOME_WHATSAPP", "WELCOME_MESSAGE"]
                    if ev.message_type in ("WELCOME_WHATSAPP", "WELCOME_MESSAGE")
                    else [ev.message_type]
                )
                prior_sent = (
                    db.query(CommunicationEvent)
                    .filter(
                        CommunicationEvent.lead_id == ev.lead_id,
                        CommunicationEvent.channel == ev.channel,
                        CommunicationEvent.message_type.in_(dup_types),
                        CommunicationEvent.id != ev.id,
                        CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ", "HELD_FOR_QUALITY_ASSESSMENT"]),
                    )
                    .first()
                )
                if prior_sent:
                    action = "skip_duplicate"
                    target_status = "SKIPPED"
                    reason = f"ALREADY_SENT_EVENT_{prior_sent.id}"
                    summary["already_sent_skipped"] += 1
                else:
                    # 3. Consent & opt-out (centralized authoritative resolver, fail-closed)
                    is_live_reply = ev.message_type in ("AI_REPLY", "USER_REPLY")
                    if not is_live_reply:
                        from app.services.consent_service import resolve_whatsapp_authorization
                        consent_res = resolve_whatsapp_authorization(
                            db,
                            lead,
                            lead_id=lead.id,
                            template_name=ev.template_name,
                            message_type=ev.message_type,
                            message_purpose=(
                                None
                                if ev.message_type in ("WELCOME_WHATSAPP", "WELCOME_MESSAGE")
                                else "MARKETING"
                            ),
                            sync_persisted_evidence=(not dry_run),
                        )
                        if not consent_res.allowed:
                            if consent_res.status == "OPTED_OUT":
                                action = "opt_out"
                                target_status = "OPTED_OUT"
                                summary["opted_out"] += 1
                            else:
                                action = "suppress"
                                target_status = "SUPPRESSED"
                                summary["suppressed"] += 1
                            reason = consent_res.reason.upper()
                    elif getattr(lead, "opted_out", False):
                        action = "opt_out"
                        target_status = "OPTED_OUT"
                        reason = "RECIPIENT_OPTED_OUT"
                        summary["opted_out"] += 1

                    # 4. Closed/handoff/replied checks for proactive welcome templates
                    if action == "keep_live" and not is_live_reply:
                        if OnboardingWorkflow.is_closed_or_handoff(lead):
                            action = "suppress"
                            target_status = "SUPPRESSED"
                            reason = "CLOSED_OR_HANDOFF"
                            summary["suppressed"] += 1
                        else:
                            has_reply, reply_reason = OnboardingWorkflow.has_incoming_conversation_or_reply(db, lead)
                            if has_reply and ev.message_type in ("WELCOME_WHATSAPP", "template"):
                                action = "suppress"
                                target_status = "SUPPRESSED"
                                reason = (reply_reason or "CANDIDATE_ALREADY_REPLIED").upper()
                                summary["suppressed"] += 1

                    # 5. Phone validity
                    if action == "keep_live":
                        ok_phone, clean_phone, phone_err = validate_phone_number(ev.recipient or lead.phone)
                        if not ok_phone:
                            action = "suppress"
                            target_status = "SUPPRESSED"
                            reason = f"INVALID_PHONE:{phone_err}"
                            summary["failed_validation"] += 1

                    # 6. Template approval, language & param preflight
                    if action == "keep_live" and (ev.template_name or ev.message_type == "WELCOME_WHATSAPP"):
                        tmpl_name = (
                            ev.template_name
                            or getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
                            or "aa_freshlead_welcome_v1"
                        ).strip()
                        spec = MetaTemplateRegistry.get_spec_by_meta_name(tmpl_name)
                        tmpl_params = ev.template_params
                        if not tmpl_params and spec is not None:
                            try:
                                _, tmpl_params = MetaTemplateRegistry.extract_parameters_for_template(tmpl_name, lead)
                            except Exception:
                                tmpl_params = None
                        lang = spec.language if spec else getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
                        tmpl_ok, tmpl_reason = MetaTemplateRegistry.validate_preflight(
                            template_name=tmpl_name,
                            language_code=lang,
                            params=tmpl_params,
                            stage=spec.stage if spec else None,
                            lead_id=lead.id,
                            request_id=f"audit_{ev.id}",
                        )
                        if not tmpl_ok:
                            action = "suppress"
                            target_status = "SUPPRESSED"
                            reason = f"TEMPLATE_PREFLIGHT_FAILED:{tmpl_reason}"
                            summary["failed_validation"] += 1

                    # 7. Eligible!
                    if action == "keep_live":
                        summary["eligible"] += 1
                        if q_state == "STALE_ORPHANED":
                            action = "eligible_stale_requeue"
                            reason = "ELIGIBLE_NOT_IN_LIVE_QUEUE"
                            if not dry_run and requeue_eligible and getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
                                req_id = f"stale_rec_{ev.id}_{int(time.time())}"
                                tmpl_name = ev.template_name or getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
                                spec = MetaTemplateRegistry.get_spec_by_meta_name(tmpl_name)
                                tmpl_params = ev.template_params
                                if not tmpl_params and spec is not None:
                                    _, tmpl_params = MetaTemplateRegistry.extract_parameters_for_template(tmpl_name, lead)
                                payload = {
                                    "lead_id": lead.id,
                                    "name": lead.name,
                                    "phone": clean_phone,
                                    "recipient": clean_phone,
                                    "event_id": ev.id,
                                    "message": ev.message or f"Template [{tmpl_name}]",
                                    "message_type": "template" if tmpl_name else "text",
                                    "original_message_type": ev.message_type,
                                    "welcome_whatsapp": ev.message_type == "WELCOME_WHATSAPP",
                                    "template_name": tmpl_name,
                                    "template_params": tmpl_params,
                                    "language_code": spec.language if spec else getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US"),
                                    "queue_lane": QueueLane.CUSTOMER_META,
                                    "is_recovery": True,
                                    "trigger_source": "stale_queue_recovery",
                                }
                                if self.push("whatsapp", payload, req_id, priority=QueuePriority.WELCOME_WHATSAPP if ev.message_type == "WELCOME_WHATSAPP" else QueuePriority.CAMPAIGN):
                                    summary["requeued"] += 1
                                    action = "requeued"
                        else:
                            action = "eligible_live"
                            reason = "ELIGIBLE_WAITING_IN_QUEUE"

            _bump(reason)
            if not dry_run and action in ("suppress", "opt_out", "skip_duplicate"):
                ev.delivery_status = target_status
                ev.whatsapp_status = target_status
                ev.suppression_reason = reason
                ev.failure_reason = f"Queue audit: {reason}"
                if not ev.wamid:
                    ev.sent_at = None
                self._log_queue_transition(
                    lane=QueueLane.CUSTOMER_META,
                    event_id=ev.id,
                    lead_id=ev.lead_id,
                    from_state=q_state,
                    to_state=target_status,
                    reason=reason,
                    request_id=f"audit_{ev.id}",
                    meta_called=False,
                )

            summary["items"].append({
                "event_id": ev.id,
                "lead_id": ev.lead_id,
                "message_type": ev.message_type,
                "template_name": ev.template_name,
                "current_status": ev.delivery_status,
                "queue_state": q_state,
                "action": action,
                "target_status": target_status,
                "reason": reason,
            })

        if not dry_run:
            db.commit()

        return summary

    def _get_lane(self, task_type: str, payload: Dict[str, Any]) -> str:
        if payload.get("queue_lane"):
            return payload["queue_lane"]
        if task_type == 'email':
            return QueueLane.EMAIL
        if (
            payload.get("crm_notification")
            or payload.get("group_name")
            or str(payload.get("phone", "")).endswith("@g.us")
            or payload.get("channel") == "crm_group"
            or payload.get("message_type") in (
                "CRM_NOTIFICATION",
                "CRM_CONVERSATION_STARTED",
                "CRM_CONSULTATION",
                "CRM_HIGH_INTEREST",
                "HUMAN_HANDOFF_ALERT",
                "CRM_NEW_LEAD",
                "PIPELINE_FAILURE_ALERT",
            )
        ):
            return QueueLane.CRM_BAILEYS
        return QueueLane.CUSTOMER_META

    @staticmethod
    def resolve_customer_meta_message_type(payload: Dict[str, Any], event: Optional[Any] = None) -> Optional[str]:
        """
        Derive the canonical customer Meta Cloud API message_type ('template' | 'text').
        Ensures CUSTOMER_WHATSAPP_META tasks are never queued, selected, or dispatched with NULL.
        """
        raw_type = payload.get("message_type")
        if raw_type in ("template", "text"):
            return raw_type

        # 1. Template signals -> "template"
        tmpl_name = payload.get("template_name") or getattr(event, "template_name", None)
        if tmpl_name:
            return "template"
        if payload.get("welcome_whatsapp"):
            return "template"
        if payload.get("is_campaign"):
            return "template"

        ev_msg_type = str(getattr(event, "message_type", "") or "")
        payload_msg_type = str(raw_type or "")

        for t in (payload_msg_type, ev_msg_type):
            if t == "WELCOME_WHATSAPP" or t.startswith("TEMPLATE_") or t.startswith("CAMPAIGN_"):
                return "template"

        # 2. Text signals -> "text"
        fu_type = payload.get("followup_type")
        if fu_type in ("INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H") or payload.get("transport") == "text":
            return "text"

        for t in (payload_msg_type, ev_msg_type):
            if t in ("AI_REPLY", "USER_REPLY", "FOLLOW_UP") or t.endswith("_TEXT") or t.startswith("INITIAL_"):
                return "text"

        if payload.get("priority") == QueuePriority.USER_REPLY or payload.get("queue_priority") == QueuePriority.USER_REPLY:
            return "text"

        if payload.get("message") and not tmpl_name:
            return "text"

        return None

    @staticmethod
    def _extract_inbound_id(payload: Dict[str, Any]) -> Optional[str]:
        return (
            payload.get("inbound_wamid")
            or payload.get("inbound_message_id")
            or payload.get("wamid")
            or payload.get("message_id")
        )

    @classmethod
    def _has_inbound_context(cls, payload: Dict[str, Any], db: Optional[Any] = None) -> bool:
        """
        Verify whether a live reply is associated with an actual inbound conversation:
        either an explicit inbound message ID/WAMID, an open 24h customer message timestamp,
        or an incoming Conversation record in DB.
        """
        if cls._extract_inbound_id(payload):
            return True
        lead_id = payload.get("lead_id")
        if db is not None and lead_id:
            try:
                from app import models
                lead = crud.get_lead(db, lead_id)
                if lead and getattr(lead, "last_customer_message_at", None):
                    last_msg = lead.last_customer_message_at
                    if last_msg.tzinfo is None:
                        last_msg = last_msg.replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - last_msg).total_seconds() < 86400:
                        return True
                incoming_conv = (
                    db.query(models.Conversation)
                    .filter(
                        models.Conversation.lead_id == lead_id,
                        models.Conversation.direction == "incoming",
                    )
                    .first()
                )
                if incoming_conv is not None:
                    return True
            except Exception:
                pass
        return False

    @classmethod
    def resolve_outbound_category(
        cls,
        payload: Dict[str, Any],
        priority: Optional[int] = None,
        event: Optional[Any] = None,
    ):
        """
        Deterministically resolve MessageCategory from explicit category metadata,
        semantic message_type, priority, and payload flags.

        NEVER infers CAMPAIGN merely because a task is a WhatsApp text message.
        """
        from app.services.outbound_policy import MessageCategory

        explicit_cat = payload.get("message_category")
        if explicit_cat:
            if isinstance(explicit_cat, MessageCategory):
                return explicit_cat
            try:
                return MessageCategory(str(explicit_cat).strip().upper())
            except ValueError:
                pass

        orig_type = str(payload.get("original_message_type") or "").strip().upper()
        raw_type = str(payload.get("message_type") or "").strip().upper()
        ev_type = str(getattr(event, "message_type", "") or "").strip().upper()
        trigger_src = str(payload.get("trigger_source") or "").strip().lower()
        effective_prio = priority if priority is not None else payload.get("queue_priority", payload.get("priority"))

        if payload.get("welcome_whatsapp") or "WELCOME_WHATSAPP" in (orig_type, raw_type, ev_type):
            return MessageCategory.WELCOME_MESSAGE

        if (
            payload.get("crm_notification")
            or payload.get("group_name")
            or payload.get("channel") == "crm_group"
            or any(
                t in (
                    "CRM_NOTIFICATION",
                    "CRM_CONVERSATION_STARTED",
                    "CRM_CONSULTATION",
                    "CRM_HIGH_INTEREST",
                    "CRM_NEW_LEAD",
                )
                for t in (orig_type, raw_type, ev_type)
            )
        ):
            return MessageCategory.CRM_NOTIFICATION

        if "HUMAN_HANDOFF_ALERT" in (orig_type, raw_type, ev_type):
            return MessageCategory.HUMAN_HANDOFF_ALERT

        if "PIPELINE_FAILURE_ALERT" in (orig_type, raw_type, ev_type):
            return MessageCategory.PIPELINE_FAILURE_ALERT

        if "MANUAL" in (orig_type, raw_type, ev_type):
            return MessageCategory.MANUAL

        if (
            payload.get("followup")
            or payload.get("followup_type")
            or any(
                t in ("FOLLOW_UP", "INITIAL_FOLLOWUP", "INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H")
                or t.startswith(("INITIAL_", "POST_CONVERSATION_"))
                for t in (orig_type, raw_type, ev_type)
            )
            or trigger_src.startswith(("initial_followup", "post_conversation_", "memory_followup"))
        ):
            return MessageCategory.FOLLOW_UP

        if "USER_REPLY" in (orig_type, raw_type, ev_type):
            return MessageCategory.USER_REPLY

        has_inbound_id = bool(cls._extract_inbound_id(payload))
        if (
            "AI_REPLY" in (orig_type, raw_type, ev_type)
            or effective_prio == QueuePriority.USER_REPLY
            or (
                has_inbound_id
                and not payload.get("template_name")
                and not payload.get("is_campaign")
                and not payload.get("is_catchup_campaign")
                and not payload.get("campaign_id")
            )
        ):
            return MessageCategory.AI_REPLY

        if (
            payload.get("is_campaign")
            or payload.get("is_catchup_campaign")
            or payload.get("campaign_id")
            or payload.get("next_day")
            or payload.get("template_name")
            or any(t.startswith(("CAMPAIGN_", "TEMPLATE_")) for t in (orig_type, raw_type, ev_type))
        ):
            return MessageCategory.CAMPAIGN

        # Plain WhatsApp text without campaign/template signals must NOT be misclassified as CAMPAIGN
        return MessageCategory.MANUAL

    def _generate_task_key(self, task_type: str, payload: Dict[str, Any]) -> str:
        """Generate a unique key for the task to prevent duplicate queue entries."""
        lead_id = payload.get("lead_id", "no_lead")
        msg_type = payload.get("message_type")
        msg_cat = str(payload.get("message_category") or "").upper()
        orig_type = str(payload.get("original_message_type") or "").upper()
        inbound_wamid = self._extract_inbound_id(payload)
        
        # P0 FIX: AI_REPLY responses must be uniquely bound to the specific inbound message (wamid)
        if (
            (
                msg_cat in ("AI_REPLY", "USER_REPLY")
                or orig_type in ("AI_REPLY", "USER_REPLY")
                or msg_type in ("AI_REPLY", "USER_REPLY", "text")
                or payload.get("priority") == QueuePriority.USER_REPLY
                or payload.get("queue_priority") == QueuePriority.USER_REPLY
            )
            and inbound_wamid
            and not payload.get("followup_type")
            and not payload.get("is_campaign")
        ):
            return f"{task_type}:{lead_id}:ai_reply:{inbound_wamid}"

        # P0 FIX: CRM_NOTIFICATION messages must be uniquely bound to specific notification correlation/event
        if (msg_type == "CRM_NOTIFICATION" or payload.get("crm_notification")):
            correlation_id = payload.get("correlation_id") or payload.get("message_id")
            if correlation_id:
                return f"crm_notification:{lead_id}:{correlation_id}"
            if inbound_wamid:
                return f"crm_notification:{lead_id}:{inbound_wamid}"
            return f"crm_notification:{lead_id}:unknown"


        if payload.get("lead_id") and (
            payload.get("welcome_whatsapp")
            or payload.get("original_message_type") == "WELCOME_WHATSAPP"
            or payload.get("message_type") == "WELCOME_WHATSAPP"
        ):
            return f"whatsapp:{lead_id}:greeting:welcome_whatsapp"

        # Catch-up campaign tasks use campaign-specific idempotency key
        if payload.get("is_catchup_campaign"):
            if payload.get("idempotency_key"):
                return payload["idempotency_key"]
            campaign_id = payload.get("campaign_id", "catchup")
            template_name = payload.get("template_name", "default")
            return f"catchup:{campaign_id}:{lead_id}:{task_type}:{template_name}"

        template_name = payload.get("template_name", "manual")
        phone = payload.get("phone", "")
        email = payload.get("email", "")
        
        correlation_id = payload.get("correlation_id") or payload.get("message_id")
        
        import hashlib
        msg_bytes = str(payload.get("message", "")).encode("utf-8")
        msg_hash = hashlib.md5(msg_bytes).hexdigest()[:16]
        
        if correlation_id:
            return f"{task_type}:{lead_id}:{template_name}:{phone}:{email}:{correlation_id}:{msg_hash}"
        else:
            return f"{task_type}:{lead_id}:{template_name}:{phone}:{email}:{msg_hash}"

    def _is_live_ai_reply(self, task_type, payload, priority):
        """Identify a correlated live AI reply to an inbound customer message."""
        if task_type != "whatsapp":
            return False
        if self._get_lane(task_type, payload) != QueueLane.CUSTOMER_META:
            return False

        inbound_id = self._extract_inbound_id(payload)
        message_type = str(payload.get("message_type", "")).upper()
        message_category = str(payload.get("message_category", "")).upper()
        orig_type = str(payload.get("original_message_type", "")).upper()
        effective_prio = priority if priority is not None else payload.get("queue_priority")

        return bool(inbound_id) and (
            message_category in ("AI_REPLY", "USER_REPLY")
            or orig_type in ("AI_REPLY", "USER_REPLY")
            or message_type in ("AI_REPLY", "USER_REPLY")
            or effective_prio == QueuePriority.USER_REPLY
            or payload.get("queue_priority") == QueuePriority.USER_REPLY
        )

    def push(
        self,
        task_type: str,
        payload: Dict[str, Any],
        request_id: str,
        priority: int = QueuePriority.CAMPAIGN,
    ) -> bool:
        """
        Push a message/email task to the priority queue.
        QUEUE-1: priority controls ordering (1=highest, 5=lowest).
        Returns True if enqueued, False if suppressed or skipped.
        """
        task_key = self._generate_task_key(task_type, payload)
        inbound_wamid = (
            payload.get("inbound_wamid")
            or payload.get("inbound_message_id")
            or payload.get("wamid")
            or payload.get("message_id")
        )

        # Global safety switch, with exceptions for correlated live AI replies and authorized catch-up campaign tasks.
        lane = self._get_lane(task_type, payload)
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            if lane in (QueueLane.CUSTOMER_META, QueueLane.EMAIL):
                is_catchup = (
                    getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False)
                    and payload.get("is_catchup_campaign", False) is True
                )
                if not self._is_live_ai_reply(task_type, payload, priority) and not is_catchup:
                    logger.warning(
                        f"[{request_id}] OUTBOUND_AUTOMATION_DISABLED | push rejected for lane={lane} | "
                        f"task_type={task_type} | lead_id={payload.get('lead_id')}"
                    )
                    return False
                if is_catchup:
                    logger.info(
                        f"[{request_id}] CATCHUP_CAMPAIGN_ALLOWED | "
                        f"lead_id={payload.get('lead_id')} | lane={lane} | campaign_id={payload.get('campaign_id')}"
                    )
                else:
                    logger.info(
                        f"[{request_id}] LIVE_AI_REPLY_ALLOWED | "
                        f"lead_id={payload.get('lead_id')} | inbound_id_present=true"
                    )

        # FIX-14: In-memory dedup (fast path)
        if task_key in self._pending_tasks:
            logger.warning(f"[{request_id}] DUP_QUEUE_PUSH_PREVENTED | key={task_key[:60]}")
            return False

        # DB-level dedup + CommunicationEvent creation in ONE session
        event_id = payload.get("event_id") or payload.get("communication_event_id")
        db_persist_success = True
        db = None
        try:
            db = SessionLocal()
            # Enforce Outbound Policy before queuing WhatsApp messages
            if task_type in ('whatsapp', 'whatsapp_template'):
                from app.services.outbound_policy import OutboundPolicyManager
                category = self.resolve_outbound_category(payload, priority=priority)
                if not payload.get("original_message_type"):
                    raw_mt = payload.get("message_type")
                    payload["original_message_type"] = (
                        raw_mt if raw_mt and raw_mt not in ("text", "template") else category.value
                    )
                payload["message_category"] = category.value
                payload["queue_priority"] = priority

                logger.info(
                    f"[{request_id}] OUTBOUND_CATEGORY_BEFORE_PERSIST | lead_id={payload.get('lead_id')} | "
                    f"message_category={category.value} | original_message_type={payload.get('original_message_type')} | "
                    f"payload_message_type={payload.get('message_type')} | priority={priority}"
                )

                recipient = payload.get("phone") or payload.get("group_name") or "unknown"
                valid, reason = OutboundPolicyManager.validate_and_log_outbound(
                    db=db,
                    to=recipient,
                    message=payload.get("message", ""),
                    category=category,
                    originating_module="outbound_queue",
                    request_id=request_id,
                    lead_id=payload.get("lead_id"),
                    trigger_source=payload.get("trigger_source") or "queue_push",
                    idempotency_key=task_key,
                    queue_id=event_id,
                    inbound_wamid=inbound_wamid,
                    has_inbound_context=self._has_inbound_context(payload, db),
                )
                if not valid:
                    is_opt_out = "OPTED_OUT" in reason.upper() or "opt_out" in reason.lower()
                    supp_status = "OPTED_OUT" if is_opt_out else "SUPPRESSED"
                    logger.warning(
                        f"[{request_id}] QUEUE_PUSH_SUPPRESSED | event_id={event_id} | "
                        f"lead_id={payload.get('lead_id')} | status={supp_status} | reason={reason}"
                    )
                    if event_id:
                        self._update_event_status(
                            event_id,
                            supp_status,
                            error_msg=reason,
                            suppression_reason=reason,
                        )
                    self._log_queue_transition(
                        lane=lane,
                        event_id=event_id,
                        lead_id=payload.get("lead_id"),
                        from_state="QUEUED" if event_id else "NEW",
                        to_state=supp_status,
                        reason=reason,
                        request_id=request_id,
                        meta_called=False,
                    )
                    return False

            if task_type not in ('whatsapp', 'whatsapp_template'):
                from app.models import IdempotencyKey, CommunicationEvent
                existing = db.query(IdempotencyKey).filter(IdempotencyKey.key == task_key).first()
                if existing:
                    lead_id = payload.get("lead_id")
                    ev_id = payload.get("event_id") or payload.get("communication_event_id")
                    related_event = None
                    if ev_id:
                        related_event = db.query(CommunicationEvent).filter(CommunicationEvent.id == ev_id).first()
                    elif lead_id:
                        related_event = (
                            db.query(CommunicationEvent)
                            .filter(CommunicationEvent.lead_id == lead_id)
                            .order_by(CommunicationEvent.created_at.desc())
                            .first()
                        )
                    status_str = related_event.delivery_status if related_event else "UNKNOWN"
                    is_recovery = bool(payload.get("is_recovery"))

                    # If this is an authorized recovery of an unsent queued event not currently in memory
                    if (
                        is_recovery
                        and related_event
                        and str(related_event.delivery_status).lower() == "queued"
                        and not related_event.sent_at
                        and not getattr(related_event, "wamid", None)
                    ):
                        logger.info(
                            f"[{request_id}] RECOVERY_QUEUE_PUSH_ALLOWED | "
                            f"event_id={related_event.id} | task_key={task_key[:60]} | "
                            f"loading unsent queued event into worker queue despite existing idempotency record"
                        )
                    else:
                        logger.warning(
                            f"[{request_id}] DUP_QUEUE_DB_PREVENTED | "
                            f"new_key={task_key} | "
                            f"matched_key={existing.key} | "
                            f"created_at={existing.created_at} | "
                            f"delivery_status={status_str}"
                        )
                        return False
                else:
                    # Persist idempotency key
                    db.add(IdempotencyKey(key=task_key))

            # HARD INVARIANT LAYER 2: Queue Push Layer
            is_initial_fu = (
                payload.get("followup_type") in ("INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H")
                or str(payload.get("message_type", "")).startswith("INITIAL_")
            )
            if is_initial_fu:
                if payload.get("template_name") is not None or payload.get("transport") != "text":
                    err_msg = (
                        f"Queue push invariant violated for {payload.get('followup_type')}: "
                        f"template_name={payload.get('template_name')}, transport={payload.get('transport')}"
                    )
                    logger.error(
                        f"[{request_id}] FOLLOWUP_INVARIANT_VIOLATION | layer=queue_push | "
                        f"followup_type={payload.get('followup_type')} | lead_id={payload.get('lead_id')} | error={err_msg}"
                    )
                    return False

            lead_id = payload.get("lead_id")
            event_id = payload.get("event_id") or payload.get("communication_event_id")
            tmpl_name_val = payload.get("template_name")
            tmpl_params_val = payload.get("template_params")
            recipient = payload.get("recipient") or payload.get("phone") or payload.get("email") or payload.get("group_name") or "unknown"

            if event_id:
                # Reuse pre-persisted CommunicationEvent from scheduler or recovery
                channel = "email" if task_type == "email" else ("crm_group" if payload.get("group_name") else "whatsapp")
                lane = self._get_lane(task_type, payload)
                if lane == QueueLane.CUSTOMER_META:
                    msg_type = self.resolve_customer_meta_message_type(payload) or "template"
                else:
                    msg_type = payload.get("message_type")
                    if not msg_type:
                        if payload.get("welcome_whatsapp"):
                            msg_type = "WELCOME_WHATSAPP"
                        elif payload.get("followup_type"):
                            msg_type = payload["followup_type"]
                        elif payload.get("template_name"):
                            msg_type = f"TEMPLATE_{str(payload.get('template_name')).upper()}"
                        elif priority == QueuePriority.USER_REPLY:
                            msg_type = "AI_REPLY"
                        else:
                            msg_type = "AI_REPLY"
                payload["message_type"] = msg_type
                try:
                    from app.models import CommunicationEvent
                    ev_db = db.query(CommunicationEvent).filter(CommunicationEvent.id == event_id).first()
                    if ev_db and not ev_db.message_type:
                        ev_db.message_type = msg_type
                        db.commit()
                except Exception as ev_err:
                    logger.warning(f"[{request_id}] Failed backfilling message_type for event_id={event_id}: {ev_err}")
            elif lead_id:
                channel = "email" if task_type == "email" else ("crm_group" if payload.get("group_name") else "whatsapp")
                lane = self._get_lane(task_type, payload)
                if lane == QueueLane.CUSTOMER_META:
                    canonical_meta_type = self.resolve_customer_meta_message_type(payload) or "text"
                    db_msg_type = payload.get("original_message_type") or payload.get("message_type")
                    # Canonicalize WELCOME_MESSAGE category tag to WELCOME_WHATSAPP so we never
                    # create duplicate logical welcome rows under two different message_type names.
                    if payload.get("welcome_whatsapp") or db_msg_type == "WELCOME_MESSAGE":
                        db_msg_type = "WELCOME_WHATSAPP"
                    elif not db_msg_type or db_msg_type in ("template", "text"):
                        if payload.get("followup_type"):
                            db_msg_type = f"{payload['followup_type']}_TEXT"
                        elif payload.get("template_name"):
                            db_msg_type = f"TEMPLATE_{str(payload.get('template_name')).upper()}"
                        elif payload.get("message_category") in ("AI_REPLY", "USER_REPLY"):
                            db_msg_type = payload["message_category"]
                        elif priority == QueuePriority.USER_REPLY:
                            db_msg_type = "AI_REPLY"
                        else:
                            db_msg_type = payload.get("message_category") or canonical_meta_type
                    msg_type = canonical_meta_type
                    payload["message_type"] = canonical_meta_type
                elif task_type == "email":
                    msg_type = "WELCOME_EMAIL"
                    db_msg_type = msg_type
                    payload["message_type"] = msg_type
                elif payload.get("crm_notification") or payload.get("group_name"):
                    cid = str(payload.get("correlation_id", ""))
                    if "conv_start" in cid:
                        msg_type = "CRM_CONVERSATION_STARTED"
                    elif "consultation" in cid:
                        msg_type = "CRM_CONSULTATION"
                    elif "interest" in cid:
                        msg_type = "CRM_HIGH_INTEREST"
                    elif "handoff" in cid:
                        msg_type = "HUMAN_HANDOFF_ALERT"
                    elif "newlead" in cid:
                        msg_type = "CRM_NEW_LEAD"
                    elif "failure" in cid:
                        msg_type = "PIPELINE_FAILURE_ALERT"
                    else:
                        msg_type = payload.get("message_type") or "CRM_NOTIFICATION"
                    db_msg_type = msg_type
                    payload["message_type"] = msg_type
                elif payload.get("welcome_whatsapp"):
                    msg_type = "WELCOME_WHATSAPP"
                    db_msg_type = msg_type
                    payload["message_type"] = "template"
                elif payload.get("followup_type"):
                    msg_type = payload["followup_type"]
                    db_msg_type = msg_type
                    payload["message_type"] = "text"
                elif payload.get("is_campaign") or task_type == "campaign":
                    msg_type = f"CAMPAIGN_DAY_{payload.get('next_day', 1)}"
                    db_msg_type = msg_type
                    payload["message_type"] = "template"
                elif priority == QueuePriority.USER_REPLY:
                    msg_type = "AI_REPLY"
                    db_msg_type = msg_type
                    payload["message_type"] = "text"
                elif payload.get("template_name"):
                    msg_type = f"TEMPLATE_{str(payload.get('template_name')).upper()}"
                    db_msg_type = msg_type
                    payload["message_type"] = "template"
                else:
                    msg_type = payload.get("message_type") or "AI_REPLY"
                    db_msg_type = msg_type
                    payload["message_type"] = "text"

                message_body = payload.get("message") or f"Welcome email sent to {payload.get('name')}"
                if is_initial_fu:
                    tmpl_name_val = None
                    tmpl_params_val = None
                    message_body = payload.get("message") or ""
                elif task_type == "whatsapp" and payload.get("template_name"):
                    tmpl_name_val = payload.get("template_name")
                    tmpl_params_val = payload.get("template_params")
                    t_name = payload.get("template_name")
                    t_params = payload.get("template_params")
                    if t_params:
                        message_body = f"Template [{t_name}]: {', '.join(str(p) for p in t_params)}"
                    elif not payload.get("message"):
                        message_body = f"Template [{t_name}]"
                else:
                    tmpl_name_val = payload.get("template_name") if task_type == "whatsapp" else "manual"
                    tmpl_params_val = payload.get("template_params")

                msg_version = payload.get("message_version") or (inbound_wamid if inbound_wamid else "1.0")
                if not db_msg_type or not str(db_msg_type).strip() or str(db_msg_type).strip().lower() == "none":
                    db_msg_type = "AI_REPLY" if priority == QueuePriority.USER_REPLY else "text"
                event = crud.create_communication_event(
                    db,
                    schemas.CommunicationEventCreate(
                        lead_id=lead_id,
                        channel=channel,
                        message_type=db_msg_type,
                        recipient=recipient,
                        subject="Welcome to Analytics Avenue" if task_type == "email" else None,
                        message=message_body,
                        delivery_status="QUEUED",
                        template_name=tmpl_name_val,
                        template_params=tmpl_params_val,
                        message_version=msg_version,
                        priority=priority,
                    )
                )
                event_id = event.id
                if not event_id or event_id <= 0:
                    raise ValueError(f"Invalid event_id generated: {event_id}")
                payload["event_id"] = event_id

            db.commit()
            if event_id:
                logger.info(
                    f"[{request_id}] COMMUNICATION_EVENT_PERSISTED | event_id={event_id} | "
                    f"lead_id={lead_id} | channel={channel} | msg_type={msg_type} | "
                    f"inbound_wamid={inbound_wamid}"
                )
                logger.info(
                    f"[{request_id}] OUTBOUND_TASK_CREATED | task_type={task_type} | "
                    f"lead_id={lead_id} | event_id={event_id} | priority={priority}"
                )
                logger.info(
                    f"[{request_id}] OUTBOUND_TASK_PERSISTED | task_type={task_type} | "
                    f"event_id={event_id} | task_key={task_key[:60]}"
                )
                if payload.get("welcome_whatsapp") or msg_type == "WELCOME_WHATSAPP":
                    logger.info(
                        f"[{request_id}] GREETING_PARAMS_QUEUE_SERIALIZED | event_id={event_id} | "
                        f"lead_id={lead_id} | recipient={recipient} | template={tmpl_name_val} | "
                        f"params={tmpl_params_val} | params_count={len(tmpl_params_val) if tmpl_params_val else 0}"
                    )
        except Exception as e:
            db_persist_success = False
            logger.error(
                f"[{request_id}] OUTBOUND_PERSISTENCE_FAILED | error_type={type(e).__name__} | "
                f"error={e} | task_key={task_key[:60]}",
                exc_info=True
            )
            try:
                if db:
                    db.rollback()
            except Exception:
                pass
        finally:
            if db:
                try:
                    db.close()
                except Exception:
                    pass

        # HARD INVARIANT: If DB persistence failed, never push with event_id=None
        if not db_persist_success:
            logger.error(
                f"[{request_id}] QUEUE_PUSH_ABORTED_DB_FAILURE | "
                f"reason=outbound_persistence_failed | task_key={task_key[:60]}"
            )
            return False

        # HARD INVARIANT: For lead-linked outbound, event_id must be a positive integer
        if lead_id and (not event_id or event_id <= 0):
            logger.error(
                f"[{request_id}] QUEUE_PUSH_ABORTED_INVALID_EVENT_ID | "
                f"event_id={event_id} | task_key={task_key[:60]}"
            )
            return False

        # QUEUE-1: Push to destination lane priority heap
        payload["_queued_at"] = time.time()
        self._pending_tasks.add(task_key)
        self._total_pushed += 1
        self._sequence += 1
        lane = self._get_lane(task_type, payload)
        if lane == QueueLane.CRM_BAILEYS:
            target_queue = self._crm_queue
            target_event = self._crm_event
        elif lane == QueueLane.EMAIL:
            target_queue = self._email_queue
            target_event = self._email_event
        else:
            canonical_type = self.resolve_customer_meta_message_type(payload) or "text"
            payload["message_type"] = canonical_type
            target_queue = self._customer_queue
            target_event = self._customer_event

        heapq.heappush(
            target_queue,
            (priority, self._sequence, task_type, payload, request_id, task_key)
        )
        target_event.set()
        if lane == QueueLane.CUSTOMER_META:
            self._customer_path_observed = True
            self._customer_last_enqueued_at = datetime.now(tz=timezone.utc).isoformat()
            self._queue_event.set()

        logger.info(
            f"[{request_id}] QUEUE_ENQUEUED | lane={lane} | task_type={task_type} | "
            f"priority={priority} | event_id={event_id} | "
            f"candidate_depth={len(self._customer_queue)} | crm_depth={len(self._crm_queue)} | "
            f"total_depth={self.get_queue_depth()}"
        )
        
        # Log OUTBOUND_ENQUEUED status
        if task_type == 'whatsapp':
            try:
                from app.services.whatsapp_pacing_scheduler import get_whatsapp_pacing_scheduler
                get_whatsapp_pacing_scheduler().wake()
            except Exception:
                pass
            try:
                from app.services.outbound_policy import OutboundPolicyManager
                category = self.resolve_outbound_category(payload, priority=priority)
                
                recipient = payload.get("phone") or payload.get("group_name") or "unknown"
                OutboundPolicyManager.log_outbound_state(
                    event_type="OUTBOUND_ENQUEUED",
                    correlation_id=request_id,
                    conversation_id=recipient,
                    lead_id=payload.get("lead_id"),
                    phone_or_group=recipient,
                    category=category,
                    trigger_source=payload.get("trigger_source") or "queue_push",
                    originating_module="outbound_queue",
                    queue_id=event_id,
                    retry_count=0,
                    idempotency_key=task_key,
                    delivery_status="ENQUEUED"
                )
            except Exception as e:
                logger.error(f"Error logging queue enqueue event: {e}")
                
        return True


    async def start(self):
        from app.services.bridge_readiness import get_bridge_readiness_watcher
        self.running = True
        if get_bridge_readiness_watcher().is_stabilized():
            self._paused = False
            logger.info("PIPELINE_RESUMED | channel=whatsapp | trigger=startup_bridge_already_stabilized")
        self.customer_worker_task = asyncio.create_task(self._customer_worker())
        self.crm_worker_task = asyncio.create_task(self._crm_worker())
        self.email_worker_task = asyncio.create_task(self._email_worker())
        self.worker_task = self.customer_worker_task  # Backwards compatibility alias
        self.heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        self.catchup_poller_task = asyncio.create_task(self._catchup_poller_loop())
        logger.info("Outbound message queue workers (Customer, CRM, Email), catchup poller & heartbeat started ✅")
        
        # Recover pending tasks on startup
        try:
            await self._recover_queued_tasks()
        except Exception as e:
            logger.error(f"Error during startup queue recovery: {e}")

    def get_runtime_health_metrics(self) -> Dict[str, Any]:
        """Runtime operational health metrics across candidate and CRM lanes."""
        now = time.time()
        cand_oldest = 0.0
        if self._customer_queue:
            q_times = [item[3].get("_queued_at") for item in self._customer_queue if isinstance(item[3], dict) and item[3].get("_queued_at")]
            if q_times:
                cand_oldest = max(0.0, now - min(q_times))

        crm_oldest = 0.0
        if self._crm_queue:
            q_times = [item[3].get("_queued_at") for item in self._crm_queue if isinstance(item[3], dict) and item[3].get("_queued_at")]
            if q_times:
                crm_oldest = max(0.0, now - min(q_times))

        from app.services.greeting_service import get_last_customer_intake_detected_at
        last_intake = get_last_customer_intake_detected_at()
        last_activity = self._customer_last_delivered_at or self._customer_last_dispatched_at or self._customer_last_enqueued_at

        return {
            "customer_depth": len(self._customer_queue),
            "customer_meta_depth": len(self._customer_queue),
            "crm_depth": len(self._crm_queue),
            "crm_baileys_depth": len(self._crm_queue),
            "candidate_queue_depth": len(self._customer_queue),
            "crm_queue_depth": len(self._crm_queue),
            "email_queue_depth": len(self._email_queue),
            "total_depth": self.get_queue_depth(),

            "customer_oldest_age": round(cand_oldest, 2),
            "crm_oldest_age": round(crm_oldest, 2),
            "candidate_oldest_age_seconds": round(cand_oldest, 2),
            "crm_oldest_age_seconds": round(crm_oldest, 2),

            "customer_sent": self._customer_sent,
            "candidate_sent": self._customer_sent,
            "customer_accepted": self._customer_accepted,
            "customer_delivered": self._customer_delivered,
            "customer_failed": self._customer_failed,
            "crm_sent": self._crm_sent,
            "email_sent": self._email_sent,
            "total_sent": self._total_sent,
            "total_failed": self._total_failed,
            "total_dlq": self._total_dlq,

            "is_paused": self._paused,
            "running": self.running,
            "active_customer_event_ids": sorted(self._active_customer_event_ids),
            "last_processed": self._last_processed_timestamp,

            "customer_last_enqueued_at": self._customer_last_enqueued_at,
            "customer_last_dispatched_at": self._customer_last_dispatched_at,
            "customer_last_delivered_at": self._customer_last_delivered_at,

            "customer_path_observed": bool(self._customer_sent > 0 or self._customer_last_enqueued_at is not None or self._customer_path_observed),
            "customer_path_ever_observed": bool(self._customer_sent > 0 or self._customer_last_enqueued_at is not None or self._customer_path_observed),
            "customer_path_last_activity": last_activity,
            "customer_intake_last_detected": last_intake.isoformat() if last_intake else None,
        }

    async def _heartbeat_loop(self):
        """Worker heartbeat logging every 60 seconds across all lanes."""
        while self.running:
            try:
                await asyncio.sleep(60.0)
                metrics = self.get_runtime_health_metrics()
                logger.info(
                    f"OUTBOUND_QUEUE_HEALTH | candidate_depth={metrics['candidate_queue_depth']} | "
                    f"crm_depth={metrics['crm_queue_depth']} | email_depth={metrics['email_queue_depth']} | "
                    f"cand_oldest={metrics['candidate_oldest_age_seconds']}s | crm_oldest={metrics['crm_oldest_age_seconds']}s | "
                    f"cand_sent={metrics['candidate_sent']} | crm_sent={metrics['crm_sent']} | running={self.running}"
                )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Heartbeat loop error: {e}")

    async def _recover_queued_tasks(self):
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            if getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False):
                logger.info("[QUEUE_RECOVERY] OUTBOUND_AUTOMATION_DISABLED but CATCHUP_CAMPAIGN_ENABLED is true: recovering authorized catch-up tasks on startup...")
                await self.recover_catchup_campaign_tasks()
            else:
                logger.info("[QUEUE_RECOVERY] OUTBOUND_AUTOMATION_DISABLED: skipping recovery of pending candidate tasks on startup.")
            return

        db = SessionLocal()
        try:
            from app.models import CommunicationEvent, Lead
            watermark = crud.get_sync_watermark(db)
            rec_watermark, rec_gen = crud.get_recovery_watermark(db)
            rec_watermark_iso = rec_watermark.isoformat() if rec_watermark else "none"
            logger.info(f"RECOVERY_WATERMARK_LOADED | recovery_generation={rec_gen} | recovery_watermark={rec_watermark_iso}")

            # Watermark & compound lead filtering (Point 4 & Point 8): skip historical_import=True, skip deleted, skip retry_count >= 3
            query = (
                db.query(CommunicationEvent)
                .join(Lead, CommunicationEvent.lead_id == Lead.id)
                .filter(
                    Lead.historical_import == False,
                    CommunicationEvent.delivery_status.in_(["QUEUED", "PROCESSING", "QUEUE_ENQUEUE_FAILED"]),
                    CommunicationEvent.retry_count < 3
                )
            )
            if hasattr(Lead, "deleted"):
                query = query.filter(Lead.deleted == False)
            # Section 26: Candidate tasks must NOT be discarded merely because created_at < recovery_watermark
            # We preserve all eligible QUEUED, PROCESSING, QUEUE_ENQUEUE_FAILED candidate tasks

            pending_events = query.order_by(CommunicationEvent.created_at.asc()).all()
            if not pending_events:
                logger.info("[QUEUE_RECOVERY] No eligible pending tasks requiring recovery.")
                return

            logger.info(f"[QUEUE_RECOVERY] Found {len(pending_events)} eligible pending tasks in DB. Recovering...")
            recovered_count = 0
            max_recovery_age_sec = getattr(settings, "STARTUP_QUEUE_RECOVERY_MAX_AGE_SECONDS", 7200)
            now_utc = datetime.now(timezone.utc)
            for event in pending_events:
                logger.info(
                    f"RECOVERY_TASK_FOUND | event_id={event.id} | lead_id={event.lead_id} | "
                    f"status={event.delivery_status} | created_at={event.created_at.isoformat() if event.created_at else 'None'}"
                )

                # Max-age guard on startup queue recovery (Task T3 / event 4715 fix)
                ev_created = event.created_at
                if ev_created:
                    if ev_created.tzinfo is None:
                        ev_created = ev_created.replace(tzinfo=timezone.utc)
                    age_sec = (now_utc - ev_created).total_seconds()
                    if age_sec > max_recovery_age_sec:
                        # FIX: "EXPIRED_STALE_ON_STARTUP" is 24 chars and truncates
                        # VARCHAR(20), causing StringDataRightTruncation which corrupts
                        # the session for ALL subsequent events in this recovery loop.
                        # "EXPIRED" is 7 chars, fits safely, and is semantically correct.
                        # It is NOT monitored by the WhatsApp failures dashboard (which
                        # only filters on delivery_status="FAILED" + provider_error_code).
                        try:
                            event.delivery_status = "EXPIRED"
                            db.commit()
                        except Exception as _exp_err:
                            logger.error(
                                f"RECOVERY_EXPIRE_COMMIT_ERROR | event_id={event.id} | error={_exp_err}"
                            )
                            db.rollback()
                        logger.warning(
                            f"RECOVERY_TASK_EXPIRED_STALE | event_id={event.id} | lead_id={event.lead_id} | "
                            f"age_sec={age_sec:.0f} > max_age={max_recovery_age_sec}s | action=expire | "
                            f"delivery_status=EXPIRED"
                        )
                        continue

                task_type = "email" if event.channel == "email" else "whatsapp"

                if event.wamid:
                    # Already accepted by Meta with valid WAMID
                    event.delivery_status = "SENT"
                    db.commit()
                    logger.info(
                        f"RECOVERY_TASK_SKIPPED | lead_id={event.lead_id} | event_id={event.id} | "
                        f"RECOVERY_SKIP_REASON=already_accepted_with_wamid"
                    )
                    continue

                if event.delivery_status in ("SENT", "DELIVERED", "READ"):
                    continue

                # Defer/skip tasks owned by dedicated durable onboarding queues so recovery
                # preserves exact sequential 3-minute email and post-email WhatsApp ordering.
                if event.lead_id:
                    from app.models import EmailPacingQueue, LeadCommunicationQueue, LeadGroupNotificationQueue
                    from app.services.onboarding_workflow import OnboardingWorkflow

                    if event.message_type == "CRM_NOTIFICATION":
                        has_notif_q = db.query(LeadGroupNotificationQueue).filter(
                            LeadGroupNotificationQueue.lead_id == event.lead_id
                        ).first()
                        if has_notif_q:
                            logger.info(
                                f"RECOVERY_TASK_OWNED_BY_NOTIFICATION_QUEUE | lead_id={event.lead_id} | event_id={event.id}"
                            )
                            continue

                    if event.message_type == "WELCOME_EMAIL":
                        has_ep_q = db.query(EmailPacingQueue).filter(
                            EmailPacingQueue.lead_id == event.lead_id
                        ).first()
                        if has_ep_q:
                            logger.info(
                                f"RECOVERY_TASK_OWNED_BY_EMAIL_PACER | lead_id={event.lead_id} | event_id={event.id}"
                            )
                            continue

                    if event.message_type in ("WELCOME_WHATSAPP", "template") and event.lead is not None:
                        email_blocked, block_reason = OnboardingWorkflow._is_email_stage_blocking_whatsapp(db, event.lead)
                        if email_blocked:
                            logger.info(
                                f"RECOVERY_TASK_DEFERRED_FOR_EMAIL | lead_id={event.lead_id} | event_id={event.id} | reason={block_reason}"
                            )
                            continue
                        has_comm_q = db.query(LeadCommunicationQueue).filter(
                            LeadCommunicationQueue.lead_id == event.lead_id,
                            LeadCommunicationQueue.status.in_(["PENDING", "PROCESSING"]),
                        ).first()
                        if has_comm_q:
                            logger.info(
                                f"RECOVERY_TASK_OWNED_BY_COMM_QUEUE | lead_id={event.lead_id} | event_id={event.id}"
                            )
                            continue

                # Check if newer identical event already succeeded
                newer_success = db.query(CommunicationEvent).filter(
                    CommunicationEvent.lead_id == event.lead_id,
                    CommunicationEvent.message_type == event.message_type,
                    CommunicationEvent.id != event.id,
                    CommunicationEvent.delivery_status.in_(["SENT", "DELIVERED", "READ"]),
                ).first()
                if newer_success:
                    event.delivery_status = "SKIPPED"
                    db.commit()
                    logger.info(
                        f"RECOVERY_TASK_SKIPPED | lead_id={event.lead_id} | event_id={event.id} | "
                        f"RECOVERY_SKIP_REASON=newer_event_already_succeeded"
                    )
                    continue

                # Recovery Watermark Guard for WhatsApp tasks
                if task_type == "whatsapp" and rec_watermark:
                    ev_created = event.created_at
                    if ev_created and ev_created.tzinfo is None:
                        ev_created = ev_created.replace(tzinfo=timezone.utc)
                    lead_created = event.lead.created_at if event.lead else None
                    if lead_created and lead_created.tzinfo is None:
                        lead_created = lead_created.replace(tzinfo=timezone.utc)

                    if (ev_created and ev_created < rec_watermark) or (lead_created and lead_created < rec_watermark):
                        is_hist = getattr(event.lead, "historical_import", False) if event.lead else False
                        is_opted_out = getattr(event.lead, "opted_out", False) if event.lead else False
                        if is_hist or is_opted_out:
                            event.delivery_status = "SKIPPED_HISTORICAL"
                            event.whatsapp_status = "SKIPPED_HISTORICAL"
                            db.commit()
                            logger.info(
                                f"RECOVERY_TASK_SKIPPED | lead_id={event.lead_id} | comm_event_id={event.id} | "
                                f"RECOVERY_SKIP_REASON=historical_or_opted_out"
                            )
                            continue
                        else:
                            # Legitimate pending task older than watermark must be recovered
                            logger.info(
                                f"RECOVERY_ELIGIBLE_BUT_OLDER_THAN_WATERMARK | lead_id={event.lead_id} | "
                                f"comm_event_id={event.id} | created_at={ev_created.isoformat() if ev_created else 'none'} | "
                                f"recovery_watermark={rec_watermark_iso} | recovery_generation={rec_gen} | "
                                f"status={event.delivery_status} | action=recover"
                            )
                            logger.info(f"RECOVERY_TASK_RESTORED | lead_id={event.lead_id} | comm_event_id={event.id}")

                is_internal_group = (
                    event.channel == "crm_group"
                    or event.message_type == "CRM_NOTIFICATION"
                    or (event.recipient and "@g.us" in str(event.recipient))
                )
                is_live_reply_event = event.message_type in ("AI_REPLY", "USER_REPLY")
                if not is_internal_group and event.lead_id:
                    if is_live_reply_event:
                        from app.services.consent_service import ConsentService
                        reply_eval = ConsentService.evaluate_reply_eligibility(
                            db,
                            lead=event.lead,
                            lead_id=event.lead_id,
                            has_inbound_context=True,
                        )
                        if not reply_eval.granted:
                            event.delivery_status = "OPTED_OUT" if reply_eval.status == "OPTED_OUT" else "SUPPRESSED"
                            event.failure_reason = f"Recovery suppressed: {reply_eval.exclusion_reason}"
                            db.commit()
                            logger.info(
                                f"RECOVERY_TASK_SUPPRESSED_BY_POLICY | lead_id={event.lead_id} | "
                                f"comm_event_id={event.id} | reason={reply_eval.exclusion_reason}"
                            )
                            continue
                    else:
                        from app.services.consent_service import evaluate_lead_consent, resolve_whatsapp_authorization
                        consent_ch = "email" if task_type == "email" else "whatsapp"
                        if consent_ch == "whatsapp":
                            consent_res = resolve_whatsapp_authorization(
                                db,
                                event.lead,
                                lead_id=event.lead_id,
                                template_name=getattr(event, "template_name", None),
                                message_type=event.message_type,
                                message_purpose=(
                                    None
                                    if event.message_type in ("WELCOME_WHATSAPP", "WELCOME_MESSAGE")
                                    else "MARKETING"
                                ),
                                sync_persisted_evidence=True,
                            )
                        else:
                            consent_purpose = "ENQUIRY_RESPONSE" if event.message_type == "WELCOME_EMAIL" else "MARKETING"
                            consent_res = evaluate_lead_consent(
                                db, event.lead, consent_ch, lead_id=event.lead_id, message_purpose=consent_purpose
                            )
                        if not consent_res.allowed:
                            supp_st = "OPTED_OUT" if consent_res.status == "OPTED_OUT" else "SUPPRESSED"
                            event.delivery_status = supp_st
                            if consent_ch == "email":
                                event.email_status = supp_st
                            else:
                                event.whatsapp_status = supp_st
                            event.suppression_reason = consent_res.reason
                            event.failure_reason = f"Recovery suppressed: {consent_res.reason}"
                            if not event.wamid:
                                event.sent_at = None
                            db.commit()
                            self._log_queue_transition(
                                lane="EMAIL" if consent_ch == "email" else QueueLane.CUSTOMER_META,
                                event_id=event.id,
                                lead_id=event.lead_id,
                                from_state="QUEUED",
                                to_state=supp_st,
                                reason=consent_res.reason,
                                request_id=f"rec_{event.id}",
                                meta_called=False,
                            )
                            logger.info(
                                f"RECOVERY_TASK_SUPPRESSED_BY_CONSENT | lead_id={event.lead_id} | "
                                f"comm_event_id={event.id} | channel={consent_ch} | reason={consent_res.reason}"
                            )
                            continue

                tmpl_params = event.template_params
                if event.message_type == "WELCOME_WHATSAPP" and not tmpl_params:
                    from app.services.meta_template_registry import MetaTemplateRegistry
                    t_name = (
                        event.template_name
                        or getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
                        or "aa_freshlead_welcome_v1"
                    ).strip()
                    if event.lead is not None:
                        _, tmpl_params = MetaTemplateRegistry.extract_parameters_for_template(t_name, event.lead)
                        event.template_params = tmpl_params
                        try:
                            db.commit()
                        except Exception:
                            pass

                lane_init = self._get_lane(task_type, {"channel": event.channel, "group_name": event.channel == "crm_group" or (event.recipient and "@g.us" in event.recipient)})
                if lane_init == QueueLane.CUSTOMER_META:
                    init_msg_type = self.resolve_customer_meta_message_type({"template_name": event.template_name, "message": event.message}, event) or ("template" if event.template_name else "text")
                else:
                    init_msg_type = event.message_type or ("CRM_NOTIFICATION" if lane_init == QueueLane.CRM_BAILEYS else "WELCOME_EMAIL")

                payload = {
                    "lead_id": event.lead_id,
                    "name": event.lead.name if event.lead else None,
                    "message": event.message,
                    "event_id": event.id,
                    "template_name": event.template_name,
                    "template_params": tmpl_params,
                    "message_version": event.message_version,
                    "message_type": init_msg_type,
                    "original_message_type": event.message_type,
                    "is_recovery": True,
                }
                if event.message_type in ("AI_REPLY", "USER_REPLY") and event.message_version and event.message_version != "1.0":
                    payload["inbound_wamid"] = event.message_version
                
                if task_type == "whatsapp":
                    if event.channel == "crm_group" or (event.recipient and "@g.us" in event.recipient):
                        payload["group_name"] = event.recipient
                    else:
                        payload["phone"] = event.recipient
                else:
                    payload["email"] = event.recipient

                if event.message_type == "WELCOME_WHATSAPP":
                    payload["welcome_whatsapp"] = True
                elif event.message_type == "CRM_NOTIFICATION":
                    payload["crm_notification"] = True
                elif event.message_type and "CAMPAIGN_DAY_" in str(event.message_type):
                    try:
                        day = int(str(event.message_type).split("_")[-1])
                        payload["next_day"] = day
                    except Exception:
                        payload["next_day"] = 1

                req_id = f"rec_{event.id}_{int(time.time())}"
                payload["_queued_at"] = time.time()

                if event.message_type == "WELCOME_WHATSAPP" or payload.get("welcome_whatsapp"):
                    logger.info(
                        f"[{req_id}] GREETING_PARAMS_QUEUE_DESERIALIZED | event_id={event.id} | "
                        f"lead_id={event.lead_id} | template={event.template_name} | "
                        f"params={tmpl_params} | params_count={len(tmpl_params) if tmpl_params else 0}"
                    )

                task_key = self._generate_task_key(task_type, payload)

                if task_key not in self._pending_tasks:
                    self._pending_tasks.add(task_key)
                    self._sequence += 1
                    
                    # Forensic Priority Mapping: Candidate greetings remain P1; AI replies remain P0
                    rec_prio = QueuePriority.RECOVERED_TASK
                    if payload.get("welcome_whatsapp") or event.message_type == "WELCOME_WHATSAPP":
                        rec_prio = QueuePriority.WELCOME_WHATSAPP
                    elif event.message_type in ("AI_REPLY", "USER_REPLY") or payload.get("message_type") in ("AI_REPLY", "USER_REPLY"):
                        rec_prio = QueuePriority.USER_REPLY
                    elif event.message_type and "CAMPAIGN_DAY_" in str(event.message_type):
                        rec_prio = QueuePriority.CAMPAIGN
                    elif event.message_type in ("FOLLOW_UP", "INITIAL_FOLLOWUP", "INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H"):
                        rec_prio = QueuePriority.INITIAL_FOLLOWUP
                    elif payload.get("crm_notification") or event.message_type == "CRM_NOTIFICATION":
                        rec_prio = QueuePriority.CRM_NOTIFICATION

                    payload["queue_priority"] = rec_prio
                    payload["message_category"] = self.resolve_outbound_category(payload, priority=rec_prio, event=event).value

                    lane = self._get_lane(task_type, payload)
                    if lane == QueueLane.CRM_BAILEYS:
                        payload["message_type"] = event.message_type or "CRM_NOTIFICATION"
                        target_queue = self._crm_queue
                        target_event = self._crm_event
                    elif lane == QueueLane.EMAIL:
                        payload["message_type"] = event.message_type or "WELCOME_EMAIL"
                        target_queue = self._email_queue
                        target_event = self._email_event
                    else:
                        canonical_type = self.resolve_customer_meta_message_type(payload, event) or ("template" if event.template_name else "text")
                        payload["message_type"] = canonical_type
                        if not event.message_type:
                            event.message_type = canonical_type
                            try:
                                db.commit()
                            except Exception:
                                db.rollback()
                        target_queue = self._customer_queue
                        target_event = self._customer_event

                    heapq.heappush(
                        target_queue,
                        (rec_prio, self._sequence, task_type, payload, req_id, task_key)
                    )
                    target_event.set()
                    if lane == QueueLane.CUSTOMER_META:
                        self._customer_path_observed = True
                        self._customer_last_enqueued_at = datetime.now(tz=timezone.utc).isoformat()
                        self._queue_event.set()
                    recovered_count += 1
            
            if recovered_count > 0:
                logger.info(f"[QUEUE_RECOVERY_COMPLETE] Loaded {recovered_count} recovered tasks across lanes. Candidate depth: {len(self._customer_queue)}, CRM depth: {len(self._crm_queue)}")
        finally:
            db.close()

    async def recover_catchup_campaign_tasks(
        self,
        campaign_id: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """
        Durable recovery of authorized catch-up tasks from PostgreSQL communication_events.
        Authorized when CATCHUP_CAMPAIGN_ENABLED=True even if OUTBOUND_AUTOMATION_ENABLED=False.
        """
        if not getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False):
            logger.info("[CATCHUP_RECOVERY] CATCHUP_CAMPAIGN_ENABLED is false; skipping catchup recovery.")
            return {"status": "SKIPPED", "reason": "CATCHUP_CAMPAIGN_ENABLED_FALSE"}

        from app.services.catchup_campaign_service import CatchupCampaignService
        db = SessionLocal()
        try:
            result = CatchupCampaignService.recover_queued_events(
                db=db,
                outbound_q=self,
                campaign_id=campaign_id,
                limit=limit,
            )
            return result
        except Exception as e:
            logger.error(f"[CATCHUP_RECOVERY_ERROR] Error during catchup recovery: {e}", exc_info=True)
            return {"status": "ERROR", "error": str(e)}
        finally:
            db.close()

    async def _catchup_poller_loop(self):
        """
        Periodic background poller for durable catch-up tasks.
        Bridges tasks queued by short-lived CLI processes into long-running backend workers.
        Active only when CATCHUP_CAMPAIGN_ENABLED=True.

        Implements adaptive backoff:
        - Sleep 10 s if new events were recovered (active drain).
        - Sleep 30 s if all candidates were already in-flight (workers busy).
        - Sleep 60 s after 3+ consecutive idle polls (nothing pending in DB at all).
        """
        _idle_streak = 0  # consecutive polls that recovered 0 new events
        _base_sleep = 10.0
        _in_flight_sleep = 30.0
        _idle_sleep = 60.0
        _idle_streak_threshold = 3

        while self.running:
            try:
                await asyncio.sleep(_base_sleep)
                if not getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False):
                    _idle_streak = 0
                    continue
                # If memory queues have capacity, recover pending catchup tasks from PostgreSQL
                if len(self._customer_queue) < 10 or len(self._email_queue) < 10:
                    result = await self.recover_catchup_campaign_tasks(limit=10)
                    recovered = result.get("recovered_count", 0) if isinstance(result, dict) else 0
                    in_flight = result.get("in_flight_count", 0) if isinstance(result, dict) else 0

                    if recovered > 0:
                        # Active recovery — reset streak, poll quickly
                        _idle_streak = 0
                        _base_sleep = 10.0
                    elif in_flight > 0:
                        # Events are in-flight (workers processing) — back off briefly
                        _idle_streak = 0
                        _base_sleep = _in_flight_sleep
                        logger.debug(
                            f"[CATCHUP_POLLER] All {in_flight} candidates already in-flight; "
                            f"backing off to {_in_flight_sleep:.0f}s"
                        )
                    else:
                        # Nothing pending in DB at all — extend sleep progressively
                        _idle_streak += 1
                        if _idle_streak >= _idle_streak_threshold:
                            _base_sleep = _idle_sleep
                            logger.debug(
                                f"[CATCHUP_POLLER] No pending events for {_idle_streak} consecutive polls; "
                                f"backing off to {_idle_sleep:.0f}s"
                            )
                        else:
                            _base_sleep = 10.0
                else:
                    # Queues are full — no recovery needed
                    _idle_streak = 0
                    _base_sleep = 10.0
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[CATCHUP_POLLER_ERROR] Error in catchup poller loop: {e}")
                _base_sleep = 10.0
                await asyncio.sleep(5.0)


    async def stop(self):
        self.running = False
        if self.heartbeat_task:
            self.heartbeat_task.cancel()
        if self.catchup_poller_task:
            self.catchup_poller_task.cancel()
        for worker in (self.customer_worker_task, self.crm_worker_task, self.email_worker_task, self.worker_task):
            if worker:
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass
        logger.info("Outbound message queue workers stopped ✅")

    async def pop_next_whatsapp_task(self) -> Optional[Tuple]:
        """Pop the highest priority WhatsApp task from candidate queue, then CRM queue."""
        async with self._queue_lock:
            for q in (self._customer_queue, self._crm_queue):
                if q:
                    for idx, item in enumerate(q):
                        if item[2] == 'whatsapp':
                            popped = q.pop(idx)
                            heapq.heapify(q)
                            return popped
            return None

    def requeue_whatsapp_task(self, payload: Dict[str, Any], request_id: str, task_key: str, priority: int = 1):
        """Re-enqueue a failed WhatsApp task into its designated lane queue."""
        self._sequence += 1
        payload["_queued_at"] = time.time()
        self._pending_tasks.add(task_key)
        lane = self._get_lane("whatsapp", payload)
        if lane == QueueLane.CRM_BAILEYS:
            heapq.heappush(
                self._crm_queue,
                (priority, self._sequence, "whatsapp", payload, request_id, task_key)
            )
            self._crm_event.set()
        else:
            heapq.heappush(
                self._customer_queue,
                (priority, self._sequence, "whatsapp", payload, request_id, task_key)
            )
            self._customer_event.set()
            self._queue_event.set()

    async def _customer_worker(self):
        """
        Dedicated Worker for Candidate WhatsApp Traffic (Meta Cloud API).
        Guarantees:
          - Authoritative singleton gate with DB-backed lease/lock (customer_meta_send_gate).
          - Strict 5-minute pacing (WhatsAppPacingState id=1) between consecutive customer sends.
          - P0 user replies bypass pacing and dispatch immediately.
          - Non-P0 messages (greetings, campaigns, followups, recovery) respect pacing.
          - Strictly sequential dispatch to prevent concurrent bursts to Meta Graph API.
          - Non-blocking automatic wakeup on pacing window expiration without requiring new enqueue.
        """
        gate_lock_key = "customer_meta_send_gate"
        while self.running:
            try:
                # 0. Keep automation disabled except for queued live AI replies and authorized catch-up tasks.
                if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
                    has_live_reply = any(
                        self._is_live_ai_reply(item[2], item[3], item[0])
                        for item in self._customer_queue
                    )
                    has_catchup = getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False) and any(
                        item[3].get("is_catchup_campaign", False)
                        for item in self._customer_queue
                    )
                    if not has_live_reply and not has_catchup:
                        await asyncio.sleep(2.0)
                        continue

                # 1. If queue empty: wait for queue signal
                if not self._customer_queue:
                    logger.debug(
                        "CUSTOMER_META_WORKER_STATE | state=IDLE | queue_depth=0 | "
                        "cooldown_remaining=0.0 | next_eligible_at=none"
                    )
                    try:
                        await asyncio.wait_for(self._customer_event.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass
                    self._customer_event.clear()
                    continue

                queue_depth = len(self._customer_queue)

                # Check for P0 (AI_REPLY / user replies) which bypass pacing
                p0_index = next(
                    (
                        i for i, item in enumerate(self._customer_queue)
                        if self._is_live_ai_reply(item[2], item[3], item[0])
                    ),
                    None
                )

                # Query authoritative persistent DB pacing state and Meta account quality rating
                pacing_interval = getattr(settings, "WHATSAPP_SEND_INTERVAL_SECONDS", 300)
                now_utc = datetime.now(tz=timezone.utc)
                last_send = None
                meta_quality_red = False
                db_st = SessionLocal()
                try:
                    from app.models import MetaAccountState, WhatsAppPacingState
                    pstate = db_st.query(WhatsAppPacingState).filter(WhatsAppPacingState.id == 1).first()
                    if pstate and pstate.last_send_at:
                        last_send = pstate.last_send_at
                        if last_send.tzinfo is None:
                            last_send = last_send.replace(tzinfo=timezone.utc)
                    meta_state = db_st.query(MetaAccountState).filter(MetaAccountState.id == 1).first()
                    if meta_state and str(getattr(meta_state, "quality_rating", "") or "").upper() == "RED":
                        meta_quality_red = True
                except Exception as st_err:
                    logger.error(f"CUSTOMER_META_WORKER_ERROR | error_type=db_pacing_query | error={st_err}")
                finally:
                    db_st.close()

                cooldown_remaining = 0.0
                next_eligible_at_str = "immediate"
                last_dispatch_str = last_send.isoformat() if last_send else "none"

                if meta_quality_red and p0_index is None:
                    cooldown_remaining = max(float(pacing_interval), 300.0)
                    next_eligible_at_str = (now_utc + timedelta(seconds=cooldown_remaining)).isoformat()
                    logger.warning(
                        f"CUSTOMER_META_QUALITY_THROTTLED | quality_rating=RED | "
                        f"queue_depth={queue_depth} | sleep_seconds={cooldown_remaining:.1f}"
                    )
                elif last_send is not None:
                    next_eligible_dt = last_send + timedelta(seconds=pacing_interval)
                    next_eligible_at_str = next_eligible_dt.isoformat()
                    elapsed = (now_utc - last_send).total_seconds()
                    if elapsed < pacing_interval:
                        cooldown_remaining = max(0.0, pacing_interval - elapsed)

                # P0 tasks bypass pacing
                if p0_index is not None:
                    cooldown_remaining = 0.0
                    candidate_index = p0_index
                else:
                    candidate_index = 0

                # 2. If queue non-empty and pacing cooldown > 0:
                if cooldown_remaining > 0 and p0_index is None:
                    logger.info(
                        f"CUSTOMER_META_WORKER_STATE | state=WAITING_FOR_PACING | "
                        f"queue_depth={queue_depth} | cooldown_remaining={cooldown_remaining:.1f} | "
                        f"next_eligible_at={next_eligible_at_str}"
                    )
                    logger.info(
                        f"CUSTOMER_META_WAITING_FOR_PACING | queue_depth={queue_depth} | "
                        f"sleep_until={next_eligible_at_str} | seconds={cooldown_remaining:.1f}"
                    )

                    # Sleep/wait until min(next pacing eligibility, queue wakeup, shutdown)
                    # We invoke asyncio.sleep directly to allow test instrumentation and precise timing,
                    # while racing it against _customer_event to wake immediately if a P0 task arrives.
                    sleep_task = asyncio.create_task(asyncio.sleep(cooldown_remaining))
                    event_task = asyncio.create_task(self._customer_event.wait())
                    try:
                        done, pending = await asyncio.wait(
                            [sleep_task, event_task],
                            return_when=asyncio.FIRST_COMPLETED
                        )
                    finally:
                        for task in (sleep_task, event_task):
                            if not task.done():
                                task.cancel()
                                try:
                                    await task
                                except asyncio.CancelledError:
                                    pass

                    self._customer_event.clear()
                    # 3. When pacing eligibility is reached:
                    # Immediately re-run authoritative eligibility check
                    continue

                # 3. Pacing eligibility is reached (or P0 ready)
                logger.info(
                    f"CUSTOMER_META_PACING_READY | queue_depth={queue_depth} | "
                    f"now={now_utc.isoformat()} | last_dispatch={last_dispatch_str} | "
                    f"next_eligible_at={next_eligible_at_str} | cooldown_remaining={cooldown_remaining:.1f}"
                )
                logger.info(
                    f"CUSTOMER_META_WORKER_STATE | state=PACING_READY | "
                    f"queue_depth={queue_depth} | cooldown_remaining={cooldown_remaining:.1f} | "
                    f"next_eligible_at={next_eligible_at_str}"
                )

                # 4. Acquire singleton lock for short selection/claim transaction
                db_lock = SessionLocal()
                lock_acquired = False
                try:
                    from app.utils.lock_manager import DBLockManager
                    lock_acquired = await DBLockManager.acquire_job_lock(
                        db_lock, gate_lock_key, ttl_seconds=60, timeout_seconds=1
                    )
                except Exception as lock_err:
                    logger.warning(f"Error acquiring customer_meta_send_gate: {lock_err}")
                    lock_acquired = True  # fallback if DB locks unavailable in test mode
                finally:
                    db_lock.close()

                if not lock_acquired:
                    logger.warning(
                        f"CUSTOMER_META_DISPATCH_BLOCKED | reason=lock_busy | "
                        f"queue_depth={queue_depth} | pacing_state=ready | lock_state=locked_by_other"
                    )
                    await asyncio.sleep(2.0)
                    continue

                task_to_dispatch = None
                try:
                    if not self._customer_queue:
                        logger.warning(
                            f"CUSTOMER_META_DISPATCH_BLOCKED | reason=queue_empty_under_lock | "
                            f"queue_depth=0 | pacing_state=ready | lock_state=acquired"
                        )
                        continue

                    # Re-verify candidate index in case of concurrent changes
                    if p0_index is not None:
                        p0_idx_recheck = next(
                            (i for i, item in enumerate(self._customer_queue) if self._is_live_ai_reply(item[2], item[3], item[0])),
                            None
                        )
                        candidate_index = p0_idx_recheck if p0_idx_recheck is not None else 0
                    else:
                        candidate_index = 0

                    if candidate_index >= len(self._customer_queue):
                        candidate_index = 0

                    priority, seq, task_type, payload, request_id, task_key = self._customer_queue.pop(candidate_index)
                    heapq.heapify(self._customer_queue)

                    # Defensive validation: ensure message_type is populated before logging/dispatch
                    msg_type = payload.get("message_type")
                    if not msg_type:
                        resolved_type = self.resolve_customer_meta_message_type(payload)
                        if resolved_type:
                            payload["message_type"] = resolved_type
                            logger.warning(
                                f"[{request_id}] CUSTOMER_META_MESSAGE_TYPE_RESOLVED_DEFENSIVE | "
                                f"lead_id={payload.get('lead_id')} | event_id={payload.get('event_id')} | "
                                f"resolved_type={resolved_type}"
                            )
                        else:
                            logger.error(
                                f"[{request_id}] CUSTOMER_META_TASK_DROPPED_INVALID_METADATA | "
                                f"lead_id={payload.get('lead_id')} | event_id={payload.get('event_id')} | "
                                f"error=unresolvable_message_type_null | action=abort_dispatch"
                            )
                            logger.warning(
                                f"CUSTOMER_META_DISPATCH_BLOCKED | reason=unresolvable_message_type | "
                                f"queue_depth={len(self._customer_queue)} | pacing_state=ready | lock_state=acquired"
                            )
                            if payload.get("event_id"):
                                self._update_event_status(
                                    payload["event_id"],
                                    "FAILED",
                                    "Dropped: customer meta task reached selection with unresolvable message_type=NULL"
                                )
                            continue

                    # 6. Log CUSTOMER_META_TASK_SELECTED
                    logger.info(
                        f"[{request_id}] CUSTOMER_TASK_SELECTED | lead_id={payload.get('lead_id')} | "
                        f"event_id={payload.get('event_id')} | queue_remaining={len(self._customer_queue)} | "
                        f"priority={priority} | channel={task_type} | message_type={payload.get('message_type')}"
                    )
                    logger.info(
                        f"[{request_id}] CUSTOMER_META_TASK_SELECTED | lead_id={payload.get('lead_id')} | "
                        f"event_id={payload.get('event_id')} | queue_remaining={len(self._customer_queue)} | "
                        f"priority={priority} | channel={task_type} | message_type={payload.get('message_type')}"
                    )
                    logger.info(
                        f"[{request_id}] CUSTOMER_TASK_LOADED | task_type={task_type} | "
                        f"priority={priority} | event_id={payload.get('event_id')} | queue_remaining={len(self._customer_queue)}"
                    )

                    # Pre-stamp WhatsAppPacingState(id=1) immediately to block concurrent loops/instances.
                    # Remember previous timestamp so local pre-dispatch suppressions (e.g. revoked consent)
                    # can release the pacing window instead of stalling the queue for 300s with no send.
                    payload["_meta_call_attempted"] = False
                    payload["_pacing_prev_last_send_at"] = last_send
                    payload["_pacing_prestamp_at"] = None
                    if not self._is_live_ai_reply(task_type, payload, priority):
                        db_p = SessionLocal()
                        try:
                            from app.models import WhatsAppPacingState
                            pstate = db_p.query(WhatsAppPacingState).filter(WhatsAppPacingState.id == 1).first()
                            now_stamp = datetime.now(tz=timezone.utc)
                            if not pstate:
                                pstate = WhatsAppPacingState(id=1, last_send_at=now_stamp, hourly_send_count=0)
                                db_p.add(pstate)
                            else:
                                payload["_pacing_prev_last_send_at"] = pstate.last_send_at
                                pstate.last_send_at = now_stamp
                            db_p.commit()
                            payload["_pacing_prestamp_at"] = now_stamp
                        except Exception as pst_err:
                            logger.error(f"CUSTOMER_META_WORKER_ERROR | error_type=db_pacing_prestamp | error={pst_err}")
                            try:
                                db_p.rollback()
                            except Exception:
                                pass
                        finally:
                            db_p.close()

                    task_to_dispatch = (task_type, payload, request_id, task_key, priority)

                finally:
                    # Release lock immediately after the short selection/claim transaction
                    db_rel = SessionLocal()
                    try:
                        from app.utils.lock_manager import DBLockManager
                        DBLockManager.release_job_lock(db_rel, gate_lock_key)
                    except Exception:
                        pass
                    finally:
                        db_rel.close()

                if not task_to_dispatch:
                    continue

                task_type, payload, request_id, task_key, priority = task_to_dispatch

                # Backpressure Check
                queue_depth = len(self._customer_queue)
                if queue_depth > getattr(settings, "BACKPRESSURE_QUEUE_THRESHOLD", 10) and priority >= QueuePriority.CAMPAIGN:
                    logger.warning(f"[BACKPRESSURE] Candidate queue size ({queue_depth}) exceeds threshold. Yielding briefly.")
                    await asyncio.sleep(0.1)

                queued_at = payload.get("_queued_at")
                if queued_at:
                    age = time.time() - queued_at
                    if age > 10.0:
                        logger.warning(
                            f"[{request_id}] CUSTOMER_QUEUE_DELAYED | "
                            f"task_type={task_type} | age={age:.1f}s | "
                            f"priority={priority} | message_preview={str(payload.get('message', ''))[:60]!r}"
                        )

                logger.info(
                    f"[{request_id}] CUSTOMER_WORKER_POP | task_type={task_type} | "
                    f"priority={priority} | queue_remaining={len(self._customer_queue)}"
                )

                # 7. Dispatch exactly ONE task sequentially
                ev_id_active = payload.get("event_id") or payload.get("communication_event_id")
                if ev_id_active:
                    self._active_customer_event_ids.add(ev_id_active)
                logger.info(
                    f"CUSTOMER_META_WORKER_STATE | state=DISPATCHING | "
                    f"queue_depth={len(self._customer_queue)} | cooldown_remaining=0.0 | "
                    f"next_eligible_at=in_progress"
                )
                try:
                    await self._bounded_run(task_type, payload, request_id, task_key, priority)
                finally:
                    if ev_id_active:
                        self._active_customer_event_ids.discard(ev_id_active)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"CUSTOMER_META_WORKER_ERROR | error_type=worker_loop_exception | error={e}")
                await asyncio.sleep(1)

    async def _crm_worker(self):
        """
        Dedicated Worker for Internal CRM Baileys Notifications.
        Guarantees:
          - Completely isolated from Meta customer traffic.
          - Never touches WhatsAppPacingState(id=1). Uses id=2.
          - Operates concurrently with customer lane.
        """
        while self.running:
            try:
                await asyncio.wait_for(self._crm_event.wait(), timeout=2.0)
                self._crm_event.clear()

                while self._crm_queue and self.running:
                    priority, seq, task_type, payload, request_id, task_key = heapq.heappop(self._crm_queue)

                    logger.info(
                        f"[{request_id}] CRM_TASK_LOADED | task_type={task_type} | "
                        f"priority={priority} | event_id={payload.get('event_id')} | crm_remaining={len(self._crm_queue)}"
                    )

                    # Wrap task execution in semaphore for bounded concurrency
                    asyncio.create_task(
                        self._bounded_run(task_type, payload, request_id, task_key, priority)
                    )

            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"CRM queue worker loop error: {e}")
                await asyncio.sleep(1)

    async def _email_worker(self):
        """
        Dedicated Worker for Email Outbound Tasks.
        Runs independently of WhatsApp bridge pause state.
        """
        while self.running:
            try:
                # 0. Safety Switch Guard (allowed if global automation enabled or authorized catch-up campaign)
                if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
                    has_catchup = getattr(settings, "CATCHUP_CAMPAIGN_ENABLED", False) and any(
                        item[3].get("is_catchup_campaign", False)
                        for item in self._email_queue
                    )
                    if not has_catchup:
                        await asyncio.sleep(2.0)
                        continue

                await asyncio.wait_for(self._email_event.wait(), timeout=2.0)
                self._email_event.clear()

                while self._email_queue and self.running:
                    priority, seq, task_type, payload, request_id, task_key = heapq.heappop(self._email_queue)

                    logger.info(
                        f"[{request_id}] EMAIL_TASK_LOADED | task_type={task_type} | "
                        f"priority={priority} | event_id={payload.get('event_id')} | email_remaining={len(self._email_queue)}"
                    )

                    asyncio.create_task(
                        self._bounded_run(task_type, payload, request_id, task_key, priority)
                    )

            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Email queue worker loop error: {e}")
                await asyncio.sleep(1)

    async def _worker(self):
        """Backwards-compatibility alias for customer worker."""
        await self._customer_worker()

    async def _bounded_run(self, task_type: str, payload: Dict, request_id: str, task_key: str, priority: int = QueuePriority.CAMPAIGN):
        """FIX-13: Wrap task execution in semaphore for bounded concurrency."""
        async with self._send_semaphore:
            await self.run_task_with_retry(task_type, payload, request_id, task_key, priority)

    async def run_task_with_retry(self, task_type: str, payload: Dict[str, Any], request_id: str, task_key: str, priority: int = QueuePriority.CAMPAIGN):
        event_id = payload.get("event_id") or payload.get("communication_event_id")
        if event_id:
            payload["event_id"] = event_id
            db_claim = SessionLocal()
            try:
                claimed, comm_ev, claim_reason = crud.claim_communication_event_for_send(
                    db_claim, event_id, worker_id=request_id
                )
                if not claimed:
                    logger.warning(
                        f"[{request_id}] DUPLICATE_SEND_BLOCKED | event_id={event_id} | "
                        f"lead_id={payload.get('lead_id')} | reason={claim_reason}"
                    )
                    self._restore_pacing_state_if_unsent(payload, request_id, reason=claim_reason)
                    self._log_queue_transition(
                        lane=self._get_lane(task_type, payload),
                        event_id=event_id,
                        lead_id=payload.get("lead_id"),
                        from_state="SELECTED",
                        to_state="SKIPPED",
                        reason=claim_reason,
                        request_id=request_id,
                        meta_called=False,
                    )
                    self._pending_tasks.discard(task_key)
                    return
            finally:
                db_claim.close()

        # RE-VALIDATE outbound policy before sending (handles idempotency, rate limits, and state checks)
        if task_type in ('whatsapp', 'whatsapp_template'):
            from app.services.outbound_policy import OutboundPolicyManager
            db = SessionLocal()
            try:
                effective_prio = payload.get("queue_priority", priority)
                category = self.resolve_outbound_category(payload, priority=effective_prio)
                inbound_wamid = self._extract_inbound_id(payload)
                has_inbound_ctx = self._has_inbound_context(payload, db)

                logger.info(
                    f"[{request_id}] OUTBOUND_CATEGORY_AFTER_RETRIEVAL | event_id={event_id} | "
                    f"lead_id={payload.get('lead_id')} | message_category={category.value} | "
                    f"original_message_type={payload.get('original_message_type')} | "
                    f"payload_message_type={payload.get('message_type')} | priority={effective_prio}"
                )

                recipient = payload.get("phone") or payload.get("group_name") or "unknown"
                valid, reason = OutboundPolicyManager.validate_and_log_outbound(
                    db=db,
                    to=recipient,
                    message=payload.get("message", ""),
                    category=category,
                    originating_module="outbound_queue",
                    request_id=request_id,
                    lead_id=payload.get("lead_id"),
                    trigger_source="queue_execution",
                    idempotency_key=task_key,
                    queue_id=event_id,
                    inbound_wamid=inbound_wamid,
                    has_inbound_context=has_inbound_ctx,
                )
                if not valid:
                    # BUG-5 FIX: Distinguish retryable vs permanent suppression at send-time.
                    # Content-dedup "within 5s" is retryable: set a flag so the retry loop's
                    # first attempt raises a catchable exception, triggering 5s backoff that
                    # lets the dedup window expire before attempt 2. All other rejections
                    # (idempotency key, rate limit, source errors, consent) are permanent discards.
                    is_content_dedup = "identical content to same recipient within 5s" in reason
                    if is_content_dedup:
                        logger.warning(
                            f"[{request_id}] OUTBOUND_QUEUE_CONTENT_DEDUP_RETRYABLE | "
                            f"reason={reason} | action=entering_retry_loop"
                        )
                        payload["_content_dedup_retry"] = True
                    else:
                        is_opt_out = "OPTED_OUT" in reason.upper() or "opt_out" in reason.lower()
                        supp_status = "OPTED_OUT" if is_opt_out else "SUPPRESSED"
                        logger.warning(
                            f"[{request_id}] OUTBOUND_QUEUE_SUPPRESSED | event_id={event_id} | "
                            f"lead_id={payload.get('lead_id')} | status={supp_status} | reason={reason}"
                        )
                        if event_id:
                            self._update_event_status(
                                event_id,
                                supp_status,
                                error_msg=reason,
                                suppression_reason=reason,
                            )
                        self._restore_pacing_state_if_unsent(payload, request_id, reason=reason)
                        self._log_queue_transition(
                            lane=self._get_lane(task_type, payload),
                            event_id=event_id,
                            lead_id=payload.get("lead_id"),
                            from_state="PROCESSING",
                            to_state=supp_status,
                            reason=reason,
                            request_id=request_id,
                            meta_called=False,
                        )
                        self._pending_tasks.discard(task_key)
                        return
            finally:
                try:
                    db.close()
                except Exception:
                    pass

        max_attempts = 3
        success = False
        # FIX: initialise before the retry loop so that SessionWindowClosedError /
        # LeadOptedOutError break-paths (which never enter the except block that
        # normally sets this) cannot cause a NameError at line
        # `self.fail_whatsapp_task(..., is_permanent=is_non_retryable)`.
        is_non_retryable = False
        is_uncertain_timeout = False

        logger.info(
            f"[{request_id}] OUTBOUND_TASK_STARTED | task_type={task_type} | "
            f"event_id={event_id} | lead_id={payload.get('lead_id')}"
        )

        for attempt in range(max_attempts):
            # Only legacy Baileys tasks or group notifications wait on bridge pause
            is_legacy_bridge = (getattr(settings, "WHATSAPP_TRANSPORT", "cloud_api") == "baileys") or bool(payload.get("group_name"))
            while task_type == 'whatsapp' and is_legacy_bridge and self._paused and self.running:
                from app.services.bridge_readiness import get_bridge_readiness_watcher
                if get_bridge_readiness_watcher().is_stabilized():
                    self._paused = False
                    logger.info(f"[{request_id}] PIPELINE_RESUMED | channel=whatsapp | trigger=in_flight_poll_sync")
                    break
                logger.info(f"[{request_id}] OUTBOUND_QUEUE_PAUSED_WAIT | channel=whatsapp | waiting for resume...")
                await asyncio.sleep(1.0)

            try:
                # BUG-5 FIX: If a content-dedup suppression was detected in pre-validation,
                # raise a retryable exception on attempt 1 so the backoff gives the 5s dedup
                # window time to expire before attempt 2.
                if payload.get("_content_dedup_retry") and attempt == 0:
                    raise Exception("ContentDedupSuppressed: identical content within 5s (will retry after backoff)")

                logger.info(f"[{request_id}] OUTBOUND_QUEUE_ATTEMPT | type={task_type} | attempt={attempt + 1}/{max_attempts}")
                if task_type in ('whatsapp', 'whatsapp_template'):
                    await self._send_whatsapp(payload, request_id, task_type, priority)
                elif task_type == 'email':
                    await self._send_email(payload, request_id)
                
                success = True
                self._last_processed_timestamp = datetime.now(tz=timezone.utc).isoformat()
                break

            except Exception as e:
                error_str = str(e)
                self._last_error_str = error_str

                # Stamp WhatsApp last_send_at ONLY when an actual Meta/Baileys dispatch was attempted.
                # Local pre-dispatch suppressions/validation failures must NOT stall the queue for 300s.
                if task_type in ('whatsapp', 'whatsapp_template'):
                    if payload.get("_meta_call_attempted"):
                        is_crm = self._get_lane(task_type, payload) == QueueLane.CRM_BAILEYS
                        lane_pacing_id = 2 if is_crm else 1
                        db_st = SessionLocal()
                        try:
                            from app.models import WhatsAppPacingState
                            pstate = db_st.query(WhatsAppPacingState).filter(WhatsAppPacingState.id == lane_pacing_id).first()
                            if not pstate:
                                pstate = WhatsAppPacingState(id=lane_pacing_id)
                                db_st.add(pstate)
                            pstate.last_send_at = datetime.now(tz=timezone.utc)
                            db_st.commit()
                        except Exception:
                            pass
                        finally:
                            db_st.close()
                    else:
                        self._restore_pacing_state_if_unsent(payload, request_id, reason=error_str[:160])

                # Check for Window Closed or Opted Out (Clean Non-Crash Discards)
                from app.services.whatsapp_client import (
                    MetaRecipientNotAllowlistedError,
                    MetaTemplateNotFoundError,
                    MetaTemplateParamCountMismatchError,
                    SessionWindowClosedError,
                    LeadOptedOutError,
                )
                from app.services.email_service import PermanentSMTPError

                if isinstance(e, SessionWindowClosedError):
                    logger.warning(
                        f"[{request_id}] WHATSAPP_WINDOW_CLOSED | phone={payload.get('phone')} | "
                        f"lead_id={payload.get('lead_id')} | reason={error_str} | action=mark_deferred"
                    )
                    if event_id:
                        self._update_event_status(event_id, "DEFERRED", error_msg="Session window closed")
                    success = False
                    break

                if isinstance(e, LeadOptedOutError):
                    logger.warning(
                        f"[{request_id}] WHATSAPP_OPTED_OUT | phone={payload.get('phone')} | "
                        f"lead_id={payload.get('lead_id')} | reason={error_str} | action=discard"
                    )
                    if event_id:
                        self._update_event_status(
                            event_id,
                            "OPTED_OUT",
                            error_msg=error_str or "Lead opted out",
                            suppression_reason=error_str or "Lead opted out",
                        )
                    self._restore_pacing_state_if_unsent(payload, request_id, reason="lead_opted_out")
                    success = False
                    break

                # Check for uncertain provider/SMTP timeout on customer outbound sends:
                # never auto-resend an ambiguous timeout because provider may have accepted it.
                import httpx
                err_name_lower = type(e).__name__.lower()
                err_text_lower = error_str.lower()
                is_timeout_exc = (
                    isinstance(e, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException))
                    or "timeout" in err_name_lower
                    or "timed out" in err_text_lower
                )
                if is_timeout_exc and not payload.get("crm_notification"):
                    is_uncertain_timeout = True
                    is_non_retryable = True
                    logger.error(
                        f"[{request_id}] OUTBOUND_UNCERTAIN_TIMEOUT_NO_RETRY | task_type={task_type} | "
                        f"lead_id={payload.get('lead_id')} | error_cls={type(e).__name__} | "
                        f"error={error_str} | action=halt_no_auto_resend"
                    )
                    if event_id:
                        self._update_event_status(
                            event_id,
                            "UNCERTAIN_TIMEOUT",
                            error_msg=error_str,
                        )
                    schedule_id = payload.get("schedule_id")
                    if schedule_id:
                        db_to = SessionLocal()
                        try:
                            from app.models import LeadFollowupSchedule
                            sched = db_to.query(LeadFollowupSchedule).filter(LeadFollowupSchedule.id == schedule_id).first()
                            if sched and sched.status not in ("SENT", "DELIVERED", "COMPLETED"):
                                sched.status = "UNCERTAIN_TIMEOUT"
                                sched.last_error = error_str[:500]
                                db_to.commit()
                        except Exception as to_err:
                            logger.error(f"[{request_id}] Failed updating schedule UNCERTAIN_TIMEOUT: {to_err}")
                        finally:
                            db_to.close()
                    success = False
                    break

                # Check for local consent/policy suppression raised from _send_whatsapp:
                # preserve SUPPRESSED / OPTED_OUT status and NEVER overwrite it with DEAD_LETTER.
                if error_str.startswith("CONSENT_SUPPRESSED:") or error_str.startswith("WhatsApp suppressed:"):
                    self._restore_pacing_state_if_unsent(payload, request_id, reason=error_str[:160])
                    self._log_queue_transition(
                        lane=self._get_lane(task_type, payload),
                        event_id=event_id,
                        lead_id=payload.get("lead_id"),
                        from_state="PROCESSING",
                        to_state="SUPPRESSED",
                        reason=error_str,
                        request_id=request_id,
                        meta_called=False,
                    )
                    self._pending_tasks.discard(task_key)
                    return

                # Check for Non-Retryable Programming, Schema, or Permanent Errors
                from app.services.provider_error_classifier import MetaErrorClassifier
                import re as _re_err
                extracted_meta_code = None
                err_data_dict = getattr(e, "error_data", None)
                if isinstance(err_data_dict, dict):
                    inner_err = err_data_dict.get("error", {})
                    if isinstance(inner_err, dict) and inner_err.get("code") is not None:
                        extracted_meta_code = inner_err.get("code")
                if extracted_meta_code is None:
                    m_code = _re_err.search(r"\b(131049|130472|131026|131030|131031|131047|131051|131057|132000|132001|132005|132007|132012|133010|190)\b", error_str)
                    if m_code:
                        extracted_meta_code = int(m_code.group(1))
                is_meta_retryable = True
                if task_type in ('whatsapp', 'whatsapp_template'):
                    is_meta_retryable = MetaErrorClassifier.is_retryable(code=extracted_meta_code, message=error_str)

                is_non_retryable = (
                    isinstance(e, (
                        AttributeError,
                        TypeError,
                        ValueError,
                        KeyError,
                        IndexError,
                        NotImplementedError,
                        MetaRecipientNotAllowlistedError,
                        MetaTemplateNotFoundError,
                        MetaTemplateParamCountMismatchError,
                        PermanentSMTPError,
                    ))
                    or not is_meta_retryable
                    or "131030" in error_str
                    or "132001" in error_str
                    or "132000" in error_str
                    or "131049" in error_str
                    or "130472" in error_str
                    or "131026" in error_str
                    or "code=190" in error_str.lower()
                    or "code': 190" in error_str.lower()
                    or '"code": 190' in error_str.lower()
                )

                if is_non_retryable:
                    logger.error(
                        f"[{request_id}] OUTBOUND_NON_RETRYABLE_ERROR | task_type={task_type} | "
                        f"error_cls={type(e).__name__} | error={error_str} | action=fail_immediately_no_retry"
                    )
                    if payload.get("message_type") == "FOLLOW_UP" or str(payload.get("trigger_source", "")).startswith("initial_followup"):
                        logger.error(f"[{request_id}] FOLLOWUP_DEAD_LETTERED | lead_id={payload.get('lead_id')} | reason={error_str}")
                    
                    prov_cls = MetaErrorClassifier.classify(code=extracted_meta_code, message=error_str) if task_type in ('whatsapp', 'whatsapp_template') else None
                    if event_id:
                        self._update_event_status(
                            event_id,
                            "DEAD_LETTER",
                            error_msg=error_str,
                            provider_error_code=prov_cls.code if prov_cls else None,
                            provider_error_title=prov_cls.title if prov_cls else None,
                            provider_error_message=prov_cls.message if prov_cls else None,
                            provider_error_details=prov_cls.details or error_str if prov_cls else None,
                        )
                    try:
                        self._log_dead_letter_queue(task_type, payload, request_id, error_str, attempt + 1)
                    except Exception:
                        pass
                    success = False
                    break

                if "ContentDedupSuppressed" in error_str:
                    logger.warning(f"[{request_id}] OUTBOUND_QUEUE_RETRYING | reason=ContentDedupSuppressed | attempt={attempt + 1}")
                    await asyncio.sleep(6.0)
                    continue

                logger.warning(f"[{request_id}] OUTBOUND_QUEUE_ATTEMPT_FAILED | attempt={attempt + 1} | error={e}")
                if attempt < max_attempts - 1:
                    # Retry backoff schedule (30s, 120s, 300s)
                    backoff_seconds = [30, 120, 300][attempt] if attempt < 3 else 300
                    if event_id:
                        self._update_event_status(event_id, "RETRYING", error_msg=error_str)
                    logger.info(f"[{request_id}] OUTBOUND_QUEUE_BACKOFF | sleeping {backoff_seconds}s")
                    await asyncio.sleep(backoff_seconds)
                else:
                    prov_cls = MetaErrorClassifier.classify(code=extracted_meta_code, message=error_str) if task_type in ('whatsapp', 'whatsapp_template') else None
                    if event_id:
                        self._update_event_status(
                            event_id,
                            "DEAD_LETTER",
                            error_msg=error_str,
                            provider_error_code=prov_cls.code if prov_cls else None,
                            provider_error_title=prov_cls.title if prov_cls else None,
                            provider_error_message=prov_cls.message if prov_cls else None,
                            provider_error_details=prov_cls.details or error_str if prov_cls else None,
                        )
                    if payload.get("message_type") == "FOLLOW_UP" or str(payload.get("trigger_source", "")).startswith("initial_followup"):
                        logger.error(f"[{request_id}] FOLLOWUP_DEAD_LETTERED | lead_id={payload.get('lead_id')} | reason={error_str}")

        if success:
            wamid = payload.get("_last_wamid")
            prov_status = payload.get("_provider_status") or ("accepted" if task_type in ('whatsapp', 'whatsapp_template') else None)
            lane = self._get_lane(task_type, payload)
            if lane == QueueLane.CUSTOMER_META:
                self._customer_sent += 1
                self._customer_accepted += 1
                self._customer_path_observed = True
            elif lane == QueueLane.CRM_BAILEYS:
                self._crm_sent += 1
            elif task_type == 'email':
                self._email_sent += 1
            self._total_sent += 1

            if task_type in ("whatsapp", "whatsapp_template"):
                self.complete_whatsapp_task(payload, request_id, wamid=wamid, prov_status=prov_status)
            else:
                if event_id:
                    self._update_event_status(
                        event_id,
                        "SENT",
                        wamid=wamid,
                        message_body=payload.get("message"),
                        sent_at=datetime.now(tz=timezone.utc),
                        provider_status=prov_status,
                        template_params=payload.get("template_params"),
                    )
            await self._record_success_in_db(task_type, payload, request_id)
            if task_type in ("whatsapp", "whatsapp_template"):
                lane_id = 2 if lane == QueueLane.CRM_BAILEYS else 1
                db_st = SessionLocal()
                try:
                    from app.models import WhatsAppPacingState
                    pstate = db_st.query(WhatsAppPacingState).filter(WhatsAppPacingState.id == lane_id).first()
                    now_stamp = datetime.now(tz=timezone.utc)
                    if not pstate:
                        pstate = WhatsAppPacingState(id=lane_id, last_send_at=now_stamp, hourly_send_count=1)
                        db_st.add(pstate)
                    else:
                        pstate.last_send_at = now_stamp
                        pstate.hourly_send_count = (pstate.hourly_send_count or 0) + 1
                    db_st.commit()
                except Exception as st_err:
                    logger.error(f"Error updating WhatsApp pacing state: {st_err}")
                finally:
                    db_st.close()
            logger.info(f"[{request_id}] [QUEUE_SENT] | type={task_type} | event_id={event_id} | wamid={wamid}")
            logger.info(f"[{request_id}] QUEUE_TASK_HANDLED | type={task_type} | event_id={event_id} | lead_id={payload.get('lead_id')}")
        else:
            lane = self._get_lane(task_type, payload)
            if lane == QueueLane.CUSTOMER_META:
                self._customer_failed += 1

            if task_type in ("whatsapp", "whatsapp_template") and not is_uncertain_timeout:
                self.fail_whatsapp_task(
                    payload,
                    request_id,
                    self._last_error_str or "Outbound delivery failed",
                    is_permanent=is_non_retryable,
                )
            self._total_dlq += 1
            self._total_failed += 1
            if payload.get("crm_notification"):
                logger.error(
                    f"[{request_id}] CRM_NOTIFICATION_FAILED | failure_stage=queue_worker | "
                    f"failure_type=permanent_delivery_failure | retryable=False | retry_count={max_attempts} | "
                    f"error_code=DELIVERY_FAILED | safe_error_message={self._last_error_str}"
                )
            logger.error(
                f"[{request_id}] OUTBOUND_QUEUE_PERMANENT_FAILURE | "
                f"type={task_type} | event_id={event_id} | action=dead_letter_queue"
            )
            logger.error(
                f"[{request_id}] OUTBOUND_MESSAGE_PERMANENTLY_DISCARDED | lead_id={payload.get('lead_id')} | "
                f"phone={payload.get('phone')} | reason={self._last_error_str} | action=dead_letter_queue"
            )
            try:
                from app.models import DeadLetterQueue
                dlq_db = SessionLocal()
                try:
                    dlq_entry = DeadLetterQueue(
                        task_type=task_type,
                        payload=payload,
                        error_message=f"All {max_attempts} attempts failed: {self._last_error_str}",
                        attempts=max_attempts,
                        lead_id=payload.get("lead_id"),
                        request_id=request_id,
                    )
                    dlq_db.add(dlq_entry)
                    dlq_db.commit()
                finally:
                    dlq_db.close()
            except Exception as dlq_err:
                logger.error(f"[{request_id}] DLQ_WRITE_FAILED | error={dlq_err}")

            # Send emergency safe fallback ONLY for active customer AI replies when 24h window is open
            if (
                task_type == 'whatsapp'
                and payload.get("phone")
                and not payload.get("group_name")
                and (
                    payload.get("message_category") in ("AI_REPLY", "USER_REPLY")
                    or payload.get("original_message_type") in ("AI_REPLY", "USER_REPLY")
                    or payload.get("message_type") in ("AI_REPLY", "USER_REPLY")
                    or priority == QueuePriority.USER_REPLY
                )
            ):
                try:
                    from app.services.whatsapp_client import get_whatsapp_client
                    from app.services.customer_response_validator import CustomerResponseValidator
                    client = get_whatsapp_client()
                    lead_id = payload.get("lead_id")
                    lead_obj = None
                    if lead_id:
                        db_lead = SessionLocal()
                        try:
                            lead_obj = crud.get_lead(db_lead, lead_id)
                        finally:
                            db_lead.close()
                    if client.is_session_window_open(lead_obj):
                        emergency_text = CustomerResponseValidator.get_safe_fallback(intent_path="")
                        await client.send_message(
                            to=payload.get("phone"),
                            message=emergency_text,
                            request_id=request_id,
                            lead_id=payload.get("lead_id"),
                            message_type="EMERGENCY_FALLBACK",
                        )
                        logger.info(f"[{request_id}] EMERGENCY_FALLBACK_SENT | to={payload.get('phone')}")
                except Exception as ef_err:
                    logger.error(f"[{request_id}] EMERGENCY_FALLBACK_FAILED | error={ef_err}")

        lock_key = payload.get("lock_key")
        if lock_key:
            db = SessionLocal()
            try:
                crud.release_job_lock(db, lock_key)
                logger.info(f"[{request_id}] JOB_LOCK_RELEASED | lock_key={lock_key}")
            except Exception as lock_err:
                logger.error(f"[{request_id}] FAILED_TO_RELEASE_LOCK | lock_key={lock_key} | error={lock_err}")
            finally:
                db.close()

        # Remove from pending task set
        self._pending_tasks.discard(task_key)

    def complete_whatsapp_task(
        self,
        payload: Dict[str, Any],
        request_id: str,
        wamid: Optional[str] = None,
        prov_status: Optional[str] = None,
    ):
        """Unified completion handler for WhatsApp tasks (pacer or outbound_worker)."""
        event_id = payload.get("event_id")
        lead_id = payload.get("lead_id")
        schedule_id = payload.get("schedule_id")
        followup_type = payload.get("followup_type") or payload.get("message_type")
        cycle = payload.get("cycle") or 1
        correlation_id = payload.get("correlation_id") or request_id
        message_body = payload.get("message")
        now_sent = datetime.now(tz=timezone.utc)

        wamid = wamid or payload.get("_last_wamid")
        prov_status = prov_status or payload.get("_provider_status") or "accepted"
        from app.utils.comm_utils import resolve_meta_delivery_status
        effective_status = resolve_meta_delivery_status(prov_status)
        is_held = effective_status == "HELD_FOR_QUALITY_ASSESSMENT"

        if event_id:
            self._update_event_status(
                event_id,
                effective_status,
                wamid=wamid,
                message_body=message_body,
                sent_at=None if is_held else now_sent,
                provider_status=prov_status,
                template_params=payload.get("template_params"),
                provider_raw_response=payload.get("_provider_raw"),
            )

        is_fu = (
            payload.get("message_type") == "FOLLOW_UP"
            or str(payload.get("message_type", "")).startswith("INITIAL_")
            or str(payload.get("trigger_source", "")).startswith("initial_followup")
            or followup_type in ("INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H")
        )

        if is_fu and lead_id and schedule_id:
            db_fu = SessionLocal()
            try:
                from app import models
                crud.mark_followup_sent(db_fu, schedule_id, sent_at=now_sent)
                crud.update_lead_last_proactive_message_at(db_fu, lead_id, sent_at=now_sent)
                crud.postpone_subsequent_initial_followups(db_fu, lead_id, followup_type, now_sent)
                lead = db_fu.query(models.Lead).filter(models.Lead.id == lead_id).first()
                if lead:
                    if followup_type == "INITIAL_5M":
                        lead.followup_1_sent_at = now_sent
                    elif followup_type == "INITIAL_30M":
                        lead.followup_2_sent_at = now_sent
                    elif followup_type == "INITIAL_1H":
                        lead.followup_3_sent_at = now_sent
                    elif followup_type == "INITIAL_6H":
                        lead.followup_4_sent_at = now_sent
                        crud.set_initial_followup_stopped(db_fu, lead_id, reason="all_initial_followups_sent")
                db_fu.commit()
                logger.info(
                    f"[{request_id}] FOLLOWUP_DISPATCH_SUCCESS | lead_id={lead_id} | "
                    f"wamid={wamid} | status=SENT"
                )
                logger.info(
                    f"[{request_id}] FOLLOWUP_META_ACCEPTED | lead_id={lead_id} | "
                    f"followup_type={followup_type} | schedule_id={schedule_id} | "
                    f"cycle={cycle} | correlation_id={correlation_id} | event_id={event_id} | wamid={wamid} | status=SENT"
                )
                logger.info(
                    f"[{request_id}] FOLLOWUP_STATUS_UPDATED | schedule_id={schedule_id} | "
                    f"lead_id={lead_id} | type={followup_type} | status=SENT"
                )
                logger.info(
                    f"[{request_id}] FOLLOWUP_SCHEDULE_SENT_CONFIRMED | schedule_id={schedule_id} | "
                    f"lead_id={lead_id} | type={followup_type} | sent_at={now_sent.isoformat()}"
                )
            except Exception as fu_err:
                logger.error(f"[{request_id}] Failed to mark follow-up sent in DB: {fu_err}")
                db_fu.rollback()
            finally:
                db_fu.close()

    def fail_whatsapp_task(
        self,
        payload: Dict[str, Any],
        request_id: str,
        error_msg: str,
        is_permanent: bool = False,
    ):
        """Unified failure handler for WhatsApp tasks."""
        schedule_id = payload.get("schedule_id")
        if schedule_id:
            db_fu = SessionLocal()
            try:
                crud.mark_followup_failed(
                    db_fu,
                    schedule_id,
                    error=error_msg or "Outbound delivery failed",
                    is_permanent=is_permanent,
                )
                logger.warning(
                    f"[{request_id}] FOLLOWUP_STATUS_UPDATED | schedule_id={schedule_id} | "
                    f"status=FAILED | error={error_msg}"
                )
                logger.warning(
                    f"[{request_id}] FOLLOWUP_SCHEDULE_MARKED_FAILED | schedule_id={schedule_id} | "
                    f"error={error_msg}"
                )
            except Exception as fu_err:
                logger.error(f"[{request_id}] Failed to mark follow-up failed in DB: {fu_err}")
            finally:
                db_fu.close()

    def _update_event_status(
        self,
        event_id: int,
        status: str,
        error_msg: Optional[str] = None,
        wamid: Optional[str] = None,
        message_body: Optional[str] = None,
        sent_at: Optional[datetime] = None,
        provider_status: Optional[str] = None,
        template_params: Optional[Any] = None,
        provider_error_code: Optional[int] = None,
        provider_error_title: Optional[str] = None,
        provider_error_message: Optional[str] = None,
        provider_error_details: Optional[str] = None,
        suppression_reason: Optional[str] = None,
        provider_raw_response: Optional[Any] = None,
    ):
        """Update CommunicationEvent and Lead channel status in the DB."""
        db = SessionLocal()
        try:
            from app.models import CommunicationEvent, Lead
            event = db.query(CommunicationEvent).filter(CommunicationEvent.id == event_id).first()
            if event:
                # Terminal status regression guard: never overwrite SENT/DELIVERED/READ/HELD_FOR_QUALITY_ASSESSMENT with FAILED/DEAD_LETTER/UNCERTAIN_TIMEOUT
                if event.delivery_status in ("SENT", "DELIVERED", "READ", "HELD_FOR_QUALITY_ASSESSMENT") and status in ("FAILED", "DEAD_LETTER", "QUEUED", "PROCESSING", "UNCERTAIN_TIMEOUT", "SUPPRESSED", "OPTED_OUT"):
                    logger.warning(
                        f"STATUS_REGRESSION_PREVENTED | event_id={event_id} | "
                        f"current_status={event.delivery_status} | rejected_status={status} | "
                        f"reason=terminal_status_cannot_regress"
                    )
                    return

                prev_status = event.delivery_status
                event.delivery_status = status
                if status == "RETRYING":
                    event.retry_count = (event.retry_count or 0) + 1
                
                if wamid:
                    event.wamid = wamid
                    logger.info(f"WAMID_STORED | event_id={event_id} | lead_id={event.lead_id} | wamid={wamid}")
                if provider_status:
                    event.provider_status = provider_status
                if template_params is not None:
                    event.template_params = template_params

                if message_body and (not event.message or event.message.startswith("Welcome WhatsApp queued") or event.message.startswith("Meta Template:")):
                    event.message = message_body
                elif not event.message and event.template_name:
                    if template_params:
                        event.message = f"Template [{event.template_name}]: {', '.join(str(p) for p in template_params)}"
                    else:
                        event.message = f"Template [{event.template_name}]"

                if error_msg:
                    event.failure_reason = error_msg

                if suppression_reason:
                    event.suppression_reason = suppression_reason
                elif status in ("SUPPRESSED", "OPTED_OUT") and error_msg and not event.suppression_reason:
                    event.suppression_reason = error_msg

                # Clear stale claim sent_at if event ended without actually being sent to provider
                if status in ("SUPPRESSED", "OPTED_OUT", "FAILED", "DEAD_LETTER", "DEFERRED", "EXPIRED", "SKIPPED", "QUEUED") and not (wamid or event.wamid):
                    event.sent_at = None

                if error_msg and provider_error_code is None:
                    from app.services.provider_error_classifier import MetaErrorClassifier
                    cls_res = MetaErrorClassifier.classify(message=error_msg)
                    if cls_res.code:
                        provider_error_code = cls_res.code
                        provider_error_title = provider_error_title or cls_res.title
                        provider_error_message = provider_error_message or cls_res.message
                        provider_error_details = provider_error_details or cls_res.details

                if provider_error_code is not None:
                    event.provider_error_code = provider_error_code
                if provider_error_title is not None:
                    event.provider_error_title = provider_error_title
                if provider_error_message is not None:
                    event.provider_error_message = provider_error_message
                if provider_error_details is not None:
                    event.provider_error_details = provider_error_details
                if provider_raw_response is not None:
                    from app.services.provider_error_classifier import MetaErrorClassifier
                    event.provider_error_raw_sanitized = MetaErrorClassifier.sanitize_payload(provider_raw_response)

                if status in ("FAILED", "DEAD_LETTER"):
                    event.failure_timestamp = datetime.now(tz=timezone.utc)
                    if provider_error_code == 131049 or (error_msg and "131049" in str(error_msg)):
                        event.provider_error_code = 131049
                        lead_131049 = db.query(Lead).filter(Lead.id == event.lead_id).first()
                        if lead_131049:
                            lead_131049.provider_retry_blocked = True
                            lead_131049.next_retry_at = datetime.now(tz=timezone.utc) + timedelta(hours=24)
                    elif provider_error_code == 130472 or (error_msg and "130472" in str(error_msg)):
                        event.provider_error_code = 130472
                        lead_130472 = db.query(Lead).filter(Lead.id == event.lead_id).first()
                        if lead_130472:
                            lead_130472.provider_retry_blocked = True
                            lead_130472.next_retry_at = None

                if status == "SENT":
                    event.sent_at = sent_at or datetime.now(tz=timezone.utc)

                if event.channel == "email":
                    event.email_status = status
                elif event.channel in ("whatsapp", "crm_group"):
                    event.whatsapp_status = status

                lead = db.query(Lead).filter(Lead.id == event.lead_id).first()
                if lead:
                    if event.channel == "email":
                        lead.email_status = status
                        if status == "SENT":
                            lead.welcome_email_sent = True
                    elif event.channel == "whatsapp":
                        lead.whatsapp_status = status
                        if status in ("SENT", "DELIVERED", "READ") and event.message_type == "WELCOME_WHATSAPP":
                            lead.welcome_whatsapp_sent = True
                        elif status in ("FAILED", "DEAD_LETTER") and event.message_type == "WELCOME_WHATSAPP":
                            if not lead.welcome_whatsapp_sent:
                                lead.welcome_whatsapp_sent = False

                if error_msg:
                    logger.debug(f"Communication event {event_id} status={status} error: {error_msg}")
                db.commit()
                self._log_queue_transition(
                    lane=QueueLane.CRM_BAILEYS if event.channel == "crm_group" else ("EMAIL" if event.channel == "email" else QueueLane.CUSTOMER_META),
                    event_id=event_id,
                    lead_id=event.lead_id,
                    from_state=str(prev_status or "NONE"),
                    to_state=status,
                    reason=suppression_reason or error_msg,
                    meta_called=bool(wamid or provider_status in ("sent", "delivered", "read", "accepted")),
                )
                logger.info(
                    f"TIMELINE_MESSAGE_STORED | event_id={event_id} | lead_id={event.lead_id} | "
                    f"channel={event.channel} | status={status} | wamid={wamid or event.wamid}"
                )
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            logger.error(f"Failed to update event status for event_id={event_id}: {e}")
        finally:
            db.close()
    def _audit_message_quality(self, phone: str, message: str, request_id: str) -> Tuple[bool, str]:
        """
        Audits outbound message quality.
        Checks for:
          1. Empty message
          2. Duplicate response (identical to last message sent to this phone)
          3. Recurrent fallback (pauses lead replies if sending consecutive fallbacks)
          4. Excessive links (no more than 1 distinct URL domain)
          5. Malformed formatting (repeated paragraphs/sentences)
        """
        if not message or not message.strip():
            return False, "Message is empty"

        # Check duplicate response and repeated fallback in DB
        db = SessionLocal()
        try:
            from app.models import Conversation, Lead
            lead = db.query(Lead).filter(Lead.phone == phone).first()
            if lead:
                last_convs = (
                    db.query(Conversation)
                    .filter(Conversation.lead_id == lead.id)
                    .order_by(Conversation.timestamp.desc())
                    .limit(5)
                    .all()
                )
                if last_convs:
                    # Check identical text (duplicate response) with 30-second grace window
                    from datetime import datetime, timezone
                    for conv in last_convs:
                        if conv.direction == "outgoing" and conv.response == message:
                            conv_ts = conv.timestamp
                            if conv_ts:
                                if conv_ts.tzinfo is None:
                                    conv_ts = conv_ts.replace(tzinfo=timezone.utc)
                                if (datetime.now(timezone.utc) - conv_ts).total_seconds() > 30.0:
                                    return False, "Duplicate response: identical outgoing message sent recently"

                    # Check repeated fallbacks (consecutive technical-error or fallback messages)
                    from app.services.message_handler import _SAFE_FALLBACK
                    fallback_indicators = [_SAFE_FALLBACK.strip()[:30], "apologize", "technical issue", "having a brief"]
                    
                    consec_fallbacks = 0
                    current_is_fallback = any(fi.lower() in message.lower() for fi in fallback_indicators)
                    if current_is_fallback:
                        for conv in last_convs:
                            if conv.direction == "outgoing" and conv.response:
                                if any(fi.lower() in conv.response.lower() for fi in fallback_indicators):
                                    consec_fallbacks += 1
                                else:
                                    break
                        if consec_fallbacks >= 2:
                            crud.update_conversation_state(db, lead.id, "PAUSED")
                            db.commit()
                            logger.error(f"[{request_id}] CONSECUTIVE_FALLBACKS_DETECTED | lead_id={lead.id} | pausing auto-replies")
                            return False, "Repeated fallback: consecutive fallback responses detected, auto-replies paused"
        except Exception as db_err:
            logger.warning(f"[{request_id}] DB_AUDIT_ERROR | error={db_err}")
        finally:
            db.close()

        # Excessive links check
        import re
        urls = re.findall(r'https?://[^\s)\]]+', message)
        domains = set()
        for url in urls:
            match = re.search(r'https?://([^/]+)', url)
            if match:
                domains.add(match.group(1).lower())
        if len(domains) > 1:
            return False, f"Excessive links: contains multiple distinct URL domains: {list(domains)}"

        # Malformed formatting check - repeated paragraphs
        paragraphs = [p.strip() for p in message.split("\n\n") if p.strip()]
        if len(paragraphs) != len(set(paragraphs)):
            return False, "Malformed formatting: contains repeated paragraphs"

        # Repeated sentences (length > 20 chars)
        sentences = [s.strip() for s in re.split(r'[.!?]+', message) if len(s.strip()) > 20]
        if len(sentences) != len(set(sentences)):
            return False, "Malformed formatting: contains repeated sentences"

        return True, "Passed"

    async def _send_whatsapp(
        self, payload: Dict[str, Any], request_id: str,
        task_type: str = "whatsapp", priority: int = QueuePriority.CAMPAIGN,
    ):
        from app.services.whatsapp_client import get_whatsapp_client, SessionWindowClosedError, LeadOptedOutError
        phone = payload.get("phone")
        message = payload.get("message")
        group_name = payload.get("group_name")
        event_id = payload.get("event_id")
        lead_id = payload.get("lead_id")
        template_name = payload.get("template_name")
        template_params = payload.get("template_params")
        message_type = payload.get("message_type")
        if not group_name and not message_type:
            message_type = self.resolve_customer_meta_message_type(payload) or ("template" if template_name else "text")
            payload["message_type"] = message_type

        logger.info(
            f"[{request_id}] WHATSAPP_STARTED | lead_id={lead_id} | phone={phone} | "
            f"group_name={group_name} | template_name={template_name!r}"
        )
        if not group_name:
            from app.utils.comm_utils import validate_phone_number
            is_valid_phone, clean_phone, phone_err = validate_phone_number(phone)
            if not is_valid_phone:
                logger.error(
                    f"[{request_id}] OUTBOUND_PHONE_INVALID | lead_id={lead_id} | "
                    f"phone={phone} | reason={phone_err} | action=abort_send_prevent_meta_rejection"
                )
                if event_id:
                    self._update_event_status(event_id, "FAILED", f"Invalid phone number ({phone_err})")
                raise ValueError(f"Invalid phone number for WhatsApp delivery: {phone_err}")
            phone = clean_phone

            logger.info(
                f"[{request_id}] CUSTOMER_META_DISPATCH_START | lead_id={lead_id} | "
                f"event_id={event_id} | phone={phone} | message_type={message_type} | "
                f"template_name={template_name} | params={template_params}"
            )

            if template_name:
                from app.services.meta_template_registry import MetaTemplateRegistry
                spec = MetaTemplateRegistry.get_spec_by_meta_name(template_name)
                resolved_lang = payload.get("language_code") or payload.get("language") or (spec.language if spec else "en_US")
                is_valid, preflight_reason = MetaTemplateRegistry.validate_preflight(
                    template_name=template_name,
                    language_code=resolved_lang,
                    params=template_params,
                    stage=payload.get("stage"),
                    lead_id=lead_id,
                    request_id=request_id,
                )
                if not is_valid:
                    err_str = f"Template preflight contract violation for '{template_name}': {preflight_reason}"
                    logger.error(f"[{request_id}] CAMPAIGN_TEMPLATE_PREFLIGHT_FAILED | {err_str}")
                    if event_id:
                        self._update_event_status(event_id, "FAILED", err_str)
                    raise ValueError(err_str)

            # Re-check centralized consent and opt-out immediately before candidate dispatch
            is_live_reply = self._is_live_ai_reply(task_type, payload, priority)
            if (
                not is_live_reply
                and not payload.get("bypass_opt_out_check")
                and not payload.get("historical_campaign_id")
                and not payload.get("is_catchup_campaign")
            ):
                from app.services.consent_service import resolve_whatsapp_authorization
                from app.services.whatsapp_client import LeadOptedOutError

                consent_db = SessionLocal()
                try:
                    consent_res = resolve_whatsapp_authorization(
                        consent_db,
                        None,
                        lead_id=lead_id,
                        template_name=template_name,
                        message_type=message_type,
                        sync_persisted_evidence=True,
                        request_id=request_id,
                    )
                finally:
                    consent_db.close()
                if not consent_res.allowed:
                    logger.warning(
                        f"[{request_id}] QUEUE_WHATSAPP_SUPPRESSED | lead_id={lead_id} | reason={consent_res.reason}"
                    )
                    if event_id:
                        status_label = "OPTED_OUT" if consent_res.status == "OPTED_OUT" else "SUPPRESSED"
                        self._update_event_status(event_id, status_label, f"Consent suppressed: {consent_res.reason}")
                    if consent_res.status == "OPTED_OUT":
                        raise LeadOptedOutError(phone, lead_id)
                    raise ValueError(f"CONSENT_SUPPRESSED:{consent_res.reason}")


        if not group_name and not template_name:
            passed, reason = self._audit_message_quality(phone, message, request_id)
            if not passed:
                logger.error(f"[{request_id}] OUTBOUND_QUALITY_AUDIT_FAILED | phone={mask_phone(phone)} | reason={reason} | action=sanitize_and_deliver_fallback")
                logger.error(
                    f"[{request_id}] OUTBOUND_MESSAGE_PERMANENTLY_DISCARDED | lead_id={lead_id} | "
                    f"phone={mask_phone(phone)} | reason={reason} | action=dispatching_safe_fallback"
                )
                from app.services.customer_response_validator import CustomerResponseValidator
                message = CustomerResponseValidator.get_safe_fallback(intent_path="", user_question="")
                payload["message"] = message

        # Email pending/processing must NOT dead-letter or block an independently eligible
        # WhatsApp welcome message. Log for observability and continue to Meta dispatch.
        if not group_name and lead_id and (payload.get("welcome_whatsapp") or message_type in ("WELCOME_WHATSAPP", "WELCOME_MESSAGE")):
            from app.database import SessionLocal as _SeqSession
            from app.services.onboarding_workflow import OnboardingWorkflow
            db_seq = _SeqSession()
            try:
                seq_lead = crud.get_lead(db_seq, lead_id)
                if seq_lead is not None:
                    blocked, block_reason = OnboardingWorkflow._is_email_stage_blocking_whatsapp(db_seq, seq_lead)
                    if blocked:
                        logger.info(
                            f"[{request_id}] OUTBOUND_WELCOME_WA_INDEPENDENT_OF_EMAIL | "
                            f"lead_id={lead_id} | email_stage_state={block_reason} | "
                            f"action=proceed_if_whatsapp_eligible"
                        )
            finally:
                db_seq.close()

        client = get_whatsapp_client()
        payload["_meta_call_attempted"] = True
        is_initial_fu = (
            payload.get("followup_type") in ("INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H")
            or str(message_type or "").startswith("INITIAL_")
        )
        if is_initial_fu:
            # HARD INVARIANT LAYER 3: Outbound Worker Layer
            if template_name is not None or payload.get("transport", "text") != "text":
                err_msg = (
                    f"Outbound worker invariant violated for {payload.get('followup_type')}: "
                    f"template_name={template_name}, transport={payload.get('transport')}"
                )
                logger.error(
                    f"[{request_id}] FOLLOWUP_INVARIANT_VIOLATION | layer=queue_worker | "
                    f"followup_type={payload.get('followup_type')} | lead_id={lead_id} | error={err_msg}"
                )
                raise AssertionError(err_msg)
            logger.info(
                f"[{request_id}] FOLLOWUP_TEXT_DISPATCH_START | lead_id={lead_id} | "
                f"followup_type={payload.get('followup_type') or message_type} | "
                f"schedule_id={payload.get('schedule_id')} | cycle={payload.get('cycle') or 1} | "
                f"correlation_id={payload.get('correlation_id') or request_id} | "
                f"event_id={event_id} | phone={phone}"
            )
            res = await client.send_text(
                to=phone,
                text=message,
                request_id=request_id,
                lead_id=lead_id,
                event_id=event_id,
                message_type=message_type,
                allow_live_ai_reply=self._is_live_ai_reply(task_type, payload, priority),
            )
        elif group_name:
            res = await client.send_message(
                to=phone,
                message=message,
                group_name=group_name,
                request_id=request_id,
                lead_id=lead_id,
                event_id=event_id,
                message_type=message_type,
            )
        elif template_name:
            res = await client.send_template(
                to=phone,
                template_name=template_name,
                template_params=template_params,
                language_code=resolved_lang,
                request_id=request_id,
                lead_id=lead_id,
                event_id=event_id,
                message_type=message_type,
                is_catchup_campaign=bool(payload.get("is_catchup_campaign")),
            )
        else:
            res = await client.send_text(
                to=phone,
                text=message,
                request_id=request_id,
                lead_id=lead_id,
                event_id=event_id,
                message_type=message_type,
                allow_live_ai_reply=self._is_live_ai_reply(task_type, payload, priority),
            )
        if group_name:
            if isinstance(res, dict) and not res.get("success", True):
                err = res.get("error") or res.get("error_message") or "Unknown Baileys group send failure"
                if "rate-overlimit" in str(err).lower() or "overlimit" in str(err).lower():
                    logger.warning(f"[{request_id}] CRM_BAILEYS_RATE_OVERLIMIT | group={group_name} | isolated=true | customer_lane_unaffected=true")
                logger.warning(f"[{request_id}] CRM_NOTIFICATION_FAILED | lead_id={lead_id} | group_name={group_name} | error={err}")
                if event_id:
                    self._update_event_status(event_id, "FAILED", f"BaileysGroupSendFailed: {err}")
                raise RuntimeError(f"Baileys group delivery failed: {err}")
            logger.info(f"[{request_id}] CRM_NOTIFICATION_SENT | lead_id={lead_id} | group_name={group_name} | res={res}")

            if isinstance(res, dict) and res.get("messageId"):
                logger.info(f"[{request_id}] CRM_NOTIFICATION_DELIVERED | lead_id={lead_id} | group_name={group_name} | message_id={res.get('messageId')}")
        else:
            if isinstance(res, dict) and not res.get("success", True):
                err = res.get("error") or res.get("reason") or "WhatsApp send failure"
                if res.get("blocked") or res.get("status") in ("suppressed", "blocked"):
                    logger.warning(f"[{request_id}] WHATSAPP_SEND_SUPPRESSED | lead_id={lead_id} | phone={mask_phone(phone)} | reason={err}")
                    if event_id:
                        self._update_event_status(
                            event_id,
                            "OPTED_OUT" if "opt_out" in str(err).lower() or "opted_out" in str(err).lower() else "SUPPRESSED",
                            error_msg=f"WhatsAppSendSuppressed: {err}",
                            suppression_reason=str(err),
                        )
                    payload["_meta_call_attempted"] = False
                    self._restore_pacing_state_if_unsent(payload, request_id, reason=str(err))
                    raise ValueError(f"WhatsApp suppressed: {err}")
                logger.warning(f"[{request_id}] WHATSAPP_SEND_FAILED | lead_id={lead_id} | phone={mask_phone(phone)} | error={err}")
                if event_id:
                    self._update_event_status(event_id, "FAILED", f"WhatsAppSendFailed: {err}")
                raise RuntimeError(f"WhatsApp message delivery failed: {err}")
            self._customer_path_observed = True
            self._customer_last_dispatched_at = datetime.now(tz=timezone.utc).isoformat()
            logger.info(f"[{request_id}] WHATSAPP_ACCEPTED | status=SENT | lead_id={lead_id} | phone={mask_phone(phone)} | res={res}")
            logger.info(f"[{request_id}] META_ACCEPTED | lead_id={lead_id} | phone={mask_phone(phone)} | res={res}")
            logger.info(f"[{request_id}] WHATSAPP_SENT | lead_id={lead_id} | phone={mask_phone(phone)} | res={res}")

        wamid = res.get("wamid") if isinstance(res, dict) else None
        if not wamid and isinstance(res, dict) and res.get("messageId"):
            wamid = str(res.get("messageId"))
        payload["_last_wamid"] = wamid
        if isinstance(res, dict) and res.get("rendered_body"):
            payload["message"] = res["rendered_body"]
        if isinstance(res, dict) and res.get("status"):
            payload["_provider_status"] = res["status"]
        if isinstance(res, dict) and res.get("raw") is not None:
            payload["_provider_raw"] = res["raw"]
        if wamid and lead_id:
            db_wamid = SessionLocal()
            try:
                from app.models import Conversation
                conv = (
                    db_wamid.query(Conversation)
                    .filter(Conversation.lead_id == lead_id)
                    .order_by(Conversation.timestamp.desc())
                    .first()
                )
                if conv and not conv.whatsapp_message_id:
                    conv.whatsapp_message_id = wamid
                    db_wamid.commit()
                    logger.info(f"[{request_id}] OUTBOUND_WAMID_LINKED | wamid={wamid} | lead_id={lead_id} | conv_id={conv.id}")
            except Exception as w_err:
                logger.warning(f"[{request_id}] Failed to link outbound wamid to conversation: {w_err}")
                db_wamid.rollback()
            finally:
                db_wamid.close()

        get_metrics_registry().increment("outbound_whatsapp_count")
        logger.info(f"[{request_id}] QUEUE_TASK_DISPATCHED | status=SENT | lead_id={lead_id} | event_id={event_id}")
        logger.info(f"[{request_id}] QUEUE_TASK_HANDLED | lead_id={lead_id} | event_id={event_id}")

        # Update message lifecycle status to SENT and COMPLETED
        db = SessionLocal()
        try:
            from app.services.lifecycle import MessageLifecycleTracker
            MessageLifecycleTracker.update_lifecycle(db, request_id, "SENT")
            MessageLifecycleTracker.update_lifecycle(db, request_id, "COMPLETED")
        except Exception as lf_err:
            logger.error(f"[{request_id}] Failed to update lifecycle: {lf_err}")
        finally:
            db.close()



    async def _send_email(self, payload: Dict[str, Any], request_id: str):
        from app.services.email_service import EmailService
        from datetime import datetime, timezone
        email = payload.get("email")
        name = payload.get("name")
        source = payload.get("source")
        created_date = payload.get("created_date")
        lead_id = payload.get("lead_id")
        is_catchup = bool(payload.get("is_catchup_campaign"))
        event_id = payload.get("event_id")

        # Re-enforce centralized email consent & safety guards immediately before queued SMTP dispatch
        if lead_id and not is_catchup and not payload.get("historical_campaign_id"):
            if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
                logger.warning(
                    f"[{request_id}] QUEUE_EMAIL_PAUSED | lead_id={lead_id} | reason=outbound_automation_disabled"
                )
                raise ValueError("OUTBOUND_AUTOMATION_DISABLED")

            from app.services.consent_service import evaluate_lead_consent
            email_purpose = "MARKETING" if payload.get("is_status_email") else "ENQUIRY_RESPONSE"
            consent_res = evaluate_lead_consent(
                None, None, "email", lead_id=lead_id, message_purpose=email_purpose
            )
            if not consent_res.allowed:
                logger.warning(
                    f"[{request_id}] QUEUE_EMAIL_SUPPRESSED | lead_id={lead_id} | reason={consent_res.reason}"
                )
                if event_id:
                    st = "OPTED_OUT" if consent_res.status == "OPTED_OUT" else "SUPPRESSED"
                    self._update_event_status(event_id, st, f"Email suppressed: {consent_res.reason}")
                raise ValueError(f"CONSENT_SUPPRESSED:{consent_res.reason}")

            if not payload.get("is_status_email"):
                db_chk = SessionLocal()
                try:
                    chk_lead = crud.get_lead(db_chk, lead_id)
                    if not chk_lead or getattr(chk_lead, "historical_import", False):
                        if event_id:
                            self._update_event_status(event_id, "SKIPPED_HISTORICAL", "Historical or missing lead")
                        return
                    from app.services.onboarding_workflow import OnboardingWorkflow
                    if OnboardingWorkflow.is_closed_or_handoff(chk_lead):
                        if event_id:
                            self._update_event_status(event_id, "SUPPRESSED", "closed_or_handoff")
                        return
                    if chk_lead.welcome_email_sent or crud.has_sent_email(db_chk, lead_id, "welcome", "2.0"):
                        logger.info(f"[{request_id}] QUEUE_EMAIL_SKIPPED_DUPLICATE | lead_id={lead_id}")
                        return
                finally:
                    db_chk.close()

        if (not name or not str(name).strip()) and lead_id:
            db_resolve = SessionLocal()
            try:
                db_lead = crud.get_lead(db_resolve, lead_id)
                if db_lead and db_lead.name:
                    name = db_lead.name
            finally:
                db_resolve.close()

        timestamp = datetime.now(tz=timezone.utc).isoformat()
        logger.info(f"[{request_id}] EMAIL_STARTED | lead_id={lead_id} | name={name!r} | email={email} | timestamp={timestamp}")
        logger.info(f"[{request_id}] SMTP_SEND | lead_id={lead_id} | recipient={email} | timestamp={timestamp}")

        es = EmailService()
        if payload.get("is_status_email"):
            status_key = payload.get("status_key")
            from app.services.status_automation_engine import STATUS_AUTOMATION_RULES, _jinja_env
            rule = STATUS_AUTOMATION_RULES.get(status_key)
            if not rule:
                raise ValueError(f"No automation rule found for status_key: {status_key}")

            lead_name = name or "Learner"
            first_name = lead_name.split()[0] if lead_name and lead_name.strip() else "Learner"
            try:
                subject_tmpl = _jinja_env.from_string(rule.email_subject)
                rendered_subject = subject_tmpl.render(candidate_name=lead_name, first_name=first_name)
            except Exception:
                rendered_subject = (
                    rule.email_subject
                    .replace("{{ candidate_name }}", lead_name)
                    .replace("{{ first_name }}", first_name)
                )

            extra_data = payload.get("data") or {}
            context = {
                "candidate_name": lead_name,
                "first_name": first_name,
                "program_name": "Data Engineering & Generative AI Program",
                "cta_text": rule.cta_text,
                "cta_url": rule.cta_url,
                "subject": rendered_subject,
                "presentation_datetime": (
                    extra_data.get("presentation_time")
                    or extra_data.get("presentation_datetime")
                    or extra_data.get("scheduled_time")
                ),
            }
            template_rel_path = f"status/{rule.email_template}"
            try:
                template = _jinja_env.get_template(template_rel_path)
                full_html = template.render(**context)
            except Exception as tmpl_err:
                logger.error(f"JINJA_RENDER_ERROR | template={template_rel_path} | error={tmpl_err}")
                full_html = (
                    f"<p>Hello {first_name},</p>"
                    f"<p>Your profile status has been updated to <strong>{rule.display_name}</strong>.</p>"
                    f"<p><a href='{rule.cta_url}'>{rule.cta_text}</a></p>"
                )

            plain_text = (
                f"Hello {lead_name},\n\n"
                f"Your profile status at Analytics Avenue is now: {rule.display_name}.\n\n"
                f"Visit: {rule.cta_url}\n\n"
                f"Best Regards,\nAnalytics Avenue Team"
            )

            success = await es._send_with_retry(
                to_email=email,
                to_name=lead_name,
                subject=rendered_subject,
                plain_text=plain_text,
                html=full_html,
                event_tag=f"STATUS_EMAIL_{status_key.upper().replace(' ', '_')}",
                template_name=rule.email_template,
                template_version="1.0",
                is_catchup_campaign=is_catchup,
                lead_id=lead_id,
            )
            payload["_rendered_subject"] = rendered_subject
        else:
            success = await es.send_welcome_email(
                name=name,
                email=email,
                source=source,
                created_date=created_date,
                lead_id=lead_id,
                is_catchup_campaign=is_catchup,
            )
        if not success:
            raise Exception("Email service returned success=False")
            
        logger.info(f"[{request_id}] EMAIL_SENT | lead_id={lead_id} | recipient={email} | timestamp={timestamp}")
        logger.info(f"[{request_id}] TIMELINE_UPDATED | lead_id={lead_id} | event=EMAIL | status=SENT | timestamp={timestamp}")
        get_metrics_registry().increment("outbound_email_count")

    async def _record_success_in_db(self, task_type: str, payload: Dict[str, Any], request_id: str):
        """Perform database state tracking logic upon successful transmission."""
        lead_id = payload.get("lead_id")
        if not lead_id:
            return

        db = SessionLocal()
        try:
            if task_type == 'whatsapp':
                is_crm = self._get_lane('whatsapp', payload) == QueueLane.CRM_BAILEYS
                lane_pacing_id = 2 if is_crm else 1

                from app.models import WhatsAppPacingState
                pstate = db.query(WhatsAppPacingState).filter(WhatsAppPacingState.id == lane_pacing_id).first()
                if not pstate:
                    pstate = WhatsAppPacingState(id=lane_pacing_id)
                    db.add(pstate)
                now_stamp = datetime.now(tz=timezone.utc)
                pstate.last_send_at = now_stamp
                pstate.hourly_send_count = (pstate.hourly_send_count or 0) + 1

                if is_crm:
                    self._crm_sent += 1
                else:
                    self._customer_sent += 1

                welcome_whatsapp = payload.get("welcome_whatsapp")
                next_day = payload.get("next_day")
                crm_notification = payload.get("crm_notification")

                if crm_notification or is_crm:
                    crud.mark_notification_sent(db, lead_id)
                elif welcome_whatsapp:
                    from app.utils.comm_utils import is_meta_held_for_quality
                    prov_st = payload.get("_provider_status") or "accepted"
                    is_held = is_meta_held_for_quality(prov_st)
                    crud.mark_welcome_whatsapp_sent(db, lead_id)
                    if not is_held:
                        crud.update_lead_greeting_sent_at(db, lead_id, now_stamp)
                        crud.update_lead_last_proactive_message_at(db, lead_id, now_stamp)
                    crud.set_awaiting_response(db, lead_id, True)
                    crud.mark_campaign_day_sent(db, lead_id, day=1)
                    crud.update_conversation_state(db, lead_id, "WAITING_FOR_REPLY")
                    lead_wa = crud.get_lead(db, lead_id)
                    if lead_wa:
                        if is_held:
                            lead_wa.whatsapp_status = "HELD_FOR_QUALITY_ASSESSMENT"
                        from app.services.onboarding_workflow import OnboardingWorkflow
                        OnboardingWorkflow.on_welcome_whatsapp_accepted(
                            db,
                            lead_wa,
                            wamid=payload.get("_last_wamid"),
                            provider_status=prov_st,
                            request_id=request_id,
                        )
                    db.commit()
                    # Follow-ups are strictly scheduled upon confirmed DELIVERED webhook, not HTTP 200
                elif next_day:
                    crud.mark_campaign_day_sent(db, lead_id, next_day)
                db.commit()
            elif task_type == 'email':
                self._email_sent += 1
                if payload.get("is_status_email"):
                    lead = crud.get_lead(db, lead_id)
                    if lead:
                        lead.last_status_email_sent = payload.get("_rendered_subject") or payload.get("subject")
                        lead.last_status_email_sent_at = datetime.now(tz=timezone.utc)
                    status_slug = str(payload.get("status_key", "")).replace(" ", "_")
                    crud.update_or_record_sent_email(db, lead_id, campaign_type=f"status_{status_slug}", template_version="1.0")
                    db.commit()
                else:
                    crud.mark_welcome_email_sent(db, lead_id)
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            logger.error(f"[{request_id}] FAILED_TO_RECORD_OUTBOUND_SUCCESS | error={e}")
        finally:
            db.close()

_queue_instance = OutboundQueue()
OutboundPriorityQueue = OutboundQueue

def get_outbound_queue() -> OutboundQueue:
    return _queue_instance

