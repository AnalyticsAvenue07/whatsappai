"""
consent_service.py — Centralized Channel-Specific Marketing Consent Enforcement

Single source of truth for normal fresh-lead, follow-up, email, WhatsApp, queue,
and recovery workflows. Wraps HistoricalTeleCRMCampaignService.evaluate_channel_consent()
and LeadConsentRecord so consent rules cannot drift across modules.

Policy invariants:
- WhatsApp marketing and Email marketing are strictly independent per channel.
- Normal workflows require explicit affirmative consent PLUS valid consent_source
  and valid parseable consent_timestamp (require_provenance=True).
- Absence of opt-out or presence of a phone number / email address NEVER grants consent.
- Global opt-out (opted_out) and marketing opt-out (marketing_opted_out) override
  any previously granted consent immediately and fail closed.
- Internal CRM group notifications ("crm_group") are operational and remain
  independent of candidate marketing consent, and may NEVER target a candidate's
  personal phone number.
- Consent timestamps and sources are NEVER fabricated or backfilled.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from app import crud, models
from app.services.historical_telecrm_campaign_service import (
    ConsentEvaluation,
    HistoricalTeleCRMCampaignService,
    _parse_bool_consent,
    _parse_optional_timestamp,
)

logger = logging.getLogger(__name__)

OPERATIONAL_GROUP_CHANNELS = frozenset({"crm_group", "internal_group", "operational_group"})
ALLOWED_INTERNAL_GROUP_NAMES = frozenset({"crm testing", "crm updates"})


class ConsentRequiredError(PermissionError):
    """Raised when candidate marketing consent is missing, incomplete, denied, or revoked."""

    def __init__(self, evaluation: ConsentEvaluation):
        self.evaluation = evaluation
        super().__init__(
            f"CONSENT_REQUIRED | channel={evaluation.channel} | status={evaluation.status} | "
            f"reason={evaluation.exclusion_reason}"
        )


class ConsentService:
    """Centralized consent evaluation, provenance validation, and revocation helper."""

    @staticmethod
    def is_operational_channel(channel: str) -> bool:
        return str(channel or "").strip().lower() in OPERATIONAL_GROUP_CHANNELS

    @staticmethod
    def is_internal_group_target(target: Optional[str]) -> bool:
        """
        Verify whether a destination identifier is a genuine internal CRM group target
        (either a WhatsApp group JID ending in '@g.us' or an approved internal group name),
        and NOT a candidate's personal phone number.
        """
        if not target or not isinstance(target, str):
            return False
        s = target.strip()
        if not s:
            return False
        if s.endswith("@g.us"):
            return True
        if s.lower() in ALLOWED_INTERNAL_GROUP_NAMES:
            return True
        # Reject any pure numeric / E.164 phone-like target or personal JID
        if s.endswith("@s.whatsapp.net") or s.endswith("@c.us"):
            return False
        digits = re.sub(r"[^\d]", "", s)
        if len(digits) >= 7 and not re.search(r"[a-zA-Z]", s):
            return False
        return False

    @classmethod
    def evaluate_channel_consent(
        cls,
        db: Optional[Session],
        lead: Optional[models.Lead],
        channel: str,
        *,
        require_provenance: bool = True,
    ) -> ConsentEvaluation:
        """
        Evaluate channel-specific consent for a Lead object.
        Fails closed when lead is None, opted out, denied, revoked, or missing source/timestamp.
        """
        eval_res = HistoricalTeleCRMCampaignService.evaluate_channel_consent(
            db,
            lead,
            channel,
            require_provenance=require_provenance,
        )
        return eval_res

    @classmethod
    def evaluate_lead_id_consent(
        cls,
        db: Session,
        lead_id: Optional[int],
        channel: str,
        *,
        require_provenance: bool = True,
    ) -> ConsentEvaluation:
        """Evaluate consent by lead_id (always fails closed if lead not found)."""
        norm_channel = str(channel or "").strip().lower()
        if cls.is_operational_channel(norm_channel):
            return cls.evaluate_channel_consent(db, None, norm_channel, require_provenance=require_provenance)

        if lead_id is None:
            return ConsentEvaluation(
                channel=norm_channel,
                status="DENIED",
                granted=False,
                exclusion_reason="LEAD_ID_REQUIRED_FOR_CONSENT",
            )
        lead = crud.get_lead(db, lead_id)
        if not lead:
            return ConsentEvaluation(
                channel=norm_channel,
                status="DENIED",
                granted=False,
                exclusion_reason="LEAD_NOT_FOUND",
            )
        return cls.evaluate_channel_consent(db, lead, norm_channel, require_provenance=require_provenance)

    @classmethod
    def evaluate_for_recipient(
        cls,
        db: Session,
        *,
        channel: str,
        lead: Optional[models.Lead] = None,
        lead_id: Optional[int] = None,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        require_provenance: bool = True,
    ) -> ConsentEvaluation:
        """Resolve Lead by object, lead_id, phone, or email and evaluate consent (fail closed)."""
        norm_channel = str(channel or "").strip().lower()
        if cls.is_operational_channel(norm_channel):
            return cls.evaluate_channel_consent(db, lead, norm_channel, require_provenance=require_provenance)

        target_lead = lead
        if target_lead is None and lead_id is not None:
            target_lead = crud.get_lead(db, lead_id)
        if target_lead is None and phone and norm_channel == "whatsapp":
            target_lead = crud.get_lead_by_phone(db, phone)
        if target_lead is None and email and norm_channel == "email":
            target_lead = crud.get_lead_by_email(db, email)

        if target_lead is None:
            return ConsentEvaluation(
                channel=norm_channel,
                status="UNAVAILABLE_PENDING_REVIEW",
                granted=False,
                exclusion_reason="CONSENT_EVIDENCE_UNAVAILABLE_PENDING_REVIEW",
            )
        return cls.evaluate_channel_consent(db, target_lead, norm_channel, require_provenance=require_provenance)

    @classmethod
    def _suppress_channel_queues(cls, db: Session, lead_id: int, channel: Optional[str], reason: str) -> None:
        """Cancel/suppress pending follow-ups, awareness emails, and communication queues."""
        if not channel:
            crud.cancel_all_lead_followup_sequences(db, lead_id, reason=reason)
        elif str(channel).lower() == "whatsapp":
            crud.cancel_lead_followups(
                db,
                lead_id,
                followup_types=[
                    "INITIAL_5M", "INITIAL_30M", "INITIAL_1H", "INITIAL_6H",
                    "POST_CONVERSATION_15M", "POST_CONVERSATION_1H",
                    "POST_CONVERSATION_1D", "POST_CONVERSATION_3D", "POST_CONVERSATION_5D",
                    "MEMORY",
                ],
                reason=reason,
            )
            crud.cancel_lead_status_followups(db, lead_id, reason=reason)
        elif str(channel).lower() == "email":
            db.query(models.LeadFollowupSchedule).filter(
                models.LeadFollowupSchedule.lead_id == lead_id,
                models.LeadFollowupSchedule.followup_type.like("STATUS_EMAIL%"),
                models.LeadFollowupSchedule.status.in_(["PENDING", "DEFERRED", "PROCESSING"]),
            ).update(
                {
                    models.LeadFollowupSchedule.status: "CANCELLED",
                    models.LeadFollowupSchedule.cancel_reason: reason,
                },
                synchronize_session=False,
            )
            db.query(models.LeadEmailFollowup).filter(
                models.LeadEmailFollowup.lead_id == lead_id,
                models.LeadEmailFollowup.status == "pending",
                models.LeadEmailFollowup.sent_at.is_(None),
            ).update(
                {
                    models.LeadEmailFollowup.status: "skipped_opted_out",
                    models.LeadEmailFollowup.error_detail: f"Suppressed: {reason}",
                },
                synchronize_session=False,
            )
            db.query(models.EmailPacingQueue).filter(
                models.EmailPacingQueue.lead_id == lead_id,
                models.EmailPacingQueue.status.in_(["QUEUED", "SCHEDULED"]),
            ).update(
                {
                    models.EmailPacingQueue.status: "CANCELLED",
                    models.EmailPacingQueue.last_error: f"Suppressed: {reason}",
                },
                synchronize_session=False,
            )

        if not channel or str(channel).lower() == "whatsapp":
            comm_q = db.query(models.LeadCommunicationQueue).filter(
                models.LeadCommunicationQueue.lead_id == lead_id,
                models.LeadCommunicationQueue.status.in_(["PENDING", "PROCESSING", "RETRY"]),
            )
            comm_q.update(
                {
                    models.LeadCommunicationQueue.status: "SUPPRESSED",
                    models.LeadCommunicationQueue.last_error: f"Suppressed: {reason}",
                },
                synchronize_session=False,
            )

    @classmethod
    def sync_explicit_consent_from_payload(
        cls,
        db: Session,
        lead: models.Lead,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Persist explicit LeadConsentRecord rows ONLY when an incoming TeleCRM intake/update
        payload contains an explicit grant or denial with genuine source and timestamp
        provenance.

        Guarantees:
        - Historical imports (`lead.historical_import=True`) are never granted consent.
        - Evidence references, sources, and timestamps are preserved verbatim from TeleCRM
          and are NEVER fabricated.
        - Conflicting or ambiguous consent signals fail closed (never grant).
        - Updates and explicit revocations on existing records are applied cleanly and
          audited, while stale/replayed grants never overwrite an existing revocation.
        - Repeated identical payloads are strictly idempotent.
        """
        if not lead or not getattr(lead, "id", None):
            return {}

        if getattr(lead, "historical_import", False):
            return {}

        raw = payload if isinstance(payload, dict) else (lead.data if isinstance(getattr(lead, "data", None), dict) else {})
        if (
            isinstance(raw.get("raw_payload"), dict)
            and "fields" not in raw
            and "consent" not in raw
        ):
            raw = raw["raw_payload"]
        fields = raw.get("fields", {}) if isinstance(raw.get("fields"), dict) else {}
        nested = raw.get("consent", {}) if isinstance(raw.get("consent"), dict) else {}
        recorded: Dict[str, Any] = {}

        # Honor explicit TeleCRM opt-out booleans (never infer consent from their absence)
        explicit_global_optout = _parse_bool_consent(
            fields.get("opted_out") if fields.get("opted_out") is not None else raw.get("opted_out")
        )
        explicit_mkt_optout = _parse_bool_consent(
            fields.get("marketing_opted_out") if fields.get("marketing_opted_out") is not None else raw.get("marketing_opted_out")
        )
        if explicit_global_optout is True:
            if not getattr(lead, "opted_out", False):
                cls.record_opt_out(db, lead.id, opt_out_type="all", reason="telecrm_opted_out_flag")
            recorded["opted_out"] = True
        elif explicit_mkt_optout is True:
            if not getattr(lead, "marketing_opted_out", False):
                cls.record_opt_out(db, lead.id, opt_out_type="marketing", reason="telecrm_marketing_opted_out_flag")
            recorded["marketing_opted_out"] = True

        consented_channels = fields.get("consented_channels")
        if consented_channels is None:
            consented_channels = raw.get("consented_channels")

        for channel in ("whatsapp", "email"):
            existing = (
                db.query(models.LeadConsentRecord)
                .filter(
                    models.LeadConsentRecord.lead_id == lead.id,
                    models.LeadConsentRecord.channel == channel,
                )
                .order_by(models.LeadConsentRecord.id.desc())
                .first()
            )

            ch_nested = nested.get(channel)
            keys = (
                ("email_consent", "email_opt_in", "marketing_email_consent", "consent_email", "email_marketing_consent", "newsletter_consent")
                if channel == "email"
                else ("whatsapp_consent", "whatsapp_opt_in", "wa_consent", "marketing_whatsapp_consent", "consent_whatsapp", "whatsapp_marketing_consent")
            )

            observed_values: list[Optional[bool]] = []
            src_raw: Any = None
            ts_raw: Any = None
            rev_raw: Any = None
            ev_raw: Any = None

            if isinstance(ch_nested, dict):
                raw_val = ch_nested.get("granted", ch_nested.get("opt_in", ch_nested.get("status")))
                if raw_val is not None:
                    observed_values.append(_parse_bool_consent(raw_val))
                elif ch_nested:
                    observed_values.append(None)
                src_raw = ch_nested.get("source") or ch_nested.get("consent_source")
                ts_raw = ch_nested.get("timestamp") or ch_nested.get("at") or ch_nested.get("consent_timestamp")
                rev_raw = ch_nested.get("revoked_at")
                ev_raw = (
                    ch_nested.get("evidence_reference")
                    or ch_nested.get("evidence_ref")
                    or ch_nested.get("proof_id")
                    or ch_nested.get("consent_id")
                    or ch_nested.get("form_submission_id")
                    or ch_nested.get("proof_url")
                )
            elif ch_nested is not None:
                observed_values.append(_parse_bool_consent(ch_nested))

            for container in (fields, raw):
                for key in keys:
                    if key in container and container[key] is not None:
                        observed_values.append(_parse_bool_consent(container[key]))

            if not observed_values and isinstance(consented_channels, (list, tuple, set)):
                normalized_channels = {str(c).strip().lower() for c in consented_channels}
                if channel in normalized_channels:
                    observed_values.append(True)

            if not observed_values:
                continue

            is_ambiguous = any(v is None for v in observed_values)
            has_true = True in observed_values
            has_false = False in observed_values
            is_conflicting = has_true and has_false

            if src_raw is None:
                src_raw = (
                    fields.get(f"{channel}_consent_source")
                    or raw.get(f"{channel}_consent_source")
                    or fields.get("consent_source")
                    or raw.get("consent_source")
                    or fields.get("opt_in_source")
                    or raw.get("opt_in_source")
                )
            src_val = str(src_raw).strip() if src_raw is not None and str(src_raw).strip() else None

            if ts_raw is None:
                ts_raw = (
                    fields.get(f"{channel}_consent_timestamp")
                    or fields.get(f"{channel}_consent_at")
                    or raw.get(f"{channel}_consent_timestamp")
                    or raw.get(f"{channel}_consent_at")
                    or fields.get("consent_timestamp")
                    or fields.get("consent_at")
                    or fields.get("opt_in_timestamp")
                    or raw.get("consent_timestamp")
                    or raw.get("consent_at")
                    or raw.get("opt_in_timestamp")
                )
            ts_iso = _parse_optional_timestamp(ts_raw)

            if rev_raw is None:
                rev_raw = (
                    fields.get(f"{channel}_revoked_at")
                    or raw.get(f"{channel}_revoked_at")
                    or fields.get("revoked_at")
                    or raw.get("revoked_at")
                )
            rev_iso = _parse_optional_timestamp(rev_raw)

            if ev_raw is None:
                ev_raw = (
                    fields.get(f"{channel}_consent_evidence_reference")
                    or fields.get(f"{channel}_consent_evidence_ref")
                    or fields.get(f"{channel}_evidence_reference")
                    or fields.get(f"{channel}_evidence_ref")
                    or raw.get(f"{channel}_consent_evidence_reference")
                    or raw.get(f"{channel}_consent_evidence_ref")
                    or raw.get(f"{channel}_evidence_reference")
                    or raw.get(f"{channel}_evidence_ref")
                    or fields.get("consent_evidence_reference")
                    or fields.get("consent_evidence_ref")
                    or fields.get("evidence_reference")
                    or fields.get("evidence_ref")
                    or raw.get("consent_evidence_reference")
                    or raw.get("consent_evidence_ref")
                    or raw.get("evidence_reference")
                    or raw.get("evidence_ref")
                )
            ev_val = str(ev_raw).strip() if ev_raw is not None and str(ev_raw).strip() else None

            # Reject ambiguous/conflicting values (revoke active grant if conflict includes False)
            if is_ambiguous or is_conflicting:
                if existing and existing.consent_granted and has_false:
                    existing.consent_granted = False
                    if rev_iso:
                        existing.revoked_at = datetime.fromisoformat(rev_iso)
                    db.add(
                        models.AuditLog(
                            event_type="CONSENT_REVOKED",
                            lead_id=lead.id,
                            phone=getattr(lead, "phone", None),
                            details={
                                "channel": channel,
                                "reason": "conflicting_or_ambiguous_telecrm_consent",
                                "observed_values": [str(v) for v in observed_values],
                            },
                            severity="warning",
                        )
                    )
                    cls._suppress_channel_queues(db, lead.id, channel, reason="conflicting_consent_signals")
                    db.commit()
                    recorded[channel] = existing.id
                continue

            granted_val = bool(has_true and not has_false)

            # Explicit revocation or denial
            if granted_val is False:
                if src_val and ts_iso:
                    ts_dt = datetime.fromisoformat(ts_iso)
                    rev_dt = datetime.fromisoformat(rev_iso) if rev_iso else ts_dt
                    prev_state = bool(existing.consent_granted) if existing else None
                    rec = HistoricalTeleCRMCampaignService.record_consent(
                        db=db,
                        lead_id=lead.id,
                        channel=channel,
                        consent_granted=False,
                        consent_source=src_val,
                        consent_timestamp=ts_dt,
                        evidence_reference=ev_val,
                        recorded_by="telecrm_intake",
                        revoked_at=rev_dt,
                    )
                    if prev_state is True:
                        cls._suppress_channel_queues(db, lead.id, channel, reason="telecrm_consent_revoked")
                        db.commit()
                    recorded[channel] = rec.id
                elif existing and (existing.consent_granted or existing.revoked_at is None):
                    # Existing grant must be revoked immediately even if TeleCRM revocation omitted metadata;
                    # preserve original existing consent_source & consent_timestamp without fabricating new ones.
                    existing.consent_granted = False
                    if rev_iso or ts_iso:
                        existing.revoked_at = datetime.fromisoformat(rev_iso or ts_iso)
                    db.add(
                        models.AuditLog(
                            event_type="CONSENT_REVOKED",
                            lead_id=lead.id,
                            phone=getattr(lead, "phone", None),
                            details={
                                "channel": channel,
                                "reason": "telecrm_explicit_denial_without_new_provenance",
                                "preserved_source": existing.consent_source,
                            },
                            severity="warning",
                        )
                    )
                    cls._suppress_channel_queues(db, lead.id, channel, reason="telecrm_consent_revoked")
                    db.commit()
                    recorded[channel] = existing.id
                continue

            # Explicit affirmative grant — requires genuine source and valid timestamp, and no active opt-out
            if not src_val or not ts_iso:
                continue
            if getattr(lead, "opted_out", False) or getattr(lead, "marketing_opted_out", False):
                continue

            ts_dt = datetime.fromisoformat(ts_iso)
            if existing is not None:
                prev_ts = existing.consent_timestamp
                if prev_ts and prev_ts.tzinfo is None:
                    prev_ts = prev_ts.replace(tzinfo=timezone.utc)
                prev_rev = existing.revoked_at
                if prev_rev and prev_rev.tzinfo is None:
                    prev_rev = prev_rev.replace(tzinfo=timezone.utc)

                # Never allow an older/replayed TeleCRM payload to turn a revocation into a grant
                if prev_rev is not None or not existing.consent_granted:
                    rev_ref = prev_rev or prev_ts
                    if rev_ref is not None and ts_dt <= rev_ref:
                        continue
                elif prev_ts is not None and ts_dt < prev_ts:
                    continue

            rec = HistoricalTeleCRMCampaignService.record_consent(
                db=db,
                lead_id=lead.id,
                channel=channel,
                consent_granted=True,
                consent_source=src_val,
                consent_timestamp=ts_dt,
                evidence_reference=ev_val,
                recorded_by="telecrm_intake",
            )
            recorded[channel] = rec.id

        return recorded

    @classmethod
    def revoke_consent(
        cls,
        db: Session,
        lead_id: int,
        channel: Optional[str] = None,
        reason: str = "consent_revoked",
        suppress_pending_queues: bool = True,
    ) -> Dict[str, Any]:
        """
        Revoke explicit marketing consent for a lead (specific channel or all channels)
        and optionally cancel/suppress pending outbound schedules and queues.
        """
        now_utc = datetime.now(tz=timezone.utc)
        q = db.query(models.LeadConsentRecord).filter(models.LeadConsentRecord.lead_id == lead_id)
        if channel:
            q = q.filter(models.LeadConsentRecord.channel == str(channel).strip().lower())
        rows = q.all()
        updated = 0
        for row in rows:
            if row.consent_granted or row.revoked_at is None:
                row.consent_granted = False
                row.revoked_at = row.revoked_at or now_utc
                db.add(
                    models.AuditLog(
                        event_type="CONSENT_REVOKED",
                        lead_id=lead_id,
                        details={
                            "channel": row.channel,
                            "reason": reason,
                            "consent_source": row.consent_source,
                            "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
                        },
                        severity="warning",
                    )
                )
                updated += 1

        if suppress_pending_queues:
            cls._suppress_channel_queues(db, lead_id, channel, reason=reason)

        db.commit()
        return {"lead_id": lead_id, "channel": channel or "all", "records_revoked": updated, "reason": reason}

    @classmethod
    def record_opt_out(
        cls,
        db: Session,
        lead_id: int,
        *,
        opt_out_type: str = "global",
        reason: str = "candidate_opted_out",
    ) -> Dict[str, Any]:
        """Record global or marketing opt-out and revoke all marketing consent & queues."""
        res = HistoricalTeleCRMCampaignService.record_opt_out(db, lead_id, opt_out_type=opt_out_type)
        rev = cls.revoke_consent(db, lead_id, channel=None, reason=reason, suppress_pending_queues=True)
        res["revoked_records"] = rev["records_revoked"]
        return res


from dataclasses import dataclass
from app.utils.comm_utils import normalize_phone


@dataclass(frozen=True)
class ConsentDecision:
    """Normalized consent check outcome for normal outbound & follow-up layers."""

    allowed: bool
    channel: str
    status: str
    reason: str
    consent_source: Optional[str] = None
    consent_timestamp: Optional[str] = None
    evidence_ref: Optional[str] = None


def normalize_consent_channel(
    channel: Optional[str],
    *,
    message_type: Optional[str] = None,
    is_internal_group: bool = False,
) -> str:
    if is_internal_group:
        return "crm_group"
    ch = (channel or "").strip().lower()
    mt = (message_type or "").strip().upper()
    if ch in ("crm_group", "crm_notification", "internal_group", "crm_baileys", "group"):
        return "crm_group"
    if mt in ("CRM_NOTIFICATION", "INTERNAL_GROUP_ALERT", "CRM_ALERT"):
        return "crm_group"
    if ch in ("email", "smtp") or "EMAIL" in mt:
        return "email"
    if ch in ("whatsapp", "whatsapp_cloud", "meta", "customer_meta", "baileys"):
        return "whatsapp"
    return ch or "whatsapp"


def _looks_like_personal_phone(target: Optional[str]) -> bool:
    if not target:
        return False
    raw = str(target).strip()
    if not raw or "@g.us" in raw:
        return False
    if raw.endswith("@s.whatsapp.net") or raw.endswith("@c.us"):
        return True
    digits = "".join(c for c in raw if c.isdigit())
    if raw.replace("+", "").replace("-", "").replace(" ", "").isdigit() and 8 <= len(digits) <= 15:
        return True
    return False


def evaluate_lead_consent(
    db: Optional[Session],
    lead: Optional[models.Lead],
    channel: str,
    *,
    lead_id: Optional[int] = None,
    message_type: Optional[str] = None,
    is_operational_group: bool = False,
    recipient: Optional[str] = None,
    group_name: Optional[str] = None,
) -> ConsentDecision:
    """Unified consent check wrapping ConsentService & HistoricalTeleCRMCampaignService."""
    norm_channel = normalize_consent_channel(
        channel,
        message_type=message_type,
        is_internal_group=is_operational_group,
    )

    own_db: Optional[Session] = None
    active_db = db
    try:
        if lead is None and lead_id is not None:
            if active_db is None:
                from app.database import SessionLocal
                own_db = SessionLocal()
                active_db = own_db
            lead = crud.get_lead(active_db, lead_id)

        if norm_channel == "crm_group":
            target_recipient = recipient or group_name
            if target_recipient:
                candidate_phone = normalize_phone(getattr(lead, "phone", None)) if lead else ""
                target_norm = normalize_phone(target_recipient) if "@g.us" not in str(target_recipient) else ""
                if candidate_phone and target_norm and candidate_phone == target_norm:
                    return ConsentDecision(
                        allowed=False,
                        channel="crm_group",
                        status="DENIED",
                        reason="internal_notification_cannot_target_candidate_phone",
                    )
                if _looks_like_personal_phone(target_recipient):
                    return ConsentDecision(
                        allowed=False,
                        channel="crm_group",
                        status="DENIED",
                        reason="internal_notification_requires_group_not_personal_phone",
                    )
            return ConsentDecision(
                allowed=True,
                channel="crm_group",
                status="OPERATIONAL_EXEMPT",
                reason="operational_crm_notification_exempt",
                consent_source="internal_operational_notification",
                evidence_ref="operational_internal_crm_notification",
            )

        if lead is None:
            return ConsentDecision(
                allowed=False,
                channel=norm_channel,
                status="INVALID_LEAD",
                reason="lead_not_found",
            )
        if getattr(lead, "deleted", False):
            return ConsentDecision(
                allowed=False,
                channel=norm_channel,
                status="INVALID_LEAD",
                reason="lead_deleted",
            )
        if getattr(lead, "is_duplicate", False):
            return ConsentDecision(
                allowed=False,
                channel=norm_channel,
                status="INVALID_LEAD",
                reason="duplicate_lead",
            )
        if getattr(lead, "opted_out", False):
            return ConsentDecision(
                allowed=False,
                channel=norm_channel,
                status="OPTED_OUT",
                reason="global_opt_out",
                consent_timestamp=_parse_optional_timestamp(getattr(lead, "opted_out_at", None)),
            )
        if getattr(lead, "marketing_opted_out", False):
            return ConsentDecision(
                allowed=False,
                channel=norm_channel,
                status="OPTED_OUT",
                reason="marketing_opt_out",
                consent_timestamp=_parse_optional_timestamp(getattr(lead, "marketing_opted_out_at", None)),
            )

        if active_db is None:
            from app.database import SessionLocal
            own_db = SessionLocal()
            active_db = own_db

        ev = ConsentService.evaluate_channel_consent(active_db, lead, norm_channel, require_provenance=True)
        if not ev.granted:
            return ConsentDecision(
                allowed=False,
                channel=norm_channel,
                status=ev.status,
                reason=(ev.exclusion_reason or ev.status or "consent_missing").lower(),
                consent_source=ev.consent_source,
                consent_timestamp=ev.consent_timestamp,
                evidence_ref=ev.evidence_ref,
            )

        src = str(ev.consent_source).strip() if ev.consent_source else ""
        ts_iso = _parse_optional_timestamp(ev.consent_timestamp)
        if not src:
            return ConsentDecision(
                allowed=False,
                channel=norm_channel,
                status="UNAVAILABLE_PENDING_REVIEW",
                reason="missing_consent_source",
                consent_timestamp=ts_iso,
                evidence_ref=ev.evidence_ref,
            )
        if not ts_iso:
            return ConsentDecision(
                allowed=False,
                channel=norm_channel,
                status="UNAVAILABLE_PENDING_REVIEW",
                reason="missing_consent_timestamp",
                consent_source=src,
                evidence_ref=ev.evidence_ref,
            )
        return ConsentDecision(
            allowed=True,
            channel=norm_channel,
            status="GRANTED",
            reason="consent_granted",
            consent_source=src,
            consent_timestamp=ts_iso,
            evidence_ref=ev.evidence_ref,
        )
    finally:
        if own_db is not None:
            try:
                own_db.close()
            except Exception:
                pass
