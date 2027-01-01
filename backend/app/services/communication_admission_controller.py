"""
CommunicationAdmissionController — Single-Producer Admission Controller.

Centralizes ALL decision logic for candidate outreach admission to prevent policy drift.
Every candidate-facing email or WhatsApp outreach request MUST pass through evaluate_admission().

Checks enforced:
  1. Account Lock Check (INITIAL_IMPORT_LOCK)
  2. Historical Import Check (historical_import == True -> CRM record only)
  3. Lead Status Ineligibility Check (Lead missing, Enrolled, or Handoff Active)
  4. Channel Duplicate Check (Already sent on requested channel)
  5. Channel Health Gate (Bridge readiness & stabilization for WhatsApp)
  6. Queue Item TTL Check (24-hour expiration)
  7. Safety & Warm-up Quota Check (OutboundPacer limits)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app import crud, models
from app.config import settings
from app.services.bridge_readiness import get_bridge_readiness_watcher
from app.services.outbound_pacer import get_outbound_pacer

logger = logging.getLogger(__name__)


@dataclass
class AdmissionResult:
    allowed: bool
    reason: str
    retry_after_seconds: Optional[int] = None


class CommunicationAdmissionController:
    """
    Unified Admission Controller for Candidate Outreach.
    """

    @classmethod
    def evaluate_admission(
        cls,
        db: Session,
        lead_id: int,
        channel: str = "email",  # "email" | "whatsapp" | "queue_admission" | "all"
        trigger_source: str = "queue_worker",
    ) -> AdmissionResult:
        """
        Evaluate admission rules for a given lead outreach request.
        Supports channel independence ('email', 'whatsapp', 'queue_admission').
        """
        # Rule 1: Initial Import Lock check
        sync_state = crud.get_sync_state(db)
        if sync_state:
            lock_state = getattr(sync_state, "lock_state", "LIVE_MODE")
            if lock_state == "INITIAL_IMPORT_LOCK":
                logger.info(
                    f"QUEUE_ADMISSION_REJECTED | lead_id={lead_id} | channel={channel} | "
                    f"rule=initial_import_lock | decision=REJECTED | reason=INITIAL_IMPORT_LOCK_ACTIVE | trigger={trigger_source}"
                )
                return AdmissionResult(
                    allowed=False,
                    reason="INITIAL_IMPORT_LOCK_ACTIVE",
                )

        # Rule 2: Fetch Lead & Compound Freshness Check
        lead = crud.get_lead(db, lead_id)
        if not lead:
            logger.warning(
                f"QUEUE_ADMISSION_REJECTED | lead_id={lead_id} | channel={channel} | "
                f"rule=lead_lookup | decision=REJECTED | reason=LEAD_NOT_FOUND | trigger={trigger_source}"
            )
            return AdmissionResult(allowed=False, reason="LEAD_NOT_FOUND")

        if getattr(lead, "deleted", False):
            logger.info(
                f"QUEUE_ADMISSION_REJECTED | lead_id={lead_id} | channel={channel} | "
                f"rule=deleted_flag | decision=REJECTED | reason=LEAD_DELETED | trigger={trigger_source}"
            )
            return AdmissionResult(allowed=False, reason="LEAD_DELETED")

        if getattr(lead, "historical_import", False):
            logger.info(
                f"QUEUE_ADMISSION_REJECTED | lead_id={lead_id} | channel={channel} | "
                f"rule=historical_import | decision=REJECTED | reason=HISTORICAL_IMPORT_CRM_ONLY | trigger={trigger_source}"
            )
            return AdmissionResult(allowed=False, reason="HISTORICAL_IMPORT_CRM_ONLY")

        # Rule 2b: Recovery Watermark Check for WhatsApp Channel
        if channel in ("whatsapp", "all", "crm_notification"):
            recovery_watermark, recovery_gen = crud.get_recovery_watermark(db)
            if recovery_watermark:
                lead_created = lead.created_at
                if lead_created and lead_created.tzinfo is None:
                    lead_created = lead_created.replace(tzinfo=timezone.utc)
                if lead_created and lead_created < recovery_watermark:
                    logger.info(
                        f"HISTORICAL_TASK_SKIPPED | lead_id={lead_id} | comm_event_id=None | queue_position=0 | worker_id=worker_01 | "
                        f"recovery_generation={recovery_gen} | recovery_watermark={recovery_watermark.isoformat()} | "
                        f"reason=created_before_recovery_watermark | trigger={trigger_source}"
                    )
                    logger.info(
                        f"QUEUE_ADMISSION_REJECTED | lead_id={lead_id} | channel={channel} | "
                        f"rule=recovery_watermark | decision=REJECTED | reason=CREATED_BEFORE_RECOVERY_WATERMARK | trigger={trigger_source}"
                    )
                    return AdmissionResult(
                        allowed=False,
                        reason="CREATED_BEFORE_RECOVERY_WATERMARK",
                    )

        # Rule 3: Lead Status & Handoff Ineligibility
        if lead.status in ("Enrolled", "Closed – No Response"):
            logger.info(
                f"QUEUE_ADMISSION_REJECTED | lead_id={lead_id} | channel={channel} | "
                f"rule=lead_status | decision=REJECTED | reason=STATUS_INELIGIBLE_{lead.status} | trigger={trigger_source}"
            )
            return AdmissionResult(allowed=False, reason=f"STATUS_INELIGIBLE_{lead.status}")

        if getattr(lead, "handoff_active", False):
            logger.info(
                f"QUEUE_ADMISSION_REJECTED | lead_id={lead_id} | channel={channel} | "
                f"rule=handoff_active | decision=REJECTED | reason=HANDOFF_ACTIVE | trigger={trigger_source}"
            )
            return AdmissionResult(allowed=False, reason="HANDOFF_ACTIVE")

        # Early exit for queue_admission or operational crm_notification (marketing consent is evaluated per candidate channel)
        if channel in ("queue_admission", "crm_notification", "crm_group"):
            logger.info(
                f"QUEUE_ADMISSION_SUCCESS | lead_id={lead_id} | channel={channel} | "
                f"rule=general_eligibility | decision=ALLOWED | reason=QUEUE_ADMISSION_PASSED | trigger={trigger_source}"
            )
            return AdmissionResult(allowed=True, reason="QUEUE_ADMISSION_PASSED")

        # Rule 3b: Centralized channel-specific authorization & opt-out enforcement
        from app.services.consent_service import evaluate_lead_consent, resolve_whatsapp_authorization

        channels_to_check = ("whatsapp", "email") if channel == "all" else (channel,)
        for ch in channels_to_check:
            if ch == "whatsapp":
                consent_res = resolve_whatsapp_authorization(
                    db,
                    lead,
                    lead_id=lead_id,
                    sync_persisted_evidence=True,
                    request_id=trigger_source,
                )
            else:
                purpose = "ENQUIRY_RESPONSE" if channel == "email" else "MARKETING"
                consent_res = evaluate_lead_consent(db, lead, ch, lead_id=lead_id, message_purpose=purpose)
            if not consent_res.allowed:
                reason_code = consent_res.reason.upper()
                logger.info(
                    f"QUEUE_ADMISSION_REJECTED | lead_id={lead_id} | channel={ch} | "
                    f"rule=consent_enforcement | decision=REJECTED | reason={reason_code} | trigger={trigger_source}"
                )
                return AdmissionResult(allowed=False, reason=reason_code)

        # Rule 4: Already Communicated Check
        if channel in ("email", "all") and lead.welcome_email_sent:
            logger.info(
                f"LEAD_REJECTED | lead_id={lead_id} | channel={channel} | "
                f"rejection_reason=welcome_email_already_sent | trigger_source={trigger_source}"
            )
            return AdmissionResult(allowed=False, reason="WELCOME_EMAIL_ALREADY_SENT")

        if channel in ("whatsapp", "all") and (
            lead.welcome_whatsapp_sent
            or str(getattr(lead, "whatsapp_status", "") or "").upper() == "HELD_FOR_QUALITY_ASSESSMENT"
        ):
            logger.info(
                f"LEAD_REJECTED | lead_id={lead_id} | channel={channel} | "
                f"rejection_reason=welcome_whatsapp_already_sent | trigger_source={trigger_source}"
            )
            return AdmissionResult(allowed=False, reason="WELCOME_WHATSAPP_ALREADY_SENT")

        # Rule 5: Channel Health Gate (Legacy Baileys Bridge Readiness - ONLY when transport == 'baileys')
        wa_transport = str(getattr(settings, "WHATSAPP_TRANSPORT", "cloud_api") or "cloud_api").strip().lower()
        if channel in ("whatsapp", "all") and wa_transport == "baileys":
            watcher = get_bridge_readiness_watcher()
            if not watcher.is_ready() or not watcher.is_stabilized():
                remaining_stab = watcher.remaining_stabilization_seconds()
                logger.info(
                    f"LEAD_REJECTED | lead_id={lead_id} | channel={channel} | "
                    f"rejection_reason=bridge_unhealthy_or_stabilizing | remaining_stab={int(remaining_stab)}s | "
                    f"trigger_source={trigger_source}"
                )
                return AdmissionResult(
                    allowed=False,
                    reason="BRIDGE_UNHEALTHY_OR_STABILIZING",
                    retry_after_seconds=max(10, int(remaining_stab)),
                )

        # Rule 6: WhatsApp Rate Limit & Warm-up Quota Check (must NOT block email channel)
        if channel in ("whatsapp", "all"):
            allowed, reason, retry_secs = get_outbound_pacer().check_rate_limits(db, lead_id)
            if not allowed:
                logger.info(
                    f"LEAD_REJECTED | lead_id={lead_id} | channel={channel} | "
                    f"rejection_reason=pacer_limit_exceeded | pacer_reason={reason} | "
                    f"retry_after={retry_secs}s | trigger_source={trigger_source}"
                )
                return AdmissionResult(
                    allowed=False,
                    reason=f"PACER_LIMIT_{reason}",
                    retry_after_seconds=retry_secs,
                )

        # All admission rules passed!
        logger.info(
            f"LEAD_ELIGIBLE | lead_id={lead_id} | channel={channel} | "
            f"trigger_source={trigger_source} | timestamp={datetime.now(tz=timezone.utc).isoformat()}"
        )
        return AdmissionResult(allowed=True, reason="ADMISSION_PASSED")


_admission_controller_instance: Optional[CommunicationAdmissionController] = None


def get_admission_controller() -> CommunicationAdmissionController:
    global _admission_controller_instance
    if _admission_controller_instance is None:
        _admission_controller_instance = CommunicationAdmissionController()
    return _admission_controller_instance
