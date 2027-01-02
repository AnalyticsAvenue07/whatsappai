"""
cleanup_test_lead_172.py — Scoped, Dry-Run-First Cleanup for Test Lead 172
=========================================================================
Safely inspects and cleans up ONLY test lead:
  - DB ID: 172
  - Name: "new lead test"
  - TeleCRM External ID: 6b39034325f24c709cf8c42e

Safety guarantees:
  1. Dry-run by default — ZERO database writes unless ``--apply`` is passed.
  2. Fails closed unless ALL THREE identifiers match (id, external lead_id, name).
  3. Never touches unrelated leads, sibling opt-outs, or sent/delivered history.
  4. Writes an immutable ``audit_logs`` snapshot before any mutation.
  5. Preserves ``audit_logs`` (ON DELETE SET NULL) and recipient opt-outs.
  6. Default ``--mode archive`` keeps ``leads.lead_id`` present with
     ``historical_import=True`` and ``status='Inactive'`` so:
       - ``communication_events``, ``lead_consent_records`` (opt-outs/revocations),
         ``conversations``, ``sent_emails``, and ``audit_logs`` remain 100% intact.
       - TeleCRM polling/webhooks CANNOT reimport the record as a new live lead.
  7. Optional ``--mode delete`` hard-deletes ONLY lead 172 and its pending jobs,
     but REFUSES (exit code 2) if ANY opt-out flag or denied/revoked consent
     record exists (because ``lead_consent_records`` uses ON DELETE CASCADE).
     Deleting requires also removing/archiving the lead inside TeleCRM to prevent
     reimport on overlap/lookback scans or webhook replays.

Usage (from backend/ directory or container /app):
    python -m app.scripts.cleanup_test_lead_172
    python -m app.scripts.cleanup_test_lead_172 --apply --mode archive
    python -m app.scripts.cleanup_test_lead_172 --apply --mode delete
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.database import SessionLocal
from app.utils.comm_utils import mask_email, mask_phone, normalize_phone

DEFAULT_LEAD_DB_ID = 172
DEFAULT_EXTERNAL_ID = "6b39034325f24c709cf8c42e"
DEFAULT_LEAD_NAME = "new lead test"

PENDING_COMM_STATUSES = ("PENDING", "PROCESSING", "RETRY", "RETRY_QUEUED", "SCHEDULED", "QUEUED")
PENDING_EMAIL_STATUSES = ("QUEUED", "SCHEDULED", "PROCESSING", "RETRY", "RETRY_QUEUED")
PENDING_NOTIF_STATUSES = ("PENDING", "PROCESSING", "RETRY", "RETRY_QUEUED")
PENDING_FOLLOWUP_STATUSES = ("PENDING", "PROCESSING", "DEFERRED", "DEFERRED_WINDOW_CLOSED")
PENDING_EMAIL_FOLLOWUP_STATUSES = ("pending", "processing", "queued", "scheduled")


def _scoped_lock_keys(lead_db_id: int, external_id: str) -> List[str]:
    return [
        f"lead_comm_lock_{lead_db_id}",
        f"email_lead_lock_{lead_db_id}",
        f"resend_greeting_{lead_db_id}",
        f"telecrm_ingest_{external_id}",
    ]


def _lead_snapshot(lead: models.Lead) -> Dict[str, Any]:
    return {
        "id": lead.id,
        "lead_id": lead.lead_id,
        "name": lead.name,
        "phone_masked": mask_phone(lead.phone) if lead.phone else None,
        "email_masked": mask_email(lead.email) if lead.email else None,
        "source": lead.source,
        "source_normalized": lead.source_normalized,
        "status": lead.status,
        "workflow_stage": lead.workflow_stage,
        "historical_import": bool(lead.historical_import),
        "communication_pending": bool(lead.communication_pending),
        "notification_sent": bool(lead.notification_sent),
        "welcome_email_sent": bool(lead.welcome_email_sent),
        "welcome_whatsapp_sent": bool(lead.welcome_whatsapp_sent),
        "email_status": lead.email_status,
        "whatsapp_status": lead.whatsapp_status,
        "opted_out": bool(lead.opted_out),
        "marketing_opted_out": bool(lead.marketing_opted_out),
        "whatsapp_opted_out": bool(lead.whatsapp_opted_out),
        "email_opted_out": bool(lead.email_opted_out),
        "created_at": lead.created_at.isoformat() if lead.created_at else None,
    }


def _find_sibling_leads(db: Session, lead: models.Lead) -> List[models.Lead]:
    norm = normalize_phone(lead.phone) if lead.phone else ""
    if not norm:
        return []
    candidates = {lead.phone, norm, f"+{norm}"}
    if len(norm) == 12 and norm.startswith("91"):
        candidates.add(norm[2:])
        candidates.add(f"0{norm[2:]}")
    rows = (
        db.query(models.Lead)
        .filter(models.Lead.id != lead.id, models.Lead.phone.in_(list(candidates)))
        .order_by(models.Lead.id.asc())
        .all()
    )
    return [r for r in rows if normalize_phone(r.phone) == norm]


def inspect_and_cleanup_test_lead(
    db: Session,
    *,
    lead_db_id: int = DEFAULT_LEAD_DB_ID,
    external_id: str = DEFAULT_EXTERNAL_ID,
    expected_name: str = DEFAULT_LEAD_NAME,
    mode: str = "archive",
    apply: bool = False,
    recorded_by: str = "operator_cli",
) -> Dict[str, Any]:
    """Inspect (dry-run) or safely clean up ONLY the exact matching test lead."""
    if mode not in ("archive", "delete"):
        raise ValueError(f"Unsupported mode: {mode!r} (expected 'archive' or 'delete')")

    now_utc = datetime.now(tz=timezone.utc)
    lead = db.query(models.Lead).filter(models.Lead.id == lead_db_id).first()
    ext_matches = (
        db.query(models.Lead)
        .filter(models.Lead.lead_id == external_id)
        .order_by(models.Lead.id.asc())
        .all()
    )

    if lead is None:
        return {
            "status": "not_found",
            "apply": apply,
            "mode": mode,
            "target": {"id": lead_db_id, "external_id": external_id, "expected_name": expected_name},
            "external_id_matches": [_lead_snapshot(r) for r in ext_matches],
            "note": (
                "Lead DB ID not found. If external_id_matches is non-empty, "
                "TeleCRM synchronization or webhook may have already reimported the record under a new ID."
            ),
        }

    # Strict identity check — fail closed on any mismatch
    actual_ext = str(lead.lead_id or "").strip()
    actual_name = str(lead.name or "").strip().lower()
    expected_name_norm = str(expected_name or "").strip().lower()
    mismatches: List[str] = []
    if actual_ext != external_id:
        mismatches.append(f"external_id mismatch: actual={actual_ext!r}, expected={external_id!r}")
    if actual_name != expected_name_norm:
        mismatches.append(f"name mismatch: actual={lead.name!r}, expected={expected_name!r}")
    if mismatches:
        return {
            "status": "identity_mismatch_aborted",
            "apply": False,
            "mode": mode,
            "target": _lead_snapshot(lead),
            "mismatches": mismatches,
        }

    lock_keys = _scoped_lock_keys(lead.id, external_id)

    pending_comm_q = (
        db.query(models.LeadCommunicationQueue)
        .filter(
            models.LeadCommunicationQueue.lead_id == lead.id,
            models.LeadCommunicationQueue.status.in_(PENDING_COMM_STATUSES),
        )
        .all()
    )
    pending_email_q = (
        db.query(models.EmailPacingQueue)
        .filter(
            models.EmailPacingQueue.lead_id == lead.id,
            models.EmailPacingQueue.status.in_(PENDING_EMAIL_STATUSES),
        )
        .all()
    )
    pending_notif_q = (
        db.query(models.LeadGroupNotificationQueue)
        .filter(
            (models.LeadGroupNotificationQueue.lead_id == lead.id)
            | (models.LeadGroupNotificationQueue.crm_lead_id == external_id),
            models.LeadGroupNotificationQueue.status.in_(PENDING_NOTIF_STATUSES),
        )
        .all()
    )
    pending_followups = (
        db.query(models.LeadFollowupSchedule)
        .filter(
            models.LeadFollowupSchedule.lead_id == lead.id,
            models.LeadFollowupSchedule.status.in_(PENDING_FOLLOWUP_STATUSES),
        )
        .all()
    )
    pending_email_followups = (
        db.query(models.LeadEmailFollowup)
        .filter(
            models.LeadEmailFollowup.lead_id == lead.id,
            func.lower(models.LeadEmailFollowup.status).in_(PENDING_EMAIL_FOLLOWUP_STATUSES),
            models.LeadEmailFollowup.sent_at.is_(None),
        )
        .all()
    )
    scoped_locks = (
        db.query(models.JobLock)
        .filter(models.JobLock.lock_key.in_(lock_keys))
        .all()
    )

    # Audit & opt-out records to preserve
    consent_records = (
        db.query(models.LeadConsentRecord)
        .filter(models.LeadConsentRecord.lead_id == lead.id)
        .order_by(models.LeadConsentRecord.id.asc())
        .all()
    )
    has_revoked_or_denied_consent = any(
        (not r.consent_granted) or (r.revoked_at is not None) for r in consent_records
    )
    has_opt_out_flag = any([
        bool(lead.opted_out),
        bool(lead.marketing_opted_out),
        bool(lead.whatsapp_opted_out),
        bool(lead.email_opted_out),
    ])
    sibling_leads = _find_sibling_leads(db, lead)

    audit_count = db.query(models.AuditLog).filter(models.AuditLog.lead_id == lead.id).count()
    comm_event_count = db.query(models.CommunicationEvent).filter(models.CommunicationEvent.lead_id == lead.id).count()
    comm_events_sent_count = (
        db.query(models.CommunicationEvent)
        .filter(
            models.CommunicationEvent.lead_id == lead.id,
            models.CommunicationEvent.delivery_status.in_(
                ["SENT", "DELIVERED", "READ", "RECIPIENT_CONFIRMED_DELIVERY", "HELD_FOR_QUALITY_ASSESSMENT"]
            ),
        )
        .count()
    )
    sent_email_count = db.query(models.SentEmail).filter(models.SentEmail.lead_id == lead.id).count()
    conversation_count = db.query(models.Conversation).filter(models.Conversation.lead_id == lead.id).count()
    token_count = db.query(models.ConsentCaptureToken).filter(models.ConsentCaptureToken.lead_id == lead.id).count()
    email_thread_count = db.query(models.EmailThread).filter(models.EmailThread.lead_id == lead.id).count()
    dlq_count = db.query(models.DeadLetterQueue).filter(models.DeadLetterQueue.lead_id == lead.id).count()
    hist_camp_count = (
        db.query(models.HistoricalCampaignEvent)
        .filter(models.HistoricalCampaignEvent.lead_id == lead.id)
        .count()
    )

    plan: Dict[str, Any] = {
        "status": "dry_run" if not apply else "pending_apply",
        "apply": apply,
        "mode": mode,
        "timestamp": now_utc.isoformat(),
        "target_lead": _lead_snapshot(lead),
        "duplicate_external_id_rows": [r.id for r in ext_matches if r.id != lead.id],
        "pending_jobs_scoped_to_lead": {
            "lead_communication_queue": [{"id": r.id, "status": r.status, "correlation_id": r.correlation_id} for r in pending_comm_q],
            "email_pacing_queue": [{"id": r.id, "status": r.status, "correlation_id": r.correlation_id} for r in pending_email_q],
            "lead_group_notification_queue": [{"id": r.id, "status": r.status, "lead_id": r.lead_id, "crm_lead_id": r.crm_lead_id} for r in pending_notif_q],
            "lead_followup_schedule": [{"id": r.id, "status": r.status, "followup_type": r.followup_type} for r in pending_followups],
            "lead_email_followups": [{"id": r.id, "status": r.status, "stage": r.stage} for r in pending_email_followups],
            "job_locks": [r.lock_key for r in scoped_locks],
        },
        "preserved_records": {
            "audit_logs_count": audit_count,
            "communication_events_count": comm_event_count,
            "communication_events_provider_accepted_count": comm_events_sent_count,
            "sent_emails_count": sent_email_count,
            "conversations_count": conversation_count,
            "lead_consent_records": [
                {
                    "id": r.id,
                    "channel": r.channel,
                    "consent_granted": bool(r.consent_granted),
                    "consent_source": r.consent_source,
                    "revoked_at": r.revoked_at.isoformat() if r.revoked_at else None,
                }
                for r in consent_records
            ],
            "consent_capture_tokens_count": token_count,
            "email_threads_count": email_thread_count,
            "dead_letter_queue_count": dlq_count,
            "historical_campaign_events_count": hist_camp_count,
            "sibling_leads_untouched": [
                {"id": s.id, "lead_id": s.lead_id, "opted_out": bool(s.opted_out or s.marketing_opted_out)}
                for s in sibling_leads
            ],
        },
        "opt_out_protection": {
            "has_opt_out_flag": has_opt_out_flag,
            "has_revoked_or_denied_consent": has_revoked_or_denied_consent,
            "hard_delete_allowed": not (has_opt_out_flag or has_revoked_or_denied_consent),
        },
        "telecrm_reimport_analysis": {
            "lookup_key": "leads.lead_id (external TeleCRM ID)",
            "reimport_vectors_if_hard_deleted": [
                "LeadSyncScheduler overlap window (last_successful_sync - TELECRM_SYNC_OVERLAP_MINUTES, default 5m)",
                "Missing checkpoint / restart fallback (TELECRM_SYNC_LOOKBACK_MINUTES, default 1440m / 24h)",
                "TELECRM_ORDERING_UNVERIFIED full scan within TELECRM_SYNC_MAX_PAGES",
                "TeleCRM webhook replay (POST /webhooks/telecrm) carrying lead_id=6b39034325f24c709cf8c42e",
            ],
            "archive_mode_prevents_reimport": True,
            "delete_mode_requires_telecrm_deletion": True,
        },
    }

    if not apply:
        return plan

    # Safety gate for hard delete when opt-out or revocation rows exist
    if mode == "delete" and (has_opt_out_flag or has_revoked_or_denied_consent):
        plan["status"] = "refused_opt_out_preservation"
        plan["error"] = (
            "Refusing --mode delete because lead has opt-out flags or revoked/denied consent records "
            "that would be cascade-deleted via FK ON DELETE CASCADE. Use --mode archive instead."
        )
        return plan

    # Write immutable audit snapshot BEFORE mutating
    audit_entry = models.AuditLog(
        event_type="TEST_LEAD_CLEANUP",
        lead_id=lead.id,
        phone=lead.phone,
        request_id=f"cleanup_lead_{lead.id}_{int(now_utc.timestamp())}",
        severity="warning",
        details={
            "mode": mode,
            "recorded_by": recorded_by,
            "executed_at": now_utc.isoformat(),
            "lead_snapshot": _lead_snapshot(lead),
            "pending_jobs_cleared": plan["pending_jobs_scoped_to_lead"],
            "preserved_counts": {
                "audit_logs": audit_count,
                "communication_events": comm_event_count,
                "lead_consent_records": len(consent_records),
                "sent_emails": sent_email_count,
                "conversations": conversation_count,
                "dead_letter_queue": dlq_count,
            },
            "note": (
                "Archived to block TeleCRM sync/webhook reimport while preserving audit & opt-out rows."
                if mode == "archive"
                else "Hard-deleted test lead (no opt-outs present); archive/delete in TeleCRM to prevent reimport."
            ),
        },
    )
    db.add(audit_entry)
    db.flush()

    actions: List[str] = []

    # Clear ONLY pending jobs scoped strictly to this lead
    for row in pending_comm_q:
        row.status = "CANCELLED"
        row.last_error = "test_lead_cleanup_cancelled"
        actions.append(f"cancelled lead_communication_queue.id={row.id}")
    for row in pending_email_q:
        row.status = "CANCELLED"
        row.worker_id = None
        row.last_error = "test_lead_cleanup_cancelled"
        actions.append(f"cancelled email_pacing_queue.id={row.id}")
    for row in pending_notif_q:
        row.status = "CANCELLED"
        row.error = "test_lead_cleanup_cancelled"
        actions.append(f"cancelled lead_group_notification_queue.id={row.id}")
    for row in pending_followups:
        row.status = "CANCELLED"
        row.cancel_reason = "test_lead_cleanup_cancelled"
        actions.append(f"cancelled lead_followup_schedule.id={row.id}")
    for row in pending_email_followups:
        row.status = "cancelled"
        row.error_detail = "test_lead_cleanup_cancelled"
        actions.append(f"cancelled lead_email_followups.id={row.id}")
    for lock in scoped_locks:
        actions.append(f"deleted job_locks.lock_key={lock.lock_key}")
        db.delete(lock)

    if mode == "archive":
        lead.historical_import = True
        lead.communication_pending = False
        lead.status = "Inactive"
        lead.initial_followup_sequence_stopped = True
        lead.sequence_stop_reason = "test_lead_cleanup_archived"
        lead.workflow_stage = "COMPLETED"
        lead.workflow_stage_updated_at = now_utc
        lead.workflow_next_retry_at = None
        if str(lead.email_status or "").upper() in ("", "NOT_CREATED", "QUEUED", "SCHEDULED", "PROCESSING", "RETRY_QUEUED"):
            lead.email_status = "CANCELLED"
        if str(lead.whatsapp_status or "").upper() in ("", "NOT_CREATED", "QUEUED", "SCHEDULED", "PROCESSING", "RETRY_QUEUED"):
            lead.whatsapp_status = "CANCELLED"
        actions.append(
            f"archived leads.id={lead.id} (historical_import=True, status=Inactive, "
            "all audit/consent/communication history preserved, TeleCRM reimport blocked)"
        )
    else:
        # Hard-delete strictly scoped to exact id + external_id
        deleted_rows = (
            db.query(models.Lead)
            .filter(models.Lead.id == lead.id, models.Lead.lead_id == external_id)
            .delete(synchronize_session=False)
        )
        if deleted_rows != 1:
            db.rollback()
            raise RuntimeError(f"Safety abort: expected to delete 1 lead row, matched {deleted_rows}")
        actions.append(
            f"hard_deleted leads.id={lead.id} (external_id={external_id}); "
            "audit_logs preserved with lead_id=NULL; DELETE/ARCHIVE IN TELECRM TO PREVENT REIMPORT"
        )

    db.commit()
    plan["status"] = "applied"
    plan["audit_log_id"] = audit_entry.id
    plan["actions"] = actions
    return plan


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lead-id", type=int, default=DEFAULT_LEAD_DB_ID)
    parser.add_argument("--external-id", default=DEFAULT_EXTERNAL_ID)
    parser.add_argument("--name", default=DEFAULT_LEAD_NAME)
    parser.add_argument("--mode", choices=("archive", "delete"), default="archive")
    parser.add_argument("--apply", action="store_true", help="Apply cleanup (default is read-only dry-run)")
    parser.add_argument("--recorded-by", default="operator_cli")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        result = inspect_and_cleanup_test_lead(
            db,
            lead_db_id=args.lead_id,
            external_id=args.external_id,
            expected_name=args.name,
            mode=args.mode,
            apply=args.apply,
            recorded_by=args.recorded_by,
        )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    print(json.dumps(result, indent=2))
    if result.get("status") in ("identity_mismatch_aborted", "refused_opt_out_preservation"):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
