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

import hashlib
import hmac
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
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
            from app.services.canonical_lead_resolver import CanonicalLeadResolver

            inspection = CanonicalLeadResolver.inspect_phone_matches(db, phone)
            if inspection.has_conflicting_opt_out:
                return ConsentEvaluation(
                    channel=norm_channel,
                    status="OPTED_OUT",
                    granted=False,
                    exclusion_reason="RECIPIENT_OPTED_OUT_OR_REVOKED_ON_DUPLICATE",
                )
            if inspection.is_ambiguous:
                return ConsentEvaluation(
                    channel=norm_channel,
                    status="UNAVAILABLE_PENDING_REVIEW",
                    granted=False,
                    exclusion_reason=f"AMBIGUOUS_DUPLICATE_LEADS_REVIEW_REQUIRED:{inspection.ambiguity_reason}",
                )
            target_lead = inspection.canonical_lead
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
    def evaluate_reply_eligibility(
        cls,
        db: Optional[Session],
        *,
        lead: Optional[models.Lead] = None,
        lead_id: Optional[int] = None,
        has_inbound_context: Optional[bool] = None,
    ) -> ConsentEvaluation:
        """
        Evaluate transactional/service reply eligibility (AI_REPLY / USER_REPLY).

        Policy distinction:
        - Proactive/marketing outbound (WELCOME_MESSAGE, FOLLOW_UP, CAMPAIGN) requires
          explicit affirmative marketing consent (LeadConsentRecord with source & timestamp).
        - Direct conversational replies (AI_REPLY / USER_REPLY) respond to an inbound
          customer message within the 24h WhatsApp Customer Service Window and are NOT
          unsolicited marketing, so they do not require marketing opt-in.
        - However, live replies are NOT blindly whitelisted: global opt-out (`opted_out`),
          deleted/duplicate lead status, and actual inbound conversation association are enforced.
        """
        target_lead = lead
        if target_lead is None and lead_id is not None and db is not None:
            target_lead = crud.get_lead(db, lead_id)

        if target_lead is not None:
            if getattr(target_lead, "deleted", False):
                return ConsentEvaluation(
                    channel="whatsapp",
                    status="DENIED",
                    granted=False,
                    exclusion_reason="LEAD_DELETED",
                )
            if getattr(target_lead, "is_duplicate", False):
                return ConsentEvaluation(
                    channel="whatsapp",
                    status="DENIED",
                    granted=False,
                    exclusion_reason="DUPLICATE_LEAD",
                )
            if getattr(target_lead, "opted_out", False):
                return ConsentEvaluation(
                    channel="whatsapp",
                    status="OPTED_OUT",
                    granted=False,
                    consent_timestamp=_parse_optional_timestamp(getattr(target_lead, "opted_out_at", None)),
                    exclusion_reason="RECIPIENT_OPTED_OUT",
                )
            if getattr(target_lead, "historical_import", False):
                has_window = bool(getattr(target_lead, "last_customer_message_at", None))
                if not has_window and has_inbound_context is not True:
                    return ConsentEvaluation(
                        channel="whatsapp",
                        status="DENIED",
                        granted=False,
                        exclusion_reason="HISTORICAL_LEAD_NO_INBOUND_CONVERSATION",
                    )

        if has_inbound_context is False:
            return ConsentEvaluation(
                channel="whatsapp",
                status="DENIED",
                granted=False,
                exclusion_reason="LIVE_REPLY_REQUIRES_INBOUND_CONVERSATION",
            )

        return ConsentEvaluation(
            channel="whatsapp",
            status="TRANSACTIONAL_SERVICE_REPLY",
            granted=True,
            consent_source="inbound_customer_service_window",
            evidence_ref="whatsapp_24h_service_reply",
        )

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

    CONSENT_METADATA_KEYS = frozenset({
        "consent",
        "consented_channels",
        "opted_out",
        "marketing_opted_out",
        "consent_source",
        "opt_in_source",
        "consent_timestamp",
        "consent_at",
        "opt_in_timestamp",
        "consent_given_at",
        "revoked_at",
        "consent_evidence_reference",
        "consent_evidence_ref",
        "consent_evidence",
        "evidence_reference",
        "evidence_ref",
        "marketing_consent",
        "email_consent",
        "email_opt_in",
        "email_optin",
        "opt_in_email",
        "marketing_email_consent",
        "consent_email",
        "email_marketing_consent",
        "newsletter_consent",
        "email_permission",
        "email_consent_status",
        "email_opt_in_status",
        "receive_email_updates",
        "Email Consent",
        "Email Opt-In",
        "Email Opt-in",
        "Email Permission",
        "email_consent_source",
        "email_consent_timestamp",
        "email_consent_at",
        "email_consent_evidence",
        "email_revoked_at",
        "whatsapp_consent",
        "whatsapp_opt_in",
        "whatsapp_optin",
        "opt_in_whatsapp",
        "wa_consent",
        "wa_opt_in",
        "wa_optin",
        "marketing_whatsapp_consent",
        "consent_whatsapp",
        "whatsapp_marketing_consent",
        "whatsapp_permission",
        "wa_permission",
        "whatsapp_consent_status",
        "wa_consent_status",
        "whatsapp_opt_in_status",
        "wa_opt_in_status",
        "receive_whatsapp_updates",
        "WhatsApp Consent",
        "WhatsApp Opt-In",
        "WhatsApp Opt-in",
        "WhatsApp Permission",
        "whatsapp_consent_source",
        "wa_consent_source",
        "whatsapp_consent_timestamp",
        "whatsapp_consent_at",
        "wa_consent_timestamp",
        "wa_consent_at",
        "whatsapp_consent_evidence",
        "wa_consent_evidence",
        "whatsapp_revoked_at",
        "wa_revoked_at",
        "permission_text",
        "consent_text",
        "disclaimer_text",
        "email_permission_text",
        "whatsapp_permission_text",
        "wa_permission_text",
        "field_data",
        "form_fields",
        "form_data",
        "custom_fields",
        "meta",
        "facebook",
        "fb_campaign_id",
        "fb_campaign",
        "fb_ad_id",
        "fb_ad",
        "ad_set_id",
        "ad_set_name",
        "captured_on",
        "fb_form_id",
        "facebook_form_id",
        "meta_form_id",
        "leadgen_form_id",
        "form_id",
        "campaign_id",
        "utm_campaign",
        "utm_source",
        "leadgen_created_time",
        "form_submitted_at",
        "source_timestamp",
        "email_updates",
        "consent_to_email",
        "contact_via_email",
        "i_agree_email",
        "email_opt_in_checkbox",
        "allow_email",
        "email_communication_consent",
        "Email Updates",
        "Consent to Email",
        "whatsapp_updates",
        "wa_updates",
        "consent_to_whatsapp",
        "contact_via_whatsapp",
        "i_agree_whatsapp",
        "whatsapp_opt_in_checkbox",
        "allow_whatsapp",
        "whatsapp_communication_consent",
        "receive_messages_on_whatsapp",
        "i_agree_to_whatsapp",
        "WhatsApp Updates",
        "Consent to WhatsApp",
        "general_communication_consent",
        "communication_consent",
        "business_communication_consent",
        "general_consent",
        "general_opt_in",
        "general_optin",
        "contact_consent",
        "contact_permission",
        "communication_permission",
        "marketing_opt_in",
        "marketing_optin",
        "consent_to_contact",
        "permission_to_contact",
        "agree_to_contact",
        "agree_to_communications",
        "receive_communications",
        "receive_updates",
        "receive_messages",
        "i_agree_to_be_contacted",
        "i_agree",
        "consent_given",
        "opt_in",
        "optin",
        "general_consent_source",
        "general_consent_timestamp",
        "general_consent_at",
        "general_consent_evidence_ref",
        "general_permission_text",
        "communication_permission_text",
        "enquiry_response_consent",
        "enquiry_consent",
        "inquiry_consent",
        "inquiry_response_consent",
        "callback_requested",
        "request_callback",
        "requested_details",
        "requested_info",
        "requested_brochure",
        "whatsapp_callback_requested",
        "contact_preference",
        "preferred_channel",
        "preferred_contact_method",
        "do_not_contact",
        "dnc",
        "dnd",
        "do_not_disturb",
        "unsubscribe",
        "unsubscribed",
        "actions",
        "activity_history",
        "activities",
        "timeline",
        "notes",
    })

    @staticmethod
    def _merge_channel_consent_entry(existing_entry: Any, incoming_entry: Any) -> Any:
        """
        Merge a per-channel `consent.<channel>` entry preserving provenance sub-fields
        on partial affirmative updates, while letting explicit denials/revocations always win.
        """
        if incoming_entry is None:
            return existing_entry
        if not isinstance(existing_entry, dict) or not isinstance(incoming_entry, dict):
            return incoming_entry
        inc_rev = incoming_entry.get("revoked_at")
        inc_raw = incoming_entry.get(
            "granted",
            incoming_entry.get("opt_in", incoming_entry.get("selection", incoming_entry.get("status"))),
        )
        inc_parsed = _parse_bool_consent(inc_raw) if inc_raw is not None else None
        if inc_rev is not None or inc_parsed is False:
            return dict(incoming_entry)
        merged_entry = dict(existing_entry)
        for k, v in incoming_entry.items():
            if v is not None and (not isinstance(v, str) or v.strip() != ""):
                merged_entry[k] = v
        return merged_entry

    @staticmethod
    def _merge_nested_block(
        existing_block: Any,
        incoming_block: Any,
        consent_keys: frozenset[str],
    ) -> Any:
        """Recursively preserve consent keys and nested sub-blocks on partial updates."""
        if not isinstance(existing_block, dict):
            return incoming_block
        merged_blk = dict(incoming_block) if isinstance(incoming_block, dict) else {}
        for k in consent_keys:
            if k in existing_block:
                ex_val = existing_block[k]
                in_val = merged_blk.get(k)
                if k not in merged_blk or in_val is None:
                    merged_blk[k] = ex_val
                elif isinstance(ex_val, list) and ex_val and isinstance(in_val, list) and len(in_val) == 0:
                    # Preserve non-empty evidence lists (actions/field_data/notes/etc.) when partial updates send []
                    merged_blk[k] = ex_val
                elif isinstance(ex_val, str) and ex_val.strip() and isinstance(in_val, str) and not in_val.strip():
                    merged_blk[k] = ex_val
        # Preserve nested consent.<channel> dicts inside this block
        ex_c = existing_block.get("consent")
        in_c = merged_blk.get("consent")
        if isinstance(ex_c, dict) and isinstance(in_c, dict):
            merged_c = dict(in_c)
            for ch in ("email", "whatsapp"):
                if ch in ex_c:
                    if ch not in merged_c or merged_c.get(ch) is None:
                        merged_c[ch] = ex_c[ch]
                    else:
                        merged_c[ch] = ConsentService._merge_channel_consent_entry(ex_c[ch], merged_c[ch])
            merged_blk["consent"] = merged_c
        # Recursively preserve nested sub-blocks (custom_fields, form_data, meta, facebook)
        for sub_key in ("custom_fields", "form_data", "meta", "facebook"):
            if sub_key in existing_block:
                ex_sub = existing_block.get(sub_key)
                in_sub = merged_blk.get(sub_key)
                if isinstance(ex_sub, dict):
                    merged_sub = ConsentService._merge_nested_block(ex_sub, in_sub, consent_keys)
                    if merged_sub:
                        merged_blk[sub_key] = merged_sub
                elif isinstance(ex_sub, list) and not in_sub:
                    merged_blk[sub_key] = ex_sub
        return merged_blk

    @staticmethod
    def merge_preserving_consent_data(
        existing_data: Optional[Dict[str, Any]],
        incoming_data: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """
        Merge an incoming TeleCRM lead payload with existing lead.data so that
        partial TeleCRM updates never silently wipe prior explicit consent fields
        or provenance metadata. Explicit incoming consent values (including denials
        and revocations) always win. Never fabricates consent.
        """
        if not isinstance(incoming_data, dict):
            return existing_data if isinstance(existing_data, dict) else incoming_data
        if not isinstance(existing_data, dict):
            return dict(incoming_data)

        consent_top_keys = ConsentService.CONSENT_METADATA_KEYS

        # Unwrap webhook-style `raw_payload` wrapper dicts so prior nested fields/consent are never lost
        effective_existing = existing_data
        if isinstance(existing_data.get("raw_payload"), dict):
            inner_existing = dict(existing_data["raw_payload"])
            effective_existing = ConsentService._merge_nested_block(existing_data, inner_existing, consent_top_keys)
            effective_existing.pop("raw_payload", None)

        effective_incoming = incoming_data
        if isinstance(incoming_data.get("raw_payload"), dict) and "fields" not in incoming_data:
            inner_incoming = dict(incoming_data["raw_payload"])
            effective_incoming = ConsentService._merge_nested_block(incoming_data, inner_incoming, consent_top_keys)
            effective_incoming.pop("raw_payload", None)

        merged = dict(effective_incoming)

        for k in consent_top_keys:
            if k in effective_existing:
                ex_val = effective_existing[k]
                in_val = merged.get(k)
                if k not in merged or in_val is None:
                    merged[k] = ex_val
                elif isinstance(ex_val, list) and ex_val and isinstance(in_val, list) and len(in_val) == 0:
                    # Preserve non-empty evidence lists (actions/field_data/notes/etc.) when partial updates send []
                    merged[k] = ex_val
                elif isinstance(ex_val, str) and ex_val.strip() and isinstance(in_val, str) and not in_val.strip():
                    merged[k] = ex_val

        existing_nested = effective_existing.get("consent")
        incoming_nested = merged.get("consent")
        if isinstance(existing_nested, dict) and isinstance(incoming_nested, dict):
            merged_nested = dict(incoming_nested)
            for ch in ("email", "whatsapp"):
                if ch in existing_nested:
                    if ch not in merged_nested or merged_nested.get(ch) is None:
                        merged_nested[ch] = existing_nested[ch]
                    else:
                        merged_nested[ch] = ConsentService._merge_channel_consent_entry(
                            existing_nested[ch], merged_nested[ch]
                        )
            merged["consent"] = merged_nested

        # Recursively preserve nested fields/custom_fields/form_data/meta/facebook blocks on partial updates
        for block_key in ("fields", "custom_fields", "form_data", "meta", "facebook"):
            if block_key in effective_existing:
                ex_blk = effective_existing.get(block_key)
                in_blk = merged.get(block_key)
                if isinstance(ex_blk, dict):
                    merged_blk = ConsentService._merge_nested_block(ex_blk, in_blk, consent_top_keys)
                    if merged_blk:
                        merged[block_key] = merged_blk
                elif isinstance(ex_blk, list) and not in_blk:
                    merged[block_key] = ex_blk

        return merged

    _DISALLOWED_FABRICATED_MARKERS = frozenset({
        "n/a", "na", "none", "null", "nil", "unknown", "tbd", "todo", "-", ".",
        "auto", "auto_granted", "auto-granted", "inferred", "assumed", "implicit",
        "default", "system_default", "manual_default", "phone_present",
        "email_present", "no_opt_out", "absence_of_opt_out", "lead_source",
        "test_fake", "placeholder",
    })

    @classmethod
    def _is_placeholder_value(cls, val: Optional[str]) -> bool:
        if val is None:
            return True
        clean = str(val).strip()
        if not clean:
            return True
        return clean.lower() in cls._DISALLOWED_FABRICATED_MARKERS

    @classmethod
    def validate_explicit_permission_input(
        cls,
        channel: str,
        perm_input: Any,
        *,
        require_complete_for_grant: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Strictly validate an explicit per-channel permission payload (e.g. from manual lead
        creation or permission update API). Never infers, defaults, or fabricates fields.

        Raises ValueError on incomplete, ambiguous, cross-channel, or fabricated evidence.
        """
        norm_ch = str(channel or "").strip().lower()
        if norm_ch not in ("email", "whatsapp"):
            raise ValueError(f"Unsupported permission channel: {channel}")
        if perm_input is None:
            return None

        if hasattr(perm_input, "model_dump"):
            raw = perm_input.model_dump()
        elif hasattr(perm_input, "dict"):
            raw = perm_input.dict()
        elif isinstance(perm_input, dict):
            raw = dict(perm_input)
        else:
            raise ValueError(f"{norm_ch}_permission must be an object with explicit evidence fields")

        # Treat completely empty object as omitted
        if all(raw.get(k) is None or (isinstance(raw.get(k), str) and not raw.get(k).strip()) for k in raw.keys()):
            return None

        sel_raw = raw.get("selection")
        if sel_raw is None:
            raise ValueError(f"{norm_ch}_permission.selection is required (explicit affirmative or negative selection)")
        parsed_sel = _parse_bool_consent(sel_raw)
        if parsed_sel is None:
            raise ValueError(
                f"{norm_ch}_permission.selection '{sel_raw}' is ambiguous; use an explicit affirmative "
                "(e.g. true, 'Yes, I agree') or negative (e.g. false, 'No') value"
            )
        selection_str = str(sel_raw).strip() if not isinstance(sel_raw, bool) else ("true" if sel_raw else "false")

        perm_text = str(raw.get("permission_text") or "").strip()
        src = str(raw.get("source") or "").strip()
        ts_raw = raw.get("timestamp")
        ts_iso = _parse_optional_timestamp(ts_raw)
        scope = str(raw.get("scope") or "").strip()
        ev_ref = str(raw.get("evidence_ref") or raw.get("evidence_reference") or "").strip()
        ev_notes = str(raw.get("evidence_notes") or "").strip() or None
        recorded_by = str(raw.get("recorded_by") or "manual_admin").strip() or "manual_admin"
        rev_raw = raw.get("revoked_at")
        rev_iso = _parse_optional_timestamp(rev_raw) if rev_raw is not None and str(rev_raw).strip() != "" else None
        if rev_raw is not None and str(rev_raw).strip() != "" and rev_iso is None:
            raise ValueError(f"{norm_ch}_permission.revoked_at is not a valid ISO-8601 timestamp")

        if require_complete_for_grant or parsed_sel is True:
            missing = []
            if cls._is_placeholder_value(perm_text) or len(perm_text) < 5:
                missing.append("permission_text (non-empty actual wording, min 5 chars)")
            if cls._is_placeholder_value(src):
                missing.append("source (genuine capture source; placeholder/inferred sources rejected)")
            if not ts_iso:
                missing.append("timestamp (valid ISO-8601 timestamp; never fabricated)")
            if cls._is_placeholder_value(scope):
                missing.append(f"scope (e.g. marketing_{norm_ch})")
            if cls._is_placeholder_value(ev_ref):
                missing.append("evidence_ref (verifiable artifact/form/call/portal reference)")
            else:
                from app.utils.comm_utils import is_generated_fallback_evidence_ref
                if is_generated_fallback_evidence_ref(ev_ref):
                    missing.append("evidence_ref (generated fallback references are not accepted as proof)")
            if missing:
                raise ValueError(
                    f"Incomplete or fabricated {norm_ch} permission evidence; missing/invalid: {', '.join(missing)}"
                )

            # Enforce strict independent channel scoping (email scope cannot grant whatsapp or vice versa)
            other_ch = "whatsapp" if norm_ch == "email" else "email"
            scope_low = scope.lower()
            if other_ch in scope_low and norm_ch not in scope_low:
                raise ValueError(
                    f"Cross-channel scope rejected: {norm_ch}_permission.scope='{scope}' cannot authorize {norm_ch}"
                )
            if norm_ch == "whatsapp" and "wa" not in scope_low and "whatsapp" not in scope_low:
                raise ValueError(
                    f"Invalid whatsapp_permission.scope='{scope}'; scope must explicitly reference 'whatsapp'"
                )
            if norm_ch == "email" and "email" not in scope_low and "e-mail" not in scope_low:
                raise ValueError(
                    f"Invalid email_permission.scope='{scope}'; scope must explicitly reference 'email'"
                )

        # Reject future timestamps (> 5 minutes ahead of UTC now) to block fabricated future dates
        if ts_iso:
            ts_dt = datetime.fromisoformat(ts_iso)
            if ts_dt > datetime.now(tz=timezone.utc) + timedelta(minutes=5):
                raise ValueError(f"{norm_ch}_permission.timestamp cannot be in the future")

        effective_granted = bool(parsed_sel is True and rev_iso is None)
        return {
            "channel": norm_ch,
            "granted": effective_granted,
            "selection": selection_str,
            "permission_text": perm_text or None,
            "source": src or None,
            "timestamp": ts_iso,
            "scope": scope or f"marketing_{norm_ch}",
            "evidence_ref": ev_ref or None,
            "evidence_notes": ev_notes,
            "recorded_by": recorded_by,
            "revoked_at": rev_iso,
        }

    @classmethod
    def reject_unverified_permission_evidence(
        cls,
        permission_evidence: Optional[Dict[str, Any]],
        *,
        validated_permissions: Dict[str, Optional[Dict[str, Any]]],
        raw_data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Reject raw caller-supplied `permission_evidence` that claims EXPLICIT_AGREEMENT
        for a channel without matching verified `email_permission`/`whatsapp_permission`
        or complete provenance inside `raw_data`.
        """
        if not isinstance(permission_evidence, dict):
            return
        channels = permission_evidence.get("channels")
        if not isinstance(channels, dict):
            return

        from app.utils.comm_utils import extract_source_and_permission_metadata
        extracted = extract_source_and_permission_metadata(
            permission_evidence.get("original_source") or permission_evidence.get("lead_source"),
            raw_data if isinstance(raw_data, dict) else {},
        )
        extracted_channels = (extracted.get("permission_evidence") or {}).get("channels") or {}

        for ch in ("email", "whatsapp"):
            ch_ev = channels.get(ch)
            if not isinstance(ch_ev, dict):
                continue
            cls_tag = str(ch_ev.get("classification") or "").strip().upper()
            if cls_tag != "EXPLICIT_AGREEMENT":
                continue
            if validated_permissions.get(ch) and validated_permissions[ch]["granted"]:
                continue
            ext_ch = extracted_channels.get(ch) or {}
            if str(ext_ch.get("classification") or "").upper() == "EXPLICIT_AGREEMENT":
                continue
            # Also validate claimed fields aren't missing/placeholder
            src = ch_ev.get("source")
            ts_iso = _parse_optional_timestamp(ch_ev.get("timestamp"))
            if cls._is_placeholder_value(src) or not ts_iso:
                raise ValueError(
                    f"Unverified or incomplete permission_evidence for channel '{ch}': "
                    "EXPLICIT_AGREEMENT requires valid source, timestamp, and matching permission payload"
                )
            raise ValueError(
                f"Rejected raw permission_evidence claiming EXPLICIT_AGREEMENT for '{ch}' "
                f"without matching {ch}_permission or verified source data"
            )

    @classmethod
    def get_lead_consent_summary(cls, db: Session, lead: models.Lead) -> Dict[str, Any]:
        """
        Return a read-only, independent per-channel consent summary for a lead,
        including explicit grant/denial/revocation distinction and active portal link state.
        """
        def _ch_info(channel: str) -> Dict[str, Any]:
            ev = cls.evaluate_channel_consent(db, lead, channel, require_provenance=True)
            rec = (
                db.query(models.LeadConsentRecord)
                .filter(
                    models.LeadConsentRecord.lead_id == lead.id,
                    models.LeadConsentRecord.channel == channel,
                )
                .order_by(models.LeadConsentRecord.id.desc())
                .first()
            )
            revoked_at_iso = _parse_optional_timestamp(rec.revoked_at) if rec and rec.revoked_at else None
            state_detail = ev.status
            if rec is not None and (rec.revoked_at is not None or not rec.consent_granted):
                revoke_logs = (
                    db.query(models.AuditLog.details)
                    .filter(
                        models.AuditLog.lead_id == lead.id,
                        models.AuditLog.event_type == "CONSENT_REVOKED",
                    )
                    .all()
                )
                has_revoke_audit = any(
                    isinstance(d, dict) and str(d.get("channel") or "").strip().lower() in ("", "all", channel)
                    for (d,) in revoke_logs
                )
                consent_ts = rec.consent_timestamp
                rev_ts = rec.revoked_at
                if consent_ts and consent_ts.tzinfo is None:
                    consent_ts = consent_ts.replace(tzinfo=timezone.utc)
                if rev_ts and rev_ts.tzinfo is None:
                    rev_ts = rev_ts.replace(tzinfo=timezone.utc)
                is_revoked_after_grant = bool(
                    rev_ts is not None
                    and (has_revoke_audit or (consent_ts is not None and rev_ts > consent_ts))
                )
                state_detail = "REVOKED" if is_revoked_after_grant else "DENIED"
            pe_ch = (
                ((getattr(lead, "permission_evidence", None) or {}).get("channels") or {}).get(channel, {})
                if isinstance(getattr(lead, "permission_evidence", None), dict)
                else {}
            )
            data_consent_ch = (
                ((getattr(lead, "data", None) or {}).get("consent") or {}).get(channel, {})
                if isinstance(getattr(lead, "data", None), dict)
                and isinstance((getattr(lead, "data", None) or {}).get("consent"), dict)
                else {}
            )
            awaiting_perm = bool(not ev.granted and ev.status == "UNAVAILABLE_PENDING_REVIEW")
            enquiry_resp_ok = False
            enq_status = None
            enq_reason = None
            if channel == "email":
                enq_eval = evaluate_lead_consent(
                    db, lead, "email", lead_id=lead.id, message_purpose="ENQUIRY_RESPONSE"
                )
                enquiry_resp_ok = bool(enq_eval.allowed)
                if enquiry_resp_ok:
                    enq_status = enq_eval.status
                    enq_reason = enq_eval.reason
            elif channel == "whatsapp":
                from app.config import settings
                wa_tmpl = (getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1") or "aa_freshlead_welcome_v1").strip()
                enq_purpose = resolve_whatsapp_template_purpose(wa_tmpl)
                if enq_purpose != "MARKETING":
                    enq_eval = evaluate_lead_consent(
                        db, lead, "whatsapp", lead_id=lead.id, message_purpose=enq_purpose
                    )
                    enquiry_resp_ok = bool(enq_eval.allowed)
                    if enquiry_resp_ok:
                        enq_status = enq_eval.status
                        enq_reason = enq_eval.reason
            return {
                "channel": channel,
                "granted": bool(ev.granted),
                "enquiry_response_eligible": enquiry_resp_ok,
                "status": state_detail,
                "policy_status": ev.status,
                "awaiting_permission": awaiting_perm and not enquiry_resp_ok,
                "channel_state": (
                    "ELIGIBLE"
                    if ev.granted
                    else (
                        (enq_status or "ENQUIRY_RESPONSE_ELIGIBLE")
                        if enquiry_resp_ok
                        else ("AWAITING_PERMISSION" if awaiting_perm else state_detail)
                    )
                ),
                "reason": (
                    (ev.exclusion_reason or ev.status).lower()
                    if not ev.granted
                    else ("general_permission_granted" if ev.status == "GENERAL_PERMISSION_GRANTED" else "consent_granted")
                ),
                "welcome_eligibility_reason": enq_reason,
                "selection": (
                    (getattr(rec, "selection", None) if rec else None)
                    or pe_ch.get("selection")
                ),
                "permission_text": (
                    (getattr(rec, "permission_text", None) if rec else None)
                    or pe_ch.get("permission_text")
                ),
                "consent_source": ev.consent_source or pe_ch.get("source"),
                "consent_timestamp": ev.consent_timestamp or pe_ch.get("timestamp"),
                "permission_scope": (
                    (getattr(rec, "permission_scope", None) if rec else None)
                    or pe_ch.get("scope")
                    or (f"marketing_{channel}" if ev.granted or rec is not None else None)
                ),
                "revoked_at": revoked_at_iso or pe_ch.get("revoked_at"),
                "evidence_ref": ev.evidence_ref or pe_ch.get("evidence_ref"),
                "evidence_notes": (
                    data_consent_ch.get("evidence_notes")
                    if isinstance(data_consent_ch, dict)
                    else None
                ) or pe_ch.get("evidence_notes"),
                "classification": pe_ch.get("classification"),
                "recorded_by": rec.recorded_by if rec else None,
            }

        now_utc = datetime.now(tz=timezone.utc)
        active_token = (
            db.query(models.ConsentCaptureToken)
            .filter(
                models.ConsentCaptureToken.lead_id == lead.id,
                models.ConsentCaptureToken.consumed_at.is_(None),
                models.ConsentCaptureToken.revoked_at.is_(None),
                models.ConsentCaptureToken.expires_at > now_utc,
            )
            .order_by(models.ConsentCaptureToken.id.desc())
            .first()
        )
        return {
            "lead_id": lead.id,
            "source_normalized": getattr(lead, "source_normalized", None) or "UNKNOWN",
            "original_source": getattr(lead, "source", None),
            "fb_campaign_id": getattr(lead, "fb_campaign_id", None),
            "fb_ad_id": getattr(lead, "fb_ad_id", None),
            "fb_form_id": getattr(lead, "fb_form_id", None),
            "source_timestamp": _parse_optional_timestamp(getattr(lead, "source_timestamp", None)),
            "permission_evidence": getattr(lead, "permission_evidence", None),
            "opted_out": bool(getattr(lead, "opted_out", False)),
            "marketing_opted_out": bool(getattr(lead, "marketing_opted_out", False)),
            "email_opted_out": bool(getattr(lead, "email_opted_out", False)),
            "whatsapp_opted_out": bool(getattr(lead, "whatsapp_opted_out", False)),
            "email": _ch_info("email"),
            "whatsapp": _ch_info("whatsapp"),
            "capture_link_available": active_token is not None,
            "capture_link_expires_at": (
                _parse_optional_timestamp(active_token.expires_at) if active_token else None
            ),
        }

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

        from app.utils.comm_utils import (
            collect_nested_consent_entries,
            collect_payload_containers,
            get_channel_consent_field_keys,
            is_disallowed_consent_marker,
            is_generated_fallback_evidence_ref,
            resolve_campaign_provenance_source,
        )

        raw = payload if isinstance(payload, dict) else (lead.data if isinstance(getattr(lead, "data", None), dict) else {})
        named_containers, _ = collect_payload_containers(raw)
        containers = tuple(c for _, c in named_containers)
        recorded: Dict[str, Any] = {}

        def _first_val(*keys: str) -> Any:
            for c in containers:
                if not isinstance(c, dict):
                    continue
                for k in keys:
                    v = c.get(k)
                    if v is not None and (not isinstance(v, str) or v.strip() != ""):
                        return v
            return None

        # Honor explicit TeleCRM opt-out / DNC booleans (never infer consent from their absence)
        from app.utils.comm_utils import (
            DO_NOT_CONTACT_FIELD_ALIASES,
            _GENERAL_CHANNEL_TOKENS,
            collect_general_consent_entries,
            extract_field_data_general_consent,
            extract_telecrm_actions_authorization,
            get_general_consent_field_keys,
            is_email_only_permission_text,
            is_enquiry_only_scope,
        )
        explicit_global_optout = _parse_bool_consent(_first_val("opted_out", *DO_NOT_CONTACT_FIELD_ALIASES))
        explicit_mkt_optout = _parse_bool_consent(_first_val("marketing_opted_out"))
        actions_auth_sync = extract_telecrm_actions_authorization(raw)
        action_denied = actions_auth_sync and actions_auth_sync.get("classification") == "DENIED"
        action_scope = actions_auth_sync.get("scope") if action_denied else None
        if explicit_global_optout is True or action_scope == "all":
            if not lead.opted_out:
                cls.record_opt_out(
                    db, lead.id, opt_out_type="all",
                    reason="telecrm_opted_out_flag" if explicit_global_optout else "telecrm_activity_history_opt_out",
                )
            recorded["opted_out"] = True
        elif explicit_mkt_optout is True:
            if not lead.marketing_opted_out:
                cls.record_opt_out(db, lead.id, opt_out_type="marketing", reason="telecrm_marketing_opted_out_flag")
            recorded["marketing_opted_out"] = True

        for channel in ("email", "whatsapp"):
            channel_optout = _parse_bool_consent(_first_val(
                f"{channel}_opted_out", f"{channel}_opt_out", f"{channel}_unsubscribed",
            ))
            if (channel_optout is True or action_scope == channel) and not getattr(lead, f"{channel}_opted_out", False):
                cls.record_channel_unsubscribe(db, lead.id, channel, reason="telecrm_channel_opt_out")
                recorded[f"{channel}_opted_out"] = True

        consented_channels = _first_val("consented_channels")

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

            ch_nested_entries = collect_nested_consent_entries(named_containers, channel)
            ch_nested = ch_nested_entries[0][1] if ch_nested_entries else None
            keys = get_channel_consent_field_keys(channel)

            observed_values: list[Optional[bool]] = []
            src_raw: Any = None
            ts_raw: Any = None
            rev_raw: Any = None
            ev_raw: Any = None
            sel_raw_captured: Optional[str] = None
            perm_text_raw: Optional[str] = None
            scope_raw: Optional[str] = None
            recorded_by_val: str = "telecrm_intake"

            for _, entry_val in ch_nested_entries:
                if isinstance(entry_val, dict):
                    raw_val = entry_val.get(
                        "granted",
                        entry_val.get("opt_in", entry_val.get("selection", entry_val.get("status"))),
                    )
                    if raw_val is not None and (not isinstance(raw_val, str) or raw_val.strip() != ""):
                        observed_values.append(_parse_bool_consent(raw_val))
                    elif entry_val and not observed_values:
                        observed_values.append(None)
                    explicit_sel = entry_val.get("selection")
                    if sel_raw_captured is None:
                        if explicit_sel is not None and str(explicit_sel).strip() != "":
                            sel_raw_captured = str(explicit_sel).strip() if not isinstance(explicit_sel, bool) else ("true" if explicit_sel else "false")
                        elif raw_val is not None and (not isinstance(raw_val, str) or raw_val.strip() != ""):
                            sel_raw_captured = str(raw_val).strip() if not isinstance(raw_val, bool) else ("true" if raw_val else "false")
                    src_raw = src_raw or entry_val.get("source") or entry_val.get("consent_source")
                    if ts_raw is None or (isinstance(ts_raw, str) and not ts_raw.strip()):
                        ts_raw = entry_val.get("timestamp") or entry_val.get("at") or entry_val.get("consent_timestamp")
                    rev_raw = rev_raw or entry_val.get("revoked_at")
                    perm_text_raw = perm_text_raw or entry_val.get("permission_text") or entry_val.get("consent_text") or entry_val.get("disclaimer_text")
                    scope_raw = scope_raw or entry_val.get("scope") or entry_val.get("permission_scope")
                    if entry_val.get("recorded_by") and recorded_by_val == "telecrm_intake":
                        recorded_by_val = str(entry_val.get("recorded_by")).strip() or "telecrm_intake"
                    ev_raw = ev_raw or (
                        entry_val.get("evidence_reference")
                        or entry_val.get("evidence_ref")
                        or entry_val.get("proof_id")
                        or entry_val.get("consent_id")
                        or entry_val.get("form_submission_id")
                        or entry_val.get("proof_url")
                    )
                elif entry_val is not None:
                    observed_values.append(_parse_bool_consent(entry_val))
                    if sel_raw_captured is None:
                        sel_raw_captured = str(entry_val).strip() if not isinstance(entry_val, bool) else ("true" if entry_val else "false")

            for container in containers:
                if not isinstance(container, dict):
                    continue
                for key in keys:
                    if key in container and container[key] is not None:
                        v_raw = container[key]
                        if isinstance(v_raw, str) and not v_raw.strip():
                            continue
                        observed_values.append(_parse_bool_consent(v_raw))
                        if sel_raw_captured is None:
                            sel_raw_captured = str(v_raw).strip() if not isinstance(v_raw, bool) else ("true" if v_raw else "false")

            if not observed_values and isinstance(consented_channels, (list, tuple, set)):
                normalized_channels = {str(c).strip().lower() for c in consented_channels}
                if channel in normalized_channels:
                    observed_values.append(True)
                    sel_raw_captured = channel
                elif channel == "whatsapp" and (normalized_channels & _GENERAL_CHANNEL_TOKENS):
                    observed_values.append(True)
                    sel_raw_captured = ",".join(sorted(normalized_channels & _GENERAL_CHANNEL_TOKENS))
                    scope_raw = scope_raw or "general_communication"

            if not observed_values:
                from app.utils.comm_utils import extract_field_data_channel_consent
                fd_consent = extract_field_data_channel_consent(
                    raw,
                    channel,
                    raw_source=getattr(lead, "source", None),
                )
                if fd_consent is not None:
                    if fd_consent.get("conflict"):
                        observed_values.extend([True, False])
                    elif fd_consent.get("ambiguous"):
                        observed_values.append(None)
                    elif fd_consent.get("granted") is not None:
                        observed_values.append(bool(fd_consent.get("granted")))
                    sel_raw_captured = sel_raw_captured or fd_consent.get("raw_selection")
                    perm_text_raw = perm_text_raw or fd_consent.get("permission_text")
                    src_raw = src_raw or fd_consent.get("source")
                    ts_raw = ts_raw if (ts_raw is not None and str(ts_raw).strip() != "") else fd_consent.get("timestamp")
                    ev_raw = ev_raw or fd_consent.get("evidence_ref")

            # General business communication permission (Meta Business Messaging Policy:
            # does NOT require a WhatsApp-specific checkbox when permission is platform-agnostic)
            if not observed_values and channel == "whatsapp":
                gen_nested = collect_general_consent_entries(named_containers)
                for _, g_entry in gen_nested:
                    if isinstance(g_entry, dict):
                        g_txt = g_entry.get("permission_text") or g_entry.get("consent_text") or g_entry.get("disclaimer_text")
                        if is_email_only_permission_text(g_txt):
                            continue
                        g_raw = g_entry.get("granted", g_entry.get("opt_in", g_entry.get("selection", g_entry.get("status"))))
                        if g_raw is not None and (not isinstance(g_raw, str) or g_raw.strip() != ""):
                            observed_values.append(_parse_bool_consent(g_raw))
                            sel_raw_captured = sel_raw_captured or (str(g_raw).strip() if not isinstance(g_raw, bool) else ("true" if g_raw else "false"))
                        perm_text_raw = perm_text_raw or g_txt
                        src_raw = src_raw or g_entry.get("source") or g_entry.get("consent_source")
                        if ts_raw is None or (isinstance(ts_raw, str) and not ts_raw.strip()):
                            ts_raw = g_entry.get("timestamp") or g_entry.get("at") or g_entry.get("consent_timestamp")
                        rev_raw = rev_raw or g_entry.get("revoked_at")
                        ev_raw = ev_raw or g_entry.get("evidence_reference") or g_entry.get("evidence_ref") or g_entry.get("proof_id") or g_entry.get("consent_id")
                        scope_raw = scope_raw or g_entry.get("scope") or "general_communication"
                    elif g_entry is not None:
                        observed_values.append(_parse_bool_consent(g_entry))
                        sel_raw_captured = sel_raw_captured or (str(g_entry).strip() if not isinstance(g_entry, bool) else ("true" if g_entry else "false"))
                        scope_raw = scope_raw or "general_communication"

                gen_keys = get_general_consent_field_keys()
                g_text_fallback = perm_text_raw or _first_val(
                    "general_permission_text", "communication_permission_text", "permission_text", "consent_text", "disclaimer_text"
                )
                if not is_email_only_permission_text(g_text_fallback):
                    for container in containers:
                        if not isinstance(container, dict):
                            continue
                        for gkey in gen_keys:
                            if gkey in container and container[gkey] is not None:
                                gv = container[gkey]
                                if isinstance(gv, str) and not gv.strip():
                                    continue
                                observed_values.append(_parse_bool_consent(gv))
                                sel_raw_captured = sel_raw_captured or (str(gv).strip() if not isinstance(gv, bool) else ("true" if gv else "false"))
                                perm_text_raw = perm_text_raw or g_text_fallback
                                scope_raw = scope_raw or "general_communication"

                if not observed_values:
                    fd_gen = extract_field_data_general_consent(raw, raw_source=getattr(lead, "source", None))
                    if fd_gen is not None:
                        if fd_gen.get("conflict"):
                            observed_values.extend([True, False])
                        elif fd_gen.get("ambiguous"):
                            observed_values.append(None)
                        elif fd_gen.get("granted") is not None:
                            observed_values.append(bool(fd_gen.get("granted")))
                        sel_raw_captured = sel_raw_captured or fd_gen.get("raw_selection")
                        perm_text_raw = perm_text_raw or fd_gen.get("permission_text")
                        src_raw = src_raw or fd_gen.get("source")
                        ts_raw = ts_raw if (ts_raw is not None and str(ts_raw).strip() != "") else fd_gen.get("timestamp")
                        ev_raw = ev_raw or fd_gen.get("evidence_ref")
                        scope_raw = scope_raw or "general_communication"

                if not observed_values and actions_auth_sync and actions_auth_sync.get("classification") == "GENERAL_PERMISSION":
                    if actions_auth_sync.get("timestamp"):
                        observed_values.append(True)
                        sel_raw_captured = sel_raw_captured or "activity_history_permission"
                        perm_text_raw = perm_text_raw or actions_auth_sync.get("text")
                        src_raw = src_raw or actions_auth_sync.get("source")
                        ts_raw = ts_raw if (ts_raw is not None and str(ts_raw).strip() != "") else actions_auth_sync.get("timestamp")
                        ev_raw = ev_raw or actions_auth_sync.get("evidence_ref")
                        scope_raw = scope_raw or actions_auth_sync.get("scope") or "general_communication"
                        recorded_by_val = "telecrm_activity_history"

            if not observed_values:
                continue

            is_ambiguous = any(v is None for v in observed_values)
            has_true = True in observed_values
            has_false = False in observed_values
            is_conflicting = has_true and has_false

            ch_aliases = [channel] + (["wa"] if channel == "whatsapp" else [])

            if src_raw is None:
                src_raw = _first_val(*(f"{pfx}_consent_source" for pfx in ch_aliases))
                if src_raw is None or not str(src_raw).strip():
                    src_raw = _first_val("general_consent_source", "consent_source", "opt_in_source")
                if src_raw is None or not str(src_raw).strip():
                    src_raw = resolve_campaign_provenance_source(
                        getattr(lead, "source", None), raw, list(containers)
                    )
            src_val = str(src_raw).strip() if src_raw is not None and str(src_raw).strip() else None

            if ts_raw is None:
                ts_raw = _first_val(
                    *(f"{pfx}_consent_timestamp" for pfx in ch_aliases),
                    *(f"{pfx}_consent_at" for pfx in ch_aliases),
                )
                if ts_raw is None or str(ts_raw).strip() == "":
                    ts_raw = _first_val(
                        "general_consent_timestamp",
                        "general_consent_at",
                        "consent_timestamp",
                        "consent_at",
                        "opt_in_timestamp",
                        "consent_given_at",
                        "leadgen_created_time",
                        "form_submitted_at",
                        "source_timestamp",
                        "created_on",
                        "createdAt",
                        "created_at",
                        "submitted_at",
                    )
            ts_iso = _parse_optional_timestamp(ts_raw)

            if rev_raw is None:
                rev_raw = _first_val(*(f"{pfx}_revoked_at" for pfx in ch_aliases))
                if rev_raw is None or str(rev_raw).strip() == "":
                    rev_raw = _first_val("revoked_at")
            rev_iso = _parse_optional_timestamp(rev_raw)

            if ev_raw is None:
                ev_raw = _first_val(
                    *(f"{pfx}_consent_evidence_reference" for pfx in ch_aliases),
                    *(f"{pfx}_consent_evidence_ref" for pfx in ch_aliases),
                    *(f"{pfx}_consent_evidence" for pfx in ch_aliases),
                    *(f"{pfx}_evidence_reference" for pfx in ch_aliases),
                    *(f"{pfx}_evidence_ref" for pfx in ch_aliases),
                )
                if ev_raw is None or not str(ev_raw).strip():
                    ev_raw = _first_val(
                        "consent_evidence_reference",
                        "consent_evidence_ref",
                        "consent_evidence",
                        "evidence_reference",
                        "evidence_ref",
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
                        recorded_by=recorded_by_val,
                        revoked_at=rev_dt,
                        selection=sel_raw_captured,
                        permission_text=perm_text_raw,
                        permission_scope=scope_raw or f"marketing_{channel}",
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

            # Explicit affirmative grant — requires genuine source, valid non-future timestamp,
            # non-placeholder evidence_ref (if provided), and no active opt-out
            if not src_val or not ts_iso:
                continue
            if is_disallowed_consent_marker(src_val):
                continue
            if ev_val is not None and (
                is_disallowed_consent_marker(ev_val)
                or is_generated_fallback_evidence_ref(ev_val)
            ):
                continue
            if getattr(lead, "opted_out", False) or getattr(lead, "marketing_opted_out", False):
                continue

            ts_dt = datetime.fromisoformat(ts_iso)
            if ts_dt > datetime.now(tz=timezone.utc) + timedelta(minutes=5):
                continue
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
                recorded_by=recorded_by_val,
                selection=sel_raw_captured,
                permission_text=perm_text_raw,
                permission_scope=scope_raw or f"marketing_{channel}",
            )
            logger.info(
                f"CONSENT_EVIDENCE_RECEIVED | lead_id={lead.id} | channel={channel} | "
                f"granted=True | source={src_val} | evidence_ref={ev_val or 'none'} | "
                f"recorded_by={recorded_by_val} | consent_record_id={rec.id}"
            )
            recorded[channel] = rec.id

        return recorded

    @classmethod
    def get_campaign_level_whatsapp_authorizations(cls) -> list[Dict[str, Any]]:
        """
        Parse and strictly validate verified campaign/form-level communication authorizations
        from `settings.CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS`.

        Each entry MUST be an object containing:
          - At least one exact match key: `form_id`, `campaign_id`, `fb_campaign`,
            `ad_set_id`, `ad_set_name`, `fb_ad`, or `campaign_source`
          - `authorization_ref` (non-placeholder, non-fallback reference string)
          - `scope` (general business communication / marketing / whatsapp / enquiry_response;
            never email-only)
          - `authorized_at` (valid non-future ISO-8601 timestamp)
        Optional:
          - `business_name` (defaults to 'Analytics Avenue')
          - `authorized_by` (defaults to 'admin_config')
          - `source` (defaults to 'verified_campaign_authorization')
          - `permission_text` (factual wording from campaign/form disclosure)

        Scales dynamically to ALL eligible fresh leads from that campaign/form with zero
        per-lead configuration. Fails closed on malformed JSON, placeholders, future
        timestamps, email-only scopes, or conflicting duplicate match keys.
        """
        import json as _json
        from app.config import settings
        from app.utils.comm_utils import is_generated_fallback_evidence_ref

        raw_cfg = getattr(settings, "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS", "[]")
        if raw_cfg is None or (isinstance(raw_cfg, str) and not raw_cfg.strip()):
            return []

        if isinstance(raw_cfg, str):
            try:
                parsed = _json.loads(raw_cfg)
            except (_json.JSONDecodeError, TypeError) as err:
                logger.error(f"CAMPAIGN_AUTH_CONFIG_INVALID | error={err}")
                return []
        elif isinstance(raw_cfg, (list, tuple)):
            parsed = list(raw_cfg)
        else:
            logger.error(f"CAMPAIGN_AUTH_CONFIG_INVALID | type={type(raw_cfg).__name__}")
            return []

        if not isinstance(parsed, list):
            logger.error("CAMPAIGN_AUTH_CONFIG_INVALID | expected_json_array")
            return []

        key_aliases = {
            "form_id": "form_id",
            "fb_form_id": "form_id",
            "facebook_form_id": "form_id",
            "meta_form_id": "form_id",
            "leadgen_form_id": "form_id",
            "campaign_id": "campaign_id",
            "fb_campaign_id": "campaign_id",
            "facebook_campaign_id": "campaign_id",
            "meta_campaign_id": "campaign_id",
            "utm_campaign_id": "campaign_id",
            "ad_campaign_id": "campaign_id",
            "fb_campaign": "fb_campaign",
            "campaign_name": "fb_campaign",
            "ad_set_id": "ad_set_id",
            "adset_id": "ad_set_id",
            "ad_set_name": "ad_set_name",
            "adset_name": "ad_set_name",
            "fb_ad": "fb_ad",
            "fb_ad_id": "fb_ad",
            "facebook_ad_id": "fb_ad",
            "ad_id": "fb_ad",
            "campaign_source": "campaign_source",
        }
        allowed_scope_tokens = (
            "whatsapp", "general", "communication", "marketing", "all",
            "enquiry", "inquiry", "acknowledgement", "welcome",
        )
        by_rule: Dict[tuple[tuple[str, str], ...], Dict[str, Any]] = {}
        conflicts: set[tuple[tuple[str, str], ...]] = set()
        now_utc = datetime.now(tz=timezone.utc)

        for idx, item in enumerate(parsed):
            if not isinstance(item, dict):
                continue

            canonical_match_map: Dict[str, str] = {}
            alias_conflict = False
            for raw_key, canonical_key in key_aliases.items():
                val = item.get(raw_key)
                if val is None or not str(val).strip() or cls._is_placeholder_value(str(val)):
                    continue
                norm_val = str(val).strip().lower()
                if canonical_key in canonical_match_map and canonical_match_map[canonical_key] != norm_val:
                    alias_conflict = True
                    logger.warning(
                        f"CAMPAIGN_AUTH_REJECTED | index={idx} | key={canonical_key} | "
                        f"reason=conflicting_alias_values"
                    )
                    break
                canonical_match_map[canonical_key] = norm_val
            if alias_conflict:
                continue
            match_pairs: list[tuple[str, str]] = sorted(canonical_match_map.items())
            if not match_pairs:
                logger.warning(f"CAMPAIGN_AUTH_REJECTED | index={idx} | reason=missing_campaign_match_key")
                continue

            auth_ref = str(
                item.get("authorization_ref")
                or item.get("evidence_ref")
                or item.get("evidence_reference")
                or ""
            ).strip()
            if cls._is_placeholder_value(auth_ref) or is_generated_fallback_evidence_ref(auth_ref):
                logger.warning(f"CAMPAIGN_AUTH_REJECTED | index={idx} | reason=invalid_authorization_ref")
                continue

            scope = str(item.get("scope") or "").strip()
            scope_low = scope.lower()
            if cls._is_placeholder_value(scope):
                logger.warning(f"CAMPAIGN_AUTH_REJECTED | index={idx} | reason=missing_scope")
                continue
            if ("email" in scope_low or "e-mail" in scope_low) and not any(
                t in scope_low for t in ("whatsapp", "general", "communication", "all", "wa")
            ):
                logger.warning(f"CAMPAIGN_AUTH_REJECTED | index={idx} | reason=email_only_scope:{scope}")
                continue
            if not any(t in scope_low for t in allowed_scope_tokens) and not re.search(r"\bwa\b|wa_", scope_low):
                logger.warning(f"CAMPAIGN_AUTH_REJECTED | index={idx} | reason=invalid_scope:{scope}")
                continue

            ts_raw = item.get("authorized_at") or item.get("consent_timestamp") or item.get("timestamp")
            ts_iso = _parse_optional_timestamp(ts_raw)
            if not ts_iso:
                logger.warning(f"CAMPAIGN_AUTH_REJECTED | index={idx} | reason=invalid_authorized_at")
                continue
            ts_dt = datetime.fromisoformat(ts_iso)
            if ts_dt > now_utc + timedelta(minutes=5):
                logger.warning(f"CAMPAIGN_AUTH_REJECTED | index={idx} | reason=future_authorized_at")
                continue

            raw_src = item.get("source")
            src = str(raw_src).strip() if raw_src is not None and str(raw_src).strip() else "verified_campaign_authorization"
            if cls._is_placeholder_value(src):
                logger.warning(f"CAMPAIGN_AUTH_REJECTED | index={idx} | reason=invalid_source")
                continue

            raw_by = item.get("authorized_by")
            auth_by = str(raw_by).strip() if raw_by is not None and str(raw_by).strip() else "admin_config"
            if cls._is_placeholder_value(auth_by):
                logger.warning(f"CAMPAIGN_AUTH_REJECTED | index={idx} | reason=invalid_authorized_by")
                continue

            biz_name = str(item.get("business_name") or "Analytics Avenue").strip() or "Analytics Avenue"
            raw_text = item.get("permission_text")
            perm_text = (
                str(raw_text).strip()
                if raw_text is not None and str(raw_text).strip()
                else f"Verified campaign-level communication authorization for {biz_name} ({auth_ref})."
            )

            rule_key = tuple(match_pairs)
            entry = {
                "match_pairs": rule_key,
                "authorization_ref": auth_ref,
                "scope": scope,
                "authorized_at": ts_dt,
                "authorized_at_iso": ts_iso,
                "authorized_by": auth_by,
                "source": src,
                "business_name": biz_name,
                "permission_text": perm_text,
            }
            if rule_key in by_rule:
                prev = by_rule[rule_key]
                if (
                    prev["authorization_ref"] != auth_ref
                    or prev["scope"] != scope
                    or prev["authorized_at_iso"] != ts_iso
                ):
                    conflicts.add(rule_key)
                    logger.warning(f"CAMPAIGN_AUTH_REJECTED | match={rule_key} | reason=conflicting_duplicate_entries")
            else:
                by_rule[rule_key] = entry

        for rk in conflicts:
            by_rule.pop(rk, None)

        return list(by_rule.values())

    @classmethod
    def match_campaign_level_whatsapp_authorization(
        cls,
        lead: Optional[models.Lead],
    ) -> Optional[Dict[str, Any]]:
        """
        Match a lead strictly by exact normalized form_id, campaign_id, or campaign_source
        against verified campaign-level authorizations. Never uses wildcards or substrings.
        """
        if not lead:
            return None
        entries = cls.get_campaign_level_whatsapp_authorizations()
        if not entries:
            return None

        raw_data = getattr(lead, "data", None)
        from app.utils.comm_utils import collect_payload_containers
        named_containers, _ = collect_payload_containers(raw_data if isinstance(raw_data, dict) else {})
        containers = [c for _, c in named_containers]

        def _collect_vals(col_val: Any, *keys: str) -> set[str]:
            out: set[str] = set()
            if col_val is not None and str(col_val).strip():
                out.add(str(col_val).strip().lower())
            for c in containers:
                for k in keys:
                    v = c.get(k)
                    if v is not None and str(v).strip():
                        out.add(str(v).strip().lower())
            return out

        lead_form_ids = _collect_vals(
            getattr(lead, "fb_form_id", None),
            "fb_form_id", "facebook_form_id", "meta_form_id", "leadgen_form_id", "form_id",
        )
        lead_campaign_ids = _collect_vals(
            getattr(lead, "fb_campaign_id", None),
            "fb_campaign_id", "facebook_campaign_id", "meta_campaign_id",
            "campaign_id", "fb_campaign", "utm_campaign_id", "ad_campaign_id",
        )
        lead_fb_campaigns = _collect_vals(
            getattr(lead, "fb_campaign_id", None),
            "fb_campaign", "fb_campaign_id", "facebook_campaign_id", "campaign_name",
        )
        lead_ad_set_ids = _collect_vals(
            None,
            "ad_set_id", "adset_id",
        )
        lead_ad_set_names = _collect_vals(
            None,
            "ad_set_name", "adset_name",
        )
        lead_fb_ads = _collect_vals(
            getattr(lead, "fb_ad_id", None),
            "fb_ad", "fb_ad_id", "facebook_ad_id", "ad_id",
        )
        lead_sources = _collect_vals(
            getattr(lead, "source", None),
            "source", "lead_source", "leadSource", "campaign", "utm_campaign", "utm_source",
        )
        norm_src = getattr(lead, "source_normalized", None)
        if norm_src and str(norm_src).strip().lower() not in ("", "unknown", "other"):
            lead_sources.add(str(norm_src).strip().lower())

        lead_map = {
            "form_id": lead_form_ids,
            "campaign_id": lead_campaign_ids,
            "fb_campaign": lead_fb_campaigns,
            "ad_set_id": lead_ad_set_ids,
            "ad_set_name": lead_ad_set_names,
            "fb_ad": lead_fb_ads,
            "campaign_source": lead_sources,
        }
        # Require ALL criteria within a single entry to match (AND semantics);
        # separate entries in the array act as OR alternatives, preferring most-specific rules first.
        for entry in sorted(entries, key=lambda e: len(e["match_pairs"]), reverse=True):
            if all(expected_val in lead_map.get(k, set()) for k, expected_val in entry["match_pairs"]):
                first_k, first_v = entry["match_pairs"][0]
                return {
                    **entry,
                    "matched_key": first_k,
                    "matched_value": first_v,
                    "matched_criteria": dict(entry["match_pairs"]),
                }
        return None

    @classmethod
    def sync_verified_campaign_authorization(
        cls,
        db: Session,
        lead: Optional[models.Lead],
        *,
        request_id: Optional[str] = None,
    ) -> Optional[models.LeadConsentRecord]:
        """
        Persist a genuine LeadConsentRecord when a fresh, non-historical, non-opted-out lead
        belongs to a verified campaign/form authorization in CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS.

        Preserves ALL opt-outs, revocations, denials, conflicts, historical imports, and
        existing LeadConsentRecord entries. Never modifies email consent.
        """
        if not lead or not getattr(lead, "id", None):
            return None
        if getattr(lead, "historical_import", False):
            return None
        if getattr(lead, "deleted", False) or getattr(lead, "is_duplicate", False):
            return None

        entry = cls.match_campaign_level_whatsapp_authorization(lead)
        if entry is None:
            return None

        from app.utils.comm_utils import format_e164_phone, mask_phone, validate_phone_number
        req_prefix = f"[{request_id}] " if request_id else ""
        if (
            getattr(lead, "opted_out", False)
            or getattr(lead, "marketing_opted_out", False)
            or getattr(lead, "whatsapp_opted_out", False)
        ):
            return None

        existing_rec = (
            db.query(models.LeadConsentRecord)
            .filter(
                models.LeadConsentRecord.lead_id == lead.id,
                models.LeadConsentRecord.channel == "whatsapp",
            )
            .order_by(models.LeadConsentRecord.id.desc())
            .first()
        )
        if existing_rec is not None:
            return None

        auth_dt: datetime = entry["authorized_at"]
        is_valid_ph, clean_digits, _ = validate_phone_number(getattr(lead, "phone", None))
        if is_valid_ph:
            phone_e164 = format_e164_phone(clean_digits)
            phone_variants = {clean_digits, phone_e164}
            if len(clean_digits) == 12 and clean_digits.startswith("91"):
                phone_variants.add(clean_digits[2:])
                phone_variants.add(f"0{clean_digits[2:]}")
            sibling_leads = (
                db.query(models.Lead)
                .filter(models.Lead.id != lead.id, models.Lead.phone.in_(list(phone_variants)))
                .all()
            )
            for sib in sibling_leads:
                if getattr(sib, "deleted", False):
                    continue
                if format_e164_phone(getattr(sib, "phone", None)) != phone_e164:
                    continue
                if (
                    getattr(sib, "opted_out", False)
                    or getattr(sib, "marketing_opted_out", False)
                    or getattr(sib, "whatsapp_opted_out", False)
                ):
                    return None
                sib_rec = (
                    db.query(models.LeadConsentRecord)
                    .filter(
                        models.LeadConsentRecord.lead_id == sib.id,
                        models.LeadConsentRecord.channel == "whatsapp",
                    )
                    .order_by(models.LeadConsentRecord.id.desc())
                    .first()
                )
                if sib_rec is not None and (sib_rec.revoked_at is not None or not sib_rec.consent_granted):
                    sib_ref = sib_rec.revoked_at or sib_rec.consent_timestamp
                    if sib_ref is None:
                        return None
                    if sib_ref.tzinfo is None:
                        sib_ref = sib_ref.replace(tzinfo=timezone.utc)
                    if sib_ref >= auth_dt:
                        return None
        else:
            phone_e164 = None

        curr_eval = HistoricalTeleCRMCampaignService.evaluate_channel_consent(
            db, lead, "whatsapp", require_provenance=True
        )
        if (
            curr_eval.status != "UNAVAILABLE_PENDING_REVIEW"
            or str(curr_eval.exclusion_reason or "").upper() not in ("", "CONSENT_EVIDENCE_UNAVAILABLE_PENDING_REVIEW")
        ):
            return None

        rec = HistoricalTeleCRMCampaignService.record_consent(
            db=db,
            lead_id=lead.id,
            channel="whatsapp",
            consent_granted=True,
            consent_source=entry["source"],
            consent_timestamp=auth_dt,
            evidence_reference=entry["authorization_ref"],
            recorded_by=entry["authorized_by"],
            selection="verified_campaign_authorization",
            permission_text=entry["permission_text"],
            permission_scope=entry["scope"],
        )

        pe = dict(lead.permission_evidence) if isinstance(getattr(lead, "permission_evidence", None), dict) else {}
        pe_channels = dict(pe.get("channels")) if isinstance(pe.get("channels"), dict) else {}
        pe_channels["whatsapp"] = {
            "selection": "verified_campaign_authorization",
            "permission_text": entry["permission_text"],
            "source": entry["source"],
            "timestamp": entry["authorized_at_iso"],
            "revoked_at": None,
            "scope": entry["scope"],
            "evidence_ref": entry["authorization_ref"],
            "recorded_by": entry["authorized_by"],
            "classification": "CAMPAIGN_PERMISSION_GRANTED",
        }
        pe["channels"] = pe_channels
        lead.permission_evidence = pe

        db.add(
            models.AuditLog(
                event_type="CAMPAIGN_LEVEL_AUTHORIZATION_MATCHED",
                lead_id=lead.id,
                phone=phone_e164,
                details={
                    "channel": "whatsapp",
                    "matched_key": entry["matched_key"],
                    "matched_value": entry["matched_value"],
                    "scope": entry["scope"],
                    "authorization_ref": entry["authorization_ref"],
                    "authorized_at": entry["authorized_at_iso"],
                    "source": entry["source"],
                    "consent_record_id": rec.id,
                },
                severity="info",
            )
        )
        db.commit()
        db.refresh(lead)
        logger.info(
            f"{req_prefix}CAMPAIGN_LEVEL_AUTHORIZATION_GRANTED | lead_id={lead.id} | "
            f"phone={mask_phone(phone_e164) if phone_e164 else 'none'} | "
            f"match={entry['matched_key']}:{entry['matched_value']} | "
            f"auth_ref={entry['authorization_ref']} | scope={entry['scope']} | consent_record_id={rec.id}"
        )
        return rec

    @classmethod
    def evaluate_enquiry_response_whatsapp_authorization(
        cls,
        db: Optional[Session],
        lead: Optional[models.Lead],
    ) -> Optional[Dict[str, Any]]:
        """
        Evaluate whether a fresh lead has genuine ONE-TIME welcome acknowledgement
        authorization on WhatsApp (NEVER grants recurring promotional marketing!):
          1. Existing customer-initiated WhatsApp conversation (`last_customer_message_at`
             or inbound `Conversation` row)
          2. Documented enquiry-response authorization fields in TeleCRM payload
             (e.g. `enquiry_response_consent`, `callback_requested`, `requested_details`,
              `contact_preference`/`preferred_channel` = whatsapp/any/chat)
          3. Documented enquiry-response request in TeleCRM `actions` / activity history
          4. Verified campaign-level authorization with enquiry-response scope

        Returns None for bare phone numbers lacking any factual authorization evidence.
        """
        if not lead or getattr(lead, "historical_import", False):
            return None

        # 1. Existing customer-initiated WhatsApp conversation
        last_cust = getattr(lead, "last_customer_message_at", None)
        if last_cust is not None:
            return {
                "status": "CUSTOMER_INITIATED_WHATSAPP",
                "reason": "customer_initiated_whatsapp_conversation",
                "consent_source": "inbound_whatsapp_conversation",
                "consent_timestamp": _parse_optional_timestamp(last_cust),
                "evidence_ref": "inbound_customer_message",
            }
        if db is not None and getattr(lead, "id", None) is not None:
            inbound_conv = (
                db.query(models.Conversation)
                .filter(
                    models.Conversation.lead_id == lead.id,
                    models.Conversation.direction.in_(["incoming", "inbound"]),
                )
                .order_by(models.Conversation.id.desc())
                .first()
            )
            if isinstance(inbound_conv, models.Conversation):
                return {
                    "status": "CUSTOMER_INITIATED_WHATSAPP",
                    "reason": "customer_initiated_whatsapp_conversation",
                    "consent_source": "inbound_whatsapp_conversation",
                    "consent_timestamp": _parse_optional_timestamp(getattr(inbound_conv, "timestamp", None))
                    or _parse_optional_timestamp(getattr(lead, "created_at", None)),
                    "evidence_ref": f"conversation:{inbound_conv.id}",
                }

        from app.utils.comm_utils import (
            ENQUIRY_RESPONSE_FIELD_ALIASES,
            collect_payload_containers,
            extract_telecrm_actions_authorization,
            resolve_campaign_provenance_source,
        )
        raw_data = lead.data if isinstance(getattr(lead, "data", None), dict) else {}
        named_containers, _ = collect_payload_containers(raw_data)
        plain_containers = [c for _, c in named_containers]

        def _first_non_empty(*keys: str) -> Any:
            for c in plain_containers:
                for k in keys:
                    v = c.get(k)
                    if v is not None and (not isinstance(v, str) or v.strip() != ""):
                        return v
            return None

        # 2. Explicit enquiry-response authorization fields / contact preference
        ts_fallback = _parse_optional_timestamp(
            _first_non_empty(
                "consent_timestamp", "consent_at", "leadgen_created_time",
                "form_submitted_at", "source_timestamp", "created_on", "createdAt", "created_at",
            )
            or getattr(lead, "source_timestamp", None)
            or getattr(lead, "first_seen_at", None)
            or getattr(lead, "created_at", None)
        )
        src_fallback = (
            resolve_campaign_provenance_source(getattr(lead, "source", None), raw_data, plain_containers)
            or (f"telecrm_enquiry:{lead.lead_id}" if getattr(lead, "lead_id", None) else "telecrm_enquiry")
        )

        # Contact preference explicitly indicating WhatsApp or any messaging channel
        pref_val = _first_non_empty("contact_preference", "preferred_channel", "preferred_contact_method")
        if pref_val is not None and isinstance(pref_val, str):
            pref_low = pref_val.strip().lower()
            if pref_low in ("whatsapp", "wa", "whatsapp_and_email", "email_and_whatsapp", "any", "all"):
                if ts_fallback:
                    return {
                        "status": "ENQUIRY_RESPONSE_AUTHORIZED",
                        "reason": "preferred_channel_authorized",
                        "consent_source": src_fallback,
                        "consent_timestamp": ts_fallback,
                        "evidence_ref": f"preferred_channel:{pref_low}",
                    }

        for c in plain_containers:
            for ekey in ENQUIRY_RESPONSE_FIELD_ALIASES:
                if ekey in c and c[ekey] is not None:
                    if _parse_bool_consent(c[ekey]) is True and ts_fallback:
                        return {
                            "status": "ENQUIRY_RESPONSE_AUTHORIZED",
                            "reason": "documented_enquiry_response_authorization",
                            "consent_source": src_fallback,
                            "consent_timestamp": ts_fallback,
                            "evidence_ref": f"telecrm_field:{ekey}",
                        }

        # 3. Documented enquiry-response request in TeleCRM actions / activity history
        act_auth = extract_telecrm_actions_authorization(raw_data)
        if act_auth and act_auth.get("classification") == "ENQUIRY_RESPONSE" and act_auth.get("timestamp"):
            return {
                "status": "ENQUIRY_RESPONSE_AUTHORIZED",
                "reason": "telecrm_activity_enquiry_request",
                "consent_source": act_auth.get("source") or "telecrm_activity_history",
                "consent_timestamp": act_auth.get("timestamp"),
                "evidence_ref": act_auth.get("evidence_ref"),
            }

        # 4. Verified campaign-level authorization with enquiry-response-only scope
        camp_match = cls.match_campaign_level_whatsapp_authorization(lead)
        if camp_match is not None:
            return {
                "status": "CAMPAIGN_PERMISSION_GRANTED",
                "reason": "verified_campaign_level_permission",
                "consent_source": camp_match["source"],
                "consent_timestamp": camp_match["authorized_at_iso"],
                "evidence_ref": camp_match["authorization_ref"],
            }

        return None

    @classmethod
    def get_preauthorized_whatsapp_test_contacts(cls) -> list[Dict[str, Any]]:
        """
        Parse and strictly validate explicitly registered pre-authorized WhatsApp test
        contacts from `settings.PREAUTHORIZED_WHATSAPP_TEST_CONTACTS`.

        Each entry MUST be an object containing genuine provenance fields:
          - phone (validated & normalized to E.164 via format_e164_phone)
          - authorization_ref (non-placeholder, non-fallback reference string)
          - scope (non-placeholder scope referencing 'whatsapp'/'wa', never email-only)
          - authorized_at (valid non-future ISO-8601 timestamp)
        Optional:
          - authorized_by (defaults to 'admin_config')
          - source (defaults to 'admin_preauthorized_test_contact')
          - permission_text (factual description referencing authorization_ref)

        Fails closed: invalid JSON, bare phone strings lacking provenance, placeholder
        markers, future timestamps, cross-channel scopes, and conflicting duplicate
        E.164 entries are rejected.
        """
        import json as _json
        from app.config import settings
        from app.utils.comm_utils import (
            format_e164_phone,
            is_generated_fallback_evidence_ref,
            mask_phone,
            validate_phone_number,
        )

        raw_cfg = getattr(settings, "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS", "[]")
        if raw_cfg is None or (isinstance(raw_cfg, str) and not raw_cfg.strip()):
            return []

        if isinstance(raw_cfg, str):
            try:
                parsed = _json.loads(raw_cfg)
            except (_json.JSONDecodeError, TypeError) as err:
                logger.error(f"PREAUTH_TEST_CONTACT_CONFIG_INVALID | error={err}")
                return []
        elif isinstance(raw_cfg, (list, tuple)):
            parsed = list(raw_cfg)
        else:
            logger.error(
                f"PREAUTH_TEST_CONTACT_CONFIG_INVALID | type={type(raw_cfg).__name__}"
            )
            return []

        if not isinstance(parsed, list):
            logger.error("PREAUTH_TEST_CONTACT_CONFIG_INVALID | expected_json_array")
            return []

        by_e164: Dict[str, Dict[str, Any]] = {}
        conflicting_phones: set[str] = set()
        now_utc = datetime.now(tz=timezone.utc)

        for idx, item in enumerate(parsed):
            if not isinstance(item, dict):
                logger.warning(
                    f"PREAUTH_TEST_CONTACT_REJECTED | index={idx} | "
                    "reason=missing_authorization_ref_or_timestamp"
                )
                continue

            raw_phone = item.get("phone")
            is_valid, clean_digits, phone_err = validate_phone_number(
                str(raw_phone) if raw_phone is not None else ""
            )
            if not is_valid:
                logger.warning(
                    f"PREAUTH_TEST_CONTACT_REJECTED | index={idx} | "
                    f"reason=invalid_phone:{phone_err}"
                )
                continue
            phone_e164 = format_e164_phone(clean_digits)

            auth_ref = str(
                item.get("authorization_ref")
                or item.get("evidence_ref")
                or item.get("evidence_reference")
                or item.get("reference")
                or ""
            ).strip()
            if cls._is_placeholder_value(auth_ref) or is_generated_fallback_evidence_ref(auth_ref):
                logger.warning(
                    f"PREAUTH_TEST_CONTACT_REJECTED | index={idx} | phone={mask_phone(phone_e164)} | "
                    "reason=invalid_or_missing_authorization_ref"
                )
                continue

            scope = str(item.get("scope") or "").strip()
            scope_low = scope.lower()
            if cls._is_placeholder_value(scope):
                logger.warning(
                    f"PREAUTH_TEST_CONTACT_REJECTED | index={idx} | phone={mask_phone(phone_e164)} | "
                    "reason=missing_scope"
                )
                continue
            if ("email" in scope_low or "e-mail" in scope_low) and ("whatsapp" not in scope_low and "wa" not in scope_low):
                logger.warning(
                    f"PREAUTH_TEST_CONTACT_REJECTED | index={idx} | phone={mask_phone(phone_e164)} | "
                    f"reason=cross_channel_scope:{scope}"
                )
                continue
            if "whatsapp" not in scope_low and not re.search(r"\bwa\b|wa_", scope_low):
                logger.warning(
                    f"PREAUTH_TEST_CONTACT_REJECTED | index={idx} | phone={mask_phone(phone_e164)} | "
                    f"reason=scope_must_reference_whatsapp:{scope}"
                )
                continue

            ts_raw = (
                item.get("authorized_at")
                or item.get("consent_timestamp")
                or item.get("timestamp")
            )
            ts_iso = _parse_optional_timestamp(ts_raw)
            if not ts_iso:
                logger.warning(
                    f"PREAUTH_TEST_CONTACT_REJECTED | index={idx} | phone={mask_phone(phone_e164)} | "
                    "reason=invalid_or_missing_authorized_at"
                )
                continue
            ts_dt = datetime.fromisoformat(ts_iso)
            if ts_dt > now_utc + timedelta(minutes=5):
                logger.warning(
                    f"PREAUTH_TEST_CONTACT_REJECTED | index={idx} | phone={mask_phone(phone_e164)} | "
                    "reason=future_authorized_at"
                )
                continue

            raw_src = item.get("source")
            src = str(raw_src).strip() if raw_src is not None and str(raw_src).strip() else "admin_preauthorized_test_contact"
            if cls._is_placeholder_value(src):
                logger.warning(
                    f"PREAUTH_TEST_CONTACT_REJECTED | index={idx} | phone={mask_phone(phone_e164)} | "
                    "reason=invalid_source"
                )
                continue

            raw_by = item.get("authorized_by")
            auth_by = str(raw_by).strip() if raw_by is not None and str(raw_by).strip() else "admin_config"
            if cls._is_placeholder_value(auth_by):
                logger.warning(
                    f"PREAUTH_TEST_CONTACT_REJECTED | index={idx} | phone={mask_phone(phone_e164)} | "
                    "reason=invalid_authorized_by"
                )
                continue

            raw_text = item.get("permission_text")
            perm_text = (
                str(raw_text).strip()
                if raw_text is not None and str(raw_text).strip()
                else f"Explicitly pre-authorized WhatsApp test contact ({auth_ref})."
            )

            entry = {
                "phone_e164": phone_e164,
                "phone_digits": clean_digits,
                "authorization_ref": auth_ref,
                "scope": scope,
                "authorized_at": ts_dt,
                "authorized_at_iso": ts_iso,
                "authorized_by": auth_by,
                "source": src,
                "permission_text": perm_text,
            }

            if phone_e164 in by_e164:
                prev = by_e164[phone_e164]
                if (
                    prev["authorization_ref"] != auth_ref
                    or prev["scope"] != scope
                    or prev["authorized_at_iso"] != ts_iso
                ):
                    conflicting_phones.add(phone_e164)
                    logger.warning(
                        f"PREAUTH_TEST_CONTACT_REJECTED | phone={mask_phone(phone_e164)} | "
                        "reason=conflicting_duplicate_entries"
                    )
                continue

            by_e164[phone_e164] = entry

        for conflict_phone in conflicting_phones:
            by_e164.pop(conflict_phone, None)

        return list(by_e164.values())

    @classmethod
    def match_preauthorized_whatsapp_test_contact(
        cls,
        phone: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """
        Match a phone number strictly by normalized E.164 format against validated
        pre-authorized WhatsApp test contacts. Never matches substrings or wildcards.
        """
        if not phone:
            return None
        from app.utils.comm_utils import format_e164_phone, validate_phone_number

        is_valid, clean_digits, _ = validate_phone_number(phone)
        if not is_valid:
            return None
        target_e164 = format_e164_phone(clean_digits)
        for entry in cls.get_preauthorized_whatsapp_test_contacts():
            if entry["phone_e164"] == target_e164:
                return entry
        return None

    @classmethod
    def sync_preauthorized_whatsapp_test_contact(
        cls,
        db: Session,
        lead: Optional[models.Lead],
        *,
        request_id: Optional[str] = None,
    ) -> Optional[models.LeadConsentRecord]:
        """
        Automatically persist a genuine WhatsApp LeadConsentRecord ONLY when a fresh,
        non-historical, non-opted-out lead matches an explicitly pre-authorized test
        contact by exact normalized E.164 phone number.

        Safety invariants:
          - Never touches email consent (WhatsApp only).
          - Never overrides lead opt-outs, marketing opt-outs, or WhatsApp opt-outs.
          - Never overrides existing LeadConsentRecord grants, denials, or revocations.
          - Preserves opt-outs and post-authorization revocations from other leads with
            the same normalized E.164 phone number.
          - Never overrides explicit denials, revocations, or conflicts in lead payload.
          - Never fabricates authorization references, scopes, or timestamps.
          - Strictly idempotent on repeated calls.
        """
        if not lead or not getattr(lead, "id", None):
            return None
        if getattr(lead, "historical_import", False):
            return None
        if getattr(lead, "deleted", False) or getattr(lead, "is_duplicate", False):
            return None

        entry = cls.match_preauthorized_whatsapp_test_contact(getattr(lead, "phone", None))
        if entry is None:
            return None

        from app.utils.comm_utils import format_e164_phone, mask_phone
        req_prefix = f"[{request_id}] " if request_id else ""
        phone_e164 = entry["phone_e164"]
        clean_digits = entry["phone_digits"]
        auth_dt: datetime = entry["authorized_at"]

        # 1. Preserve opt-outs on the target lead itself
        if (
            getattr(lead, "opted_out", False)
            or getattr(lead, "marketing_opted_out", False)
            or getattr(lead, "whatsapp_opted_out", False)
        ):
            logger.info(
                f"{req_prefix}PREAUTH_TEST_CONTACT_BLOCKED_OPT_OUT | lead_id={lead.id} | "
                f"phone={mask_phone(phone_e164)} | reason=lead_opted_out"
            )
            return None

        # 2. Never overwrite any existing WhatsApp LeadConsentRecord (grant, denial, or revocation)
        existing_rec = (
            db.query(models.LeadConsentRecord)
            .filter(
                models.LeadConsentRecord.lead_id == lead.id,
                models.LeadConsentRecord.channel == "whatsapp",
            )
            .order_by(models.LeadConsentRecord.id.desc())
            .first()
        )
        if existing_rec is not None:
            if existing_rec.revoked_at is not None or not existing_rec.consent_granted:
                logger.info(
                    f"{req_prefix}PREAUTH_TEST_CONTACT_BLOCKED_REVOKED | lead_id={lead.id} | "
                    f"phone={mask_phone(phone_e164)} | reason=existing_consent_revoked_or_denied"
                )
            return None

        # 3. Preserve opt-outs and post-authorization revocations on other leads with same E.164 phone
        phone_variants = {clean_digits, phone_e164}
        if len(clean_digits) == 12 and clean_digits.startswith("91"):
            phone_variants.add(clean_digits[2:])
            phone_variants.add(f"0{clean_digits[2:]}")
        sibling_leads = (
            db.query(models.Lead)
            .filter(
                models.Lead.id != lead.id,
                models.Lead.phone.in_(list(phone_variants)),
            )
            .all()
        )
        for sib in sibling_leads:
            if getattr(sib, "deleted", False):
                continue
            if format_e164_phone(getattr(sib, "phone", None)) != phone_e164:
                continue
            if (
                getattr(sib, "opted_out", False)
                or getattr(sib, "marketing_opted_out", False)
                or getattr(sib, "whatsapp_opted_out", False)
            ):
                logger.info(
                    f"{req_prefix}PREAUTH_TEST_CONTACT_BLOCKED_OPT_OUT | lead_id={lead.id} | "
                    f"sibling_lead_id={sib.id} | phone={mask_phone(phone_e164)} | "
                    "reason=contact_opted_out_on_existing_lead"
                )
                return None
            sib_rec = (
                db.query(models.LeadConsentRecord)
                .filter(
                    models.LeadConsentRecord.lead_id == sib.id,
                    models.LeadConsentRecord.channel == "whatsapp",
                )
                .order_by(models.LeadConsentRecord.id.desc())
                .first()
            )
            if sib_rec is not None and (sib_rec.revoked_at is not None or not sib_rec.consent_granted):
                sib_ref = sib_rec.revoked_at or sib_rec.consent_timestamp
                if sib_ref is None:
                    logger.info(
                        f"{req_prefix}PREAUTH_TEST_CONTACT_BLOCKED_REVOKED | lead_id={lead.id} | "
                        f"sibling_lead_id={sib.id} | phone={mask_phone(phone_e164)} | "
                        "reason=contact_revoked_without_timestamp"
                    )
                    return None
                if sib_ref.tzinfo is None:
                    sib_ref = sib_ref.replace(tzinfo=timezone.utc)
                if sib_ref >= auth_dt:
                    logger.info(
                        f"{req_prefix}PREAUTH_TEST_CONTACT_BLOCKED_REVOKED | lead_id={lead.id} | "
                        f"sibling_lead_id={sib.id} | phone={mask_phone(phone_e164)} | "
                        f"revoked_at={sib_ref.isoformat()} | authorized_at={auth_dt.isoformat()}"
                    )
                    return None

        # 4. Never override explicit payload denial, revocation, or conflicting signals
        curr_eval = HistoricalTeleCRMCampaignService.evaluate_channel_consent(
            db, lead, "whatsapp", require_provenance=True
        )
        if (
            curr_eval.status != "UNAVAILABLE_PENDING_REVIEW"
            or str(curr_eval.exclusion_reason or "").upper() not in ("", "CONSENT_EVIDENCE_UNAVAILABLE_PENDING_REVIEW")
        ):
            logger.info(
                f"{req_prefix}PREAUTH_TEST_CONTACT_SKIPPED | lead_id={lead.id} | "
                f"phone={mask_phone(phone_e164)} | status={curr_eval.status} | "
                f"reason={curr_eval.exclusion_reason}"
            )
            return None

        # 5. Persist genuine LeadConsentRecord with exact configured provenance
        rec = HistoricalTeleCRMCampaignService.record_consent(
            db=db,
            lead_id=lead.id,
            channel="whatsapp",
            consent_granted=True,
            consent_source=entry["source"],
            consent_timestamp=auth_dt,
            evidence_reference=entry["authorization_ref"],
            recorded_by=entry["authorized_by"],
            selection="preauthorized_test_contact",
            permission_text=entry["permission_text"],
            permission_scope=entry["scope"],
        )

        # 6. Mirror factual provenance into lead.permission_evidence (preserving email & metadata)
        pe = dict(lead.permission_evidence) if isinstance(getattr(lead, "permission_evidence", None), dict) else {}
        pe_channels = dict(pe.get("channels")) if isinstance(pe.get("channels"), dict) else {}
        pe_channels["whatsapp"] = {
            "selection": "preauthorized_test_contact",
            "permission_text": entry["permission_text"],
            "source": entry["source"],
            "timestamp": entry["authorized_at_iso"],
            "revoked_at": None,
            "scope": entry["scope"],
            "evidence_ref": entry["authorization_ref"],
            "recorded_by": entry["authorized_by"],
            "classification": "EXPLICIT_AGREEMENT",
        }
        pe["channels"] = pe_channels
        lead.permission_evidence = pe

        db.add(
            models.AuditLog(
                event_type="PREAUTHORIZED_TEST_CONTACT_MATCHED",
                lead_id=lead.id,
                phone=phone_e164,
                details={
                    "channel": "whatsapp",
                    "scope": entry["scope"],
                    "authorization_ref": entry["authorization_ref"],
                    "authorized_at": entry["authorized_at_iso"],
                    "authorized_by": entry["authorized_by"],
                    "source": entry["source"],
                    "consent_record_id": rec.id,
                },
                severity="info",
            )
        )
        db.commit()
        db.refresh(lead)

        logger.info(
            f"{req_prefix}PREAUTHORIZED_TEST_CONTACT_AUTHORIZED | lead_id={lead.id} | "
            f"phone={mask_phone(phone_e164)} | auth_ref={entry['authorization_ref']} | "
            f"scope={entry['scope']} | authorized_at={entry['authorized_at_iso']} | "
            f"authorized_by={entry['authorized_by']} | consent_record_id={rec.id}"
        )
        return rec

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
    def record_channel_unsubscribe(
        cls,
        db: Session,
        lead_id: int,
        channel: str,
        *,
        reason: str = "channel_unsubscribe",
        suppress_pending_queues: bool = True,
    ) -> Dict[str, Any]:
        """
        Record an independent channel-specific unsubscribe/opt-out (email OR whatsapp)
        without affecting the other channel's eligibility or destroying historical consent rows.
        """
        norm_ch = str(channel or "").strip().lower()
        if norm_ch not in ("email", "whatsapp"):
            raise ValueError(f"Unsupported channel for unsubscribe: {channel}")

        now_utc = datetime.now(tz=timezone.utc)
        lead = crud.get_lead(db, lead_id)
        if not lead:
            raise ValueError(f"Lead {lead_id} not found")

        if norm_ch == "email":
            lead.email_opted_out = True
            lead.email_opted_out_at = now_utc
        else:
            lead.whatsapp_opted_out = True
            lead.whatsapp_opted_out_at = now_utc

        db.add(
            models.AuditLog(
                event_type="CHANNEL_UNSUBSCRIBED",
                lead_id=lead_id,
                phone=getattr(lead, "phone", None),
                details={
                    "channel": norm_ch,
                    "reason": reason,
                    "unsubscribed_at": now_utc.isoformat(),
                },
                severity="warning",
            )
        )
        rev = cls.revoke_consent(
            db,
            lead_id,
            channel=norm_ch,
            reason=reason,
            suppress_pending_queues=suppress_pending_queues,
        )
        return {
            "lead_id": lead_id,
            "channel": norm_ch,
            "email_opted_out": bool(getattr(lead, "email_opted_out", False)),
            "whatsapp_opted_out": bool(getattr(lead, "whatsapp_opted_out", False)),
            "records_revoked": rev.get("records_revoked", 0),
            "reason": reason,
        }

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

    @classmethod
    def record_consent(
        cls,
        db: Session,
        lead_id: int,
        channel: str,
        consent_granted: bool,
        consent_source: str,
        consent_timestamp: datetime,
        evidence_reference: Optional[str] = None,
        recorded_by: Optional[str] = None,
        revoked_at: Optional[datetime] = None,
        selection: Optional[str] = None,
        permission_text: Optional[str] = None,
        permission_scope: Optional[str] = None,
    ) -> models.LeadConsentRecord:
        """Delegate provenance-backed consent persistence to HistoricalTeleCRMCampaignService."""
        return HistoricalTeleCRMCampaignService.record_consent(
            db=db,
            lead_id=lead_id,
            channel=channel,
            consent_granted=consent_granted,
            consent_source=consent_source,
            consent_timestamp=consent_timestamp,
            evidence_reference=evidence_reference,
            recorded_by=recorded_by,
            revoked_at=revoked_at,
            selection=selection,
            permission_text=permission_text,
            permission_scope=permission_scope,
        )

    # ── Standalone Consent Capture Links, Verification & Dry-Run Audit ────────

    @staticmethod
    def _signing_key() -> bytes:
        from app.config import settings
        secret = (
            getattr(settings, "SECRET_KEY", "")
            or getattr(settings, "ADMIN_SECRET", "")
            or "aa-consent-portal-fallback-key"
        )
        return f"aa_consent_hmac:{secret}".encode("utf-8")

    @classmethod
    def _hash_value(cls, value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @classmethod
    def _hmac_hex(cls, message: str) -> str:
        return hmac.new(cls._signing_key(), message.encode("utf-8"), hashlib.sha256).hexdigest()

    @classmethod
    def build_csrf_token(cls, token_hash: str) -> str:
        return cls._hmac_hex(f"csrf:{token_hash}")[:32]

    @classmethod
    def verify_csrf_token(cls, token_hash: str, csrf_token: Optional[str]) -> bool:
        if not csrf_token or not token_hash:
            return False
        expected = cls.build_csrf_token(token_hash)
        return hmac.compare_digest(expected, str(csrf_token).strip())

    @classmethod
    def create_consent_capture_link(
        cls,
        db: Session,
        lead_id: int,
        *,
        ttl_hours: Optional[int] = None,
        base_url: Optional[str] = None,
        purpose_version: str = "aa_comm_consent_v1",
        write_audit_log: bool = False,
    ) -> Dict[str, Any]:
        """
        Generate a unique, HMAC-signed, expiring self-service consent capture link for a lead.
        Stores only SHA-256 hashes in DB and never fabricates consent records.
        """
        from app.config import settings

        lead = crud.get_lead(db, lead_id)
        if not lead:
            raise ValueError(f"Lead {lead_id} not found")
        if getattr(lead, "deleted", False) or getattr(lead, "is_duplicate", False):
            raise ValueError(f"Lead {lead_id} is deleted or duplicate")

        ttl = int(ttl_hours if ttl_hours is not None else getattr(settings, "CONSENT_LINK_TTL_HOURS", 72))
        now_utc = datetime.now(tz=timezone.utc)
        expires_at = now_utc + timedelta(hours=max(1, ttl)) if ttl > 0 else now_utc + timedelta(seconds=1)
        exp_epoch = int(expires_at.timestamp())
        nonce = secrets.token_urlsafe(18)
        payload = f"{lead_id}.{exp_epoch}.{nonce}"
        sig = cls._hmac_hex(payload)[:32]
        raw_token = f"{payload}.{sig}"
        token_hash = cls._hash_value(raw_token)

        token_row = models.ConsentCaptureToken(
            lead_id=lead_id,
            token_hash=token_hash,
            purpose_version=purpose_version,
            expires_at=expires_at,
        )
        db.add(token_row)
        if write_audit_log:
            db.add(
                models.AuditLog(
                    event_type="CONSENT_LINK_CREATED",
                    lead_id=lead_id,
                    details={
                        "token_id_hash": token_hash[:16],
                        "expires_at": expires_at.isoformat(),
                        "purpose_version": purpose_version,
                    },
                    severity="info",
                )
            )
        db.commit()
        db.refresh(token_row)

        effective_base = (
            base_url if base_url is not None else getattr(settings, "CONSENT_PORTAL_BASE_URL", "")
        ).strip().rstrip("/")
        path = f"/api/consent/{raw_token}"
        url = f"{effective_base}{path}" if effective_base else path
        return {
            "lead_id": lead_id,
            "token": raw_token,
            "token_id": token_row.id,
            "csrf_token": cls.build_csrf_token(token_hash),
            "url": url,
            "path": path,
            "expires_at": expires_at.isoformat(),
            "purpose_version": purpose_version,
        }

    @classmethod
    def verify_consent_capture_token(
        cls,
        db: Session,
        raw_token: str,
        *,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Verify a consent capture link token using constant-time HMAC signature checks,
        SHA-256 DB lookup, expiry validation, and duplicate/revocation checks.
        """
        if not raw_token or not isinstance(raw_token, str):
            return {"valid": False, "status": "invalid", "reason": "missing_token"}

        parts = raw_token.strip().split(".")
        if len(parts) != 4:
            return {"valid": False, "status": "invalid", "reason": "malformed_token"}

        lead_str, exp_str, nonce, provided_sig = parts
        payload = f"{lead_str}.{exp_str}.{nonce}"
        expected_sig = cls._hmac_hex(payload)[:32]
        if not hmac.compare_digest(expected_sig, provided_sig):
            return {"valid": False, "status": "invalid", "reason": "forged_or_invalid_signature"}

        token_hash = cls._hash_value(raw_token.strip())
        token_row = (
            db.query(models.ConsentCaptureToken)
            .filter(models.ConsentCaptureToken.token_hash == token_hash)
            .first()
        )
        if not token_row:
            return {"valid": False, "status": "invalid", "reason": "unknown_token"}

        if str(token_row.lead_id) != lead_str:
            return {"valid": False, "status": "invalid", "reason": "lead_mismatch"}

        if token_row.revoked_at is not None:
            return {"valid": False, "status": "revoked", "reason": "token_revoked", "token_row": token_row}

        if token_row.consumed_at is not None:
            return {"valid": False, "status": "consumed", "reason": "already_submitted", "token_row": token_row}

        now_utc = now_dt or datetime.now(tz=timezone.utc)
        exp_dt = token_row.expires_at
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        if now_utc >= exp_dt:
            return {"valid": False, "status": "expired", "reason": "token_expired", "token_row": token_row}

        lead = crud.get_lead(db, token_row.lead_id)
        if not lead or getattr(lead, "deleted", False) or getattr(lead, "is_duplicate", False):
            return {"valid": False, "status": "invalid", "reason": "lead_unavailable", "token_row": token_row}

        return {
            "valid": True,
            "status": "valid",
            "reason": "ok",
            "lead": lead,
            "token_row": token_row,
            "csrf_token": cls.build_csrf_token(token_hash),
        }

    @classmethod
    def submit_consent_portal_decision(
        cls,
        db: Session,
        raw_token: str,
        *,
        email_consent: bool,
        whatsapp_consent: bool,
        csrf_token: Optional[str] = None,
        require_csrf: bool = True,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Record explicit independent email & WhatsApp consent decisions from the self-service portal.
        Never preselects or fabricates consent, rejects forged/expired/duplicate submissions,
        and generates a signed revocation token for future self-service withdrawal.
        """
        check = cls.verify_consent_capture_token(db, raw_token, now_dt=now_dt)
        if not check["valid"]:
            return {
                "accepted": False,
                "status": check["status"],
                "reason": check["reason"],
            }

        token_row: models.ConsentCaptureToken = check["token_row"]
        lead: models.Lead = check["lead"]

        if require_csrf and not cls.verify_csrf_token(token_row.token_hash, csrf_token):
            return {
                "accepted": False,
                "status": "forbidden",
                "reason": "invalid_csrf_token",
            }
        if csrf_token is not None and not cls.verify_csrf_token(token_row.token_hash, csrf_token):
            return {
                "accepted": False,
                "status": "forbidden",
                "reason": "invalid_csrf_token",
            }

        now_utc = now_dt or datetime.now(tz=timezone.utc)
        submission_id = f"sub_{secrets.token_hex(12)}"
        ev_ref = f"web_consent_portal:{token_row.purpose_version}:{submission_id}"

        rev_payload = f"rev.{lead.id}.{secrets.token_urlsafe(18)}"
        rev_sig = cls._hmac_hex(rev_payload)[:32]
        raw_revoke_token = f"{rev_payload}.{rev_sig}"
        rev_hash = cls._hash_value(raw_revoke_token)

        decisions: Dict[str, bool] = {
            "email": bool(email_consent),
            "whatsapp": bool(whatsapp_consent),
        }
        record_ids: Dict[str, int] = {}

        portal_texts = {
            "email": "I explicitly consent to receive program information, consultation details, and follow-up emails from Analytics Avenue.",
            "whatsapp": "I explicitly consent to receive WhatsApp program messages and consultation notifications from Analytics Avenue.",
        }
        for ch, granted in decisions.items():
            # Opt-out overrides cannot be silently flipped to granted if lead globally opted out
            effective_grant = bool(granted) and not getattr(lead, "opted_out", False)
            rec = HistoricalTeleCRMCampaignService.record_consent(
                db=db,
                lead_id=lead.id,
                channel=ch,
                consent_granted=effective_grant,
                consent_source="web_consent_portal",
                consent_timestamp=now_utc,
                evidence_reference=ev_ref,
                recorded_by="lead_self_service",
                revoked_at=None if effective_grant else now_utc,
                selection="checked" if granted else "unchecked",
                permission_text=portal_texts[ch],
                permission_scope=f"marketing_{ch}",
            )
            record_ids[ch] = rec.id
            if not effective_grant:
                cls._suppress_channel_queues(
                    db,
                    lead.id,
                    ch,
                    reason="web_consent_portal_declined" if not granted else "lead_opted_out",
                )

        existing_data = dict(lead.data) if isinstance(getattr(lead, "data", None), dict) else {}
        consent_block = dict(existing_data.get("consent")) if isinstance(existing_data.get("consent"), dict) else {}
        for ch, granted in decisions.items():
            effective_grant = bool(granted) and not getattr(lead, "opted_out", False)
            consent_block[ch] = {
                "granted": effective_grant,
                "selection": "checked" if granted else "unchecked",
                "permission_text": portal_texts[ch],
                "source": "web_consent_portal",
                "timestamp": now_utc.isoformat(),
                "scope": f"marketing_{ch}",
                "evidence_ref": ev_ref,
                "recorded_by": "lead_self_service",
                **({"revoked_at": now_utc.isoformat()} if not effective_grant else {}),
            }
            logger.info(
                f"CONSENT_EVIDENCE_RECEIVED | lead_id={lead.id} | channel={ch} | "
                f"granted={effective_grant} | source=web_consent_portal | "
                f"evidence_ref={ev_ref} | recorded_by=lead_self_service"
            )
        existing_data["consent"] = consent_block
        lead.data = existing_data
        from app.utils.comm_utils import extract_source_and_permission_metadata
        meta = extract_source_and_permission_metadata(getattr(lead, "source", None), existing_data)
        lead.permission_evidence = meta.get("permission_evidence")

        token_row.consumed_at = now_utc
        token_row.submission_id = submission_id
        token_row.revocation_token_hash = rev_hash
        token_row.submitted_email_consent = bool(email_consent)
        token_row.submitted_whatsapp_consent = bool(whatsapp_consent)
        token_row.submitted_ip_hash = cls._hash_value(ip_address) if ip_address else None
        token_row.user_agent = (user_agent or "")[:255] or None
        db.commit()

        return {
            "accepted": True,
            "status": "recorded",
            "lead_id": lead.id,
            "email_consent": bool(email_consent) and not getattr(lead, "opted_out", False),
            "whatsapp_consent": bool(whatsapp_consent) and not getattr(lead, "opted_out", False),
            "evidence_reference": ev_ref,
            "consent_timestamp": now_utc.isoformat(),
            "consent_source": "web_consent_portal",
            "record_ids": record_ids,
            "revoke_token": raw_revoke_token,
            "revoke_path": f"/api/consent/revoke/{raw_revoke_token}",
        }

    @classmethod
    def revoke_by_token(
        cls,
        db: Session,
        raw_revoke_token: str,
        *,
        channel: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Verify a self-service revocation token and revoke consent for email, whatsapp, or both."""
        if not raw_revoke_token or not isinstance(raw_revoke_token, str):
            return {"revoked": False, "status": "invalid", "reason": "missing_revoke_token"}

        parts = raw_revoke_token.strip().split(".")
        if len(parts) != 4 or parts[0] != "rev":
            return {"revoked": False, "status": "invalid", "reason": "malformed_revoke_token"}

        payload = ".".join(parts[:3])
        provided_sig = parts[3]
        if not hmac.compare_digest(cls._hmac_hex(payload)[:32], provided_sig):
            return {"revoked": False, "status": "invalid", "reason": "invalid_revoke_signature"}

        rev_hash = cls._hash_value(raw_revoke_token.strip())
        token_row = (
            db.query(models.ConsentCaptureToken)
            .filter(models.ConsentCaptureToken.revocation_token_hash == rev_hash)
            .first()
        )
        if not token_row:
            return {"revoked": False, "status": "invalid", "reason": "unknown_revoke_token"}

        norm_ch = str(channel).strip().lower() if channel else None
        if norm_ch and norm_ch not in ("email", "whatsapp"):
            return {"revoked": False, "status": "invalid", "reason": "unsupported_channel"}

        res = cls.revoke_consent(
            db,
            token_row.lead_id,
            channel=norm_ch,
            reason="self_service_consent_revocation",
            suppress_pending_queues=True,
        )
        return {
            "revoked": True,
            "status": "revoked",
            "lead_id": token_row.lead_id,
            "channel": res["channel"],
            "records_revoked": res["records_revoked"],
        }

    @classmethod
    def evaluate_existing_leads_dry_run(cls, db: Session) -> Dict[str, Any]:
        """
        Read-only dry-run eligibility audit across all existing leads in PostgreSQL.
        Evaluates email, WhatsApp, follow-ups, and workflow reconciliation independently
        without modifying rows, fabricating consent, or queueing live outbound messages.
        Returns strictly PII-free counts and integer lead ID lists.
        """
        from app.services.onboarding_workflow import OnboardingWorkflow
        from app.utils.comm_utils import validate_email, validate_phone_number

        leads = db.query(models.Lead).order_by(models.Lead.id.asc()).all()
        sent_welcome_email_ids = {
            r[0]
            for r in db.query(models.SentEmail.lead_id)
            .filter(
                models.SentEmail.campaign_type == "welcome",
                models.SentEmail.template_version == "2.0",
            )
            .all()
        }
        incoming_conv_ids = {
            r[0]
            for r in db.query(models.Conversation.lead_id)
            .filter(models.Conversation.direction.in_(["incoming", "inbound"]))
            .distinct()
            .all()
        }

        comm_events = db.query(models.CommunicationEvent).all()
        ev_by_lead: Dict[int, list[models.CommunicationEvent]] = {}
        for ev in comm_events:
            ev_by_lead.setdefault(ev.lead_id, []).append(ev)

        report: Dict[str, Any] = {
            "total_leads": len(leads),
            "historical_total": 0,
            "historical_excluded_without_consent": 0,
            "historical_with_valid_consent": {"email": 0, "whatsapp": 0},
            "email": {
                "eligible": 0,
                "ineligible": 0,
                "excluded": 0,
                "already_sent": 0,
                "eligible_lead_ids": [],
                "reasons": {},
            },
            "whatsapp": {
                "eligible": 0,
                "ineligible": 0,
                "excluded": 0,
                "already_sent": 0,
                "eligible_lead_ids": [],
                "reasons": {},
            },
            "workflow_and_followups": {
                "workflow_stages_current": {},
                "pending_followups": {
                    "whatsapp_initial": {"eligible": 0, "blocked": {}},
                    "awareness_email": {"eligible": 0, "blocked": {}},
                    "status_email": {"eligible": 0, "blocked": {}},
                    "crm_notifications_pending": 0,
                },
            },
        }

        def _bump(ch_bucket: Dict[str, Any], reason: str) -> None:
            ch_bucket["reasons"][reason] = ch_bucket["reasons"].get(reason, 0) + 1

        def _bump_map(target: Dict[str, int], key: str) -> None:
            target[key] = target.get(key, 0) + 1

        accepted_statuses = {"SENT", "DELIVERED", "READ", "COMPLETED"}
        lead_by_id: Dict[int, models.Lead] = {}

        for lead in leads:
            lead_by_id[lead.id] = lead
            curr_stage = getattr(lead, "workflow_stage", None) or "CRM_RECEIVED"
            _bump_map(report["workflow_and_followups"]["workflow_stages_current"], curr_stage)

            is_hist = bool(getattr(lead, "historical_import", False))
            is_deleted = bool(getattr(lead, "deleted", False))
            is_dup = bool(getattr(lead, "is_duplicate", False))
            is_opted_out = bool(getattr(lead, "opted_out", False) or getattr(lead, "marketing_opted_out", False))
            is_closed_handoff = OnboardingWorkflow.is_closed_or_handoff(lead)
            if is_hist:
                report["historical_total"] += 1

            em_eval = evaluate_lead_consent(db, lead, "email")
            wa_eval = evaluate_lead_consent(db, lead, "whatsapp")

            if is_hist and not em_eval.allowed and not wa_eval.allowed:
                report["historical_excluded_without_consent"] += 1
            if is_hist and em_eval.allowed:
                report["historical_with_valid_consent"]["email"] += 1
            if is_hist and wa_eval.allowed:
                report["historical_with_valid_consent"]["whatsapp"] += 1

            lead_evs = ev_by_lead.get(lead.id, [])
            em_evs = [e for e in lead_evs if e.channel == "email" and e.message_type == "WELCOME_EMAIL"]
            wa_evs = [e for e in lead_evs if e.channel == "whatsapp" and e.message_type in ("WELCOME_WHATSAPP", "template")]

            email_uncertain = any(str(e.delivery_status or "").upper() == "UNCERTAIN_TIMEOUT" for e in em_evs)
            email_accepted = (
                bool(getattr(lead, "welcome_email_sent", False))
                or lead.id in sent_welcome_email_ids
                or any(
                    str(e.delivery_status or "").upper() in accepted_statuses
                    or (e.wamid is not None and str(e.delivery_status or "").upper() not in ("FAILED", "DEAD_LETTER", "UNCERTAIN_TIMEOUT", "SUPPRESSED", "OPTED_OUT", "BLOCKED", "SKIPPED"))
                    for e in em_evs
                )
            )

            wa_uncertain = any(str(e.delivery_status or "").upper() == "UNCERTAIN_TIMEOUT" for e in wa_evs)
            wa_accepted = (
                getattr(lead, "greeting_delivered_at", None) is not None
                or bool(getattr(lead, "welcome_whatsapp_sent", False))
                or any(
                    str(e.delivery_status or "").upper() in accepted_statuses
                    or (e.wamid is not None and str(e.delivery_status or "").upper() not in ("FAILED", "DEAD_LETTER", "UNCERTAIN_TIMEOUT", "SUPPRESSED", "OPTED_OUT", "BLOCKED", "SKIPPED"))
                    for e in wa_evs
                )
            )
            has_reply = (
                lead.id in incoming_conv_ids
                or getattr(lead, "last_customer_message_at", None) is not None
                or str(getattr(lead, "status", "") or "").strip().lower() == "replied"
                or str(getattr(lead, "conversation_state", "") or "").strip().upper() in {
                    "ACTIVE_CONVERSATION", "REPLIED", "QUALIFICATION", "INTEREST",
                    "COURSE_SELECTION", "FEE_DISCUSSION", "OBJECTION_HANDLING",
                    "CONSULTATION", "PAYMENT", "ENROLLED", "HANDOFF_ACTIVE", "HANDOFF_REQUESTED",
                }
                or (
                    bool(getattr(lead, "initial_followup_sequence_stopped", False))
                    and str(getattr(lead, "sequence_stop_reason", "") or "").strip().lower()
                    in ("candidate_replied", "candidate_active", "replied")
                )
            )

            # Evaluate Email channel
            em_bucket = report["email"]
            if is_deleted or is_dup or is_hist or is_opted_out:
                em_bucket["excluded"] += 1
                reason = (
                    "lead_deleted" if is_deleted else
                    "duplicate_lead" if is_dup else
                    "historical_import_excluded" if is_hist else
                    em_eval.reason
                )
                _bump(em_bucket, reason)
            elif is_closed_handoff:
                em_bucket["excluded"] += 1
                _bump(em_bucket, "closed_or_handoff")
            elif email_accepted:
                em_bucket["already_sent"] += 1
                em_bucket["ineligible"] += 1
                _bump(em_bucket, "welcome_email_already_sent")
            elif email_uncertain:
                em_bucket["excluded"] += 1
                _bump(em_bucket, "uncertain_timeout_requires_reconciliation")
            elif not getattr(lead, "email", None) or not validate_email(lead.email):
                em_bucket["ineligible"] += 1
                _bump(em_bucket, "missing_or_invalid_email")
            elif em_eval.allowed:
                em_bucket["eligible"] += 1
                em_bucket["eligible_lead_ids"].append(lead.id)
                _bump(em_bucket, "eligible_verified_consent")
            else:
                em_bucket["ineligible"] += 1
                _bump(em_bucket, em_eval.reason)

            # Evaluate WhatsApp channel
            wa_bucket = report["whatsapp"]
            valid_phone, _, _ = validate_phone_number(getattr(lead, "phone", None))
            if is_deleted or is_dup or is_hist or is_opted_out:
                wa_bucket["excluded"] += 1
                reason = (
                    "lead_deleted" if is_deleted else
                    "duplicate_lead" if is_dup else
                    "historical_import_excluded" if is_hist else
                    wa_eval.reason
                )
                _bump(wa_bucket, reason)
            elif is_closed_handoff:
                wa_bucket["excluded"] += 1
                _bump(wa_bucket, "closed_or_handoff")
            elif wa_accepted:
                wa_bucket["already_sent"] += 1
                wa_bucket["ineligible"] += 1
                _bump(wa_bucket, "welcome_whatsapp_already_sent")
            elif wa_uncertain:
                wa_bucket["excluded"] += 1
                _bump(wa_bucket, "uncertain_timeout_requires_reconciliation")
            elif has_reply:
                wa_bucket["excluded"] += 1
                _bump(wa_bucket, "incoming_reply_exists")
            elif getattr(lead, "provider_retry_blocked", False):
                wa_bucket["excluded"] += 1
                _bump(wa_bucket, "provider_retry_blocked")
            elif not valid_phone:
                wa_bucket["ineligible"] += 1
                _bump(wa_bucket, "missing_or_invalid_phone")
            elif wa_eval.allowed:
                wa_bucket["eligible"] += 1
                wa_bucket["eligible_lead_ids"].append(lead.id)
                _bump(wa_bucket, "eligible_verified_consent")
            else:
                wa_bucket["ineligible"] += 1
                _bump(wa_bucket, wa_eval.reason)

        # Follow-up & internal CRM notification pending audit (strictly read-only, PII-free)
        fu_summary = report["workflow_and_followups"]["pending_followups"]
        active_fu_statuses = ["PENDING", "PROCESSING", "DEFERRED", "DEFERRED_WINDOW_CLOSED"]
        for row in db.query(models.LeadFollowupSchedule).filter(
            models.LeadFollowupSchedule.status.in_(active_fu_statuses)
        ).all():
            lead = lead_by_id.get(row.lead_id)
            bucket_key = "status_email" if str(row.followup_type or "").startswith("STATUS_EMAIL") else "whatsapp_initial"
            target_b = fu_summary[bucket_key]
            ch = "email" if bucket_key == "status_email" else "whatsapp"
            if not lead:
                _bump_map(target_b["blocked"], "lead_not_found")
            elif getattr(lead, "historical_import", False):
                _bump_map(target_b["blocked"], "historical_import")
            elif getattr(lead, "is_duplicate", False):
                _bump_map(target_b["blocked"], "duplicate_lead")
            elif getattr(lead, "opted_out", False) or getattr(lead, "marketing_opted_out", False):
                _bump_map(target_b["blocked"], "opted_out")
            elif OnboardingWorkflow.is_closed_or_handoff(lead):
                _bump_map(target_b["blocked"], "closed_or_handoff")
            elif OnboardingWorkflow.has_incoming_conversation_or_reply(db, lead)[0]:
                _bump_map(target_b["blocked"], "incoming_reply_exists")
            else:
                c_res = evaluate_lead_consent(db, lead, ch, lead_id=lead.id)
                if c_res.allowed:
                    target_b["eligible"] += 1
                else:
                    _bump_map(target_b["blocked"], c_res.reason)

        for row in db.query(models.LeadEmailFollowup).filter(
            models.LeadEmailFollowup.status == "pending",
            models.LeadEmailFollowup.sent_at.is_(None),
        ).all():
            lead = lead_by_id.get(row.lead_id)
            target_b = fu_summary["awareness_email"]
            if not lead:
                _bump_map(target_b["blocked"], "lead_not_found")
            elif getattr(lead, "historical_import", False):
                _bump_map(target_b["blocked"], "historical_import")
            elif getattr(lead, "is_duplicate", False):
                _bump_map(target_b["blocked"], "duplicate_lead")
            elif getattr(lead, "opted_out", False) or getattr(lead, "marketing_opted_out", False):
                _bump_map(target_b["blocked"], "opted_out")
            elif OnboardingWorkflow.is_closed_or_handoff(lead):
                _bump_map(target_b["blocked"], "closed_or_handoff")
            elif OnboardingWorkflow.has_incoming_conversation_or_reply(db, lead)[0]:
                _bump_map(target_b["blocked"], "incoming_reply_exists")
            else:
                c_res = evaluate_lead_consent(db, lead, "email", lead_id=lead.id)
                if c_res.allowed:
                    target_b["eligible"] += 1
                else:
                    _bump_map(target_b["blocked"], c_res.reason)

        fu_summary["crm_notifications_pending"] = (
            db.query(models.LeadGroupNotificationQueue)
            .filter(models.LeadGroupNotificationQueue.status == "PENDING")
            .count()
        )

        return report

    @classmethod
    async def fetch_telecrm_authorization_bundle(
        cls,
        ext_id: str,
        *,
        telecrm_service: Any = None,
    ) -> Dict[str, Any]:
        """
        Fetch TeleCRM v2 lead detail and action-history records with NO database
        session held open, preventing HTTP latency or 429 backoff from exhausting
        the SQLAlchemy connection pool.
        """
        clean_id = str(ext_id or "").strip()
        bundle: Dict[str, Any] = {
            "external_lead_id": clean_id,
            "detail": None,
            "actions": [],
        }
        if not clean_id:
            return bundle

        if telecrm_service is None:
            from app.services.telecrm_service import TeleCRMSyncService
            telecrm_service = TeleCRMSyncService()

        if hasattr(telecrm_service, "fetch_lead_detail"):
            detail = await telecrm_service.fetch_lead_detail(clean_id)
            if isinstance(detail, dict) and detail:
                bundle["detail"] = detail

        if hasattr(telecrm_service, "fetch_lead_actions"):
            actions = await telecrm_service.fetch_lead_actions(clean_id)
            if isinstance(actions, list) and actions:
                bundle["actions"] = actions

        return bundle

    @classmethod
    def apply_telecrm_authorization_bundle(
        cls,
        db: Session,
        lead: models.Lead,
        bundle: Dict[str, Any],
        *,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Merge and persist a previously fetched TeleCRM detail/actions bundle onto
        `lead`, syncing genuine explicit consent records without ever manufacturing
        evidence or wiping prior opt-outs/denials/revocations.
        """
        result: Dict[str, Any] = {
            "lead_id": getattr(lead, "id", None),
            "external_lead_id": getattr(lead, "lead_id", None),
            "detail_fetched": bool(bundle.get("detail")),
            "actions_fetched": len(bundle.get("actions") or []),
            "evidence_updated": False,
            "recorded_consent": {},
        }
        if not lead or getattr(lead, "historical_import", False):
            return result
        if getattr(lead, "deleted", False) or getattr(lead, "is_duplicate", False):
            return result

        ext_id = str(getattr(lead, "lead_id", "") or "").strip()
        existing_data = dict(lead.data) if isinstance(getattr(lead, "data", None), dict) else {}
        merged_data = existing_data
        changed = False

        detail = bundle.get("detail")
        if isinstance(detail, dict) and detail:
            merged_data = cls.merge_preserving_consent_data(merged_data, detail) or merged_data
            changed = True

        actions = bundle.get("actions")
        if isinstance(actions, list) and actions:
            prior_actions = merged_data.get("actions")
            if isinstance(prior_actions, list) and prior_actions:
                seen_ids = {
                    str(a.get("id") or a.get("_id") or a.get("action_id"))
                    for a in prior_actions
                    if isinstance(a, dict) and (a.get("id") or a.get("_id") or a.get("action_id"))
                }
                combined_actions = list(prior_actions)
                for act in actions:
                    act_id = str(act.get("id") or act.get("_id") or act.get("action_id") or "")
                    if not act_id or act_id not in seen_ids:
                        combined_actions.append(act)
                        if act_id:
                            seen_ids.add(act_id)
                merged_data["actions"] = combined_actions
            else:
                merged_data["actions"] = actions
            changed = True

        if changed:
            from app.utils.comm_utils import extract_source_and_permission_metadata
            src_meta = extract_source_and_permission_metadata(getattr(lead, "source", None), merged_data)
            lead.data = merged_data
            if src_meta.get("permission_evidence"):
                lead.permission_evidence = src_meta["permission_evidence"]
            if not lead.fb_campaign_id and src_meta.get("fb_campaign_id"):
                lead.fb_campaign_id = src_meta["fb_campaign_id"]
            if not lead.fb_ad_id and src_meta.get("fb_ad_id"):
                lead.fb_ad_id = src_meta["fb_ad_id"]
            if not lead.fb_form_id and src_meta.get("fb_form_id"):
                lead.fb_form_id = src_meta["fb_form_id"]
            db.commit()
            recorded = cls.sync_explicit_consent_from_payload(db, lead, merged_data)
            result["recorded_consent"] = recorded or {}
            result["evidence_updated"] = True
            logger.info(
                f"[{request_id or f'telecrm_rec_{lead.id}'}] TELECRM_AUTH_RECOVERY_COMPLETE | "
                f"lead_id={lead.id} | external_id={ext_id} | detail_fetched={result['detail_fetched']} | "
                f"actions_fetched={result['actions_fetched']} | recorded={result['recorded_consent']}"
            )
        return result

    @classmethod
    async def recover_lead_authorization_from_telecrm(
        cls,
        db: Session,
        lead: models.Lead,
        *,
        telecrm_service: Any = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Query TeleCRM v2 Sync API for structured activity records (`action/search`)
        and full lead detail (`lead/{id}`) to recover genuine existing communication
        preferences, affirmative contact requests, inbound WhatsApp events, or opt-outs
        that were missing from `/lead/search` responses.

        Never manufactures evidence, never grants marketing authorization from bare
        CRM existence, and always preserves opt-outs, denials, and revocations.
        """
        if not lead or getattr(lead, "historical_import", False):
            return {
                "lead_id": getattr(lead, "id", None),
                "external_lead_id": getattr(lead, "lead_id", None),
                "detail_fetched": False,
                "actions_fetched": 0,
                "evidence_updated": False,
                "recorded_consent": {},
            }
        if getattr(lead, "deleted", False) or getattr(lead, "is_duplicate", False):
            return {
                "lead_id": getattr(lead, "id", None),
                "external_lead_id": getattr(lead, "lead_id", None),
                "detail_fetched": False,
                "actions_fetched": 0,
                "evidence_updated": False,
                "recorded_consent": {},
            }
        ext_id = str(getattr(lead, "lead_id", "") or "").strip()
        if not ext_id:
            return {
                "lead_id": getattr(lead, "id", None),
                "external_lead_id": getattr(lead, "lead_id", None),
                "detail_fetched": False,
                "actions_fetched": 0,
                "evidence_updated": False,
                "recorded_consent": {},
            }

        bundle = await cls.fetch_telecrm_authorization_bundle(
            ext_id, telecrm_service=telecrm_service
        )
        return cls.apply_telecrm_authorization_bundle(
            db, lead, bundle, request_id=request_id
        )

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


def is_non_promotional_acknowledgement_template(template_name: Optional[str]) -> bool:
    """
    Return True ONLY when *template_name* is an approved Meta template classified as
    non-promotional UTILITY in MetaTemplateRegistry (never `aa_freshlead_welcome_v1`
    or `aa_freshlead_welcome_v2`, which are MARKETING and contain promotional content).
    """
    tmpl_clean = (template_name or "").strip()
    if not tmpl_clean:
        return False
    if tmpl_clean in ("aa_freshlead_welcome_v1", "aa_freshlead_welcome_v2"):
        return False
    from app.services.meta_template_registry import MetaTemplateRegistry
    spec = MetaTemplateRegistry.get_spec_by_meta_name(tmpl_clean)
    if not spec:
        return False
    return (
        str(spec.status or "").strip().upper() == "APPROVED"
        and str(spec.category or "").strip().upper() == "UTILITY"
    )


def resolve_whatsapp_template_purpose(template_name: Optional[str] = None) -> str:
    """
    Return the authoritative authorization purpose for a WhatsApp template:
      - "ENQUIRY_RESPONSE" ONLY for a genuinely non-promotional APPROVED UTILITY template.
      - "MARKETING" for `aa_freshlead_welcome_v1`, `aa_freshlead_welcome_v2`, and all
        promotional/MARKETING templates (never bypassed by enquiry-only authorization).
    """
    from app.config import settings
    effective_name = (
        template_name
        if template_name is not None and str(template_name).strip()
        else (getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1") or "aa_freshlead_welcome_v1")
    )
    if is_non_promotional_acknowledgement_template(effective_name):
        return "ENQUIRY_RESPONSE"
    return "MARKETING"


def resolve_whatsapp_authorization(
    db: Optional[Session],
    lead: Optional[models.Lead],
    *,
    lead_id: Optional[int] = None,
    template_name: Optional[str] = None,
    message_type: Optional[str] = None,
    message_purpose: Optional[str] = None,
    raw_payload: Optional[Dict[str, Any]] = None,
    sync_persisted_evidence: bool = False,
    request_id: Optional[str] = None,
) -> ConsentDecision:
    """
    SINGLE AUTHORITATIVE WhatsApp authorization resolver used across ALL admission,
    queue, workflow, greeting, and outbound dispatch services.

    Guarantees:
      1. `aa_freshlead_welcome_v1` (and all MARKETING templates) ALWAYS resolve to
         purpose="MARKETING" via `resolve_whatsapp_template_purpose(template_name)`.
      2. When `sync_persisted_evidence=True` (for mutable admission/enqueue/dispatch paths),
         idempotently synchronizes genuine existing evidence before evaluating:
           - TeleCRM payload / activity-history explicit consent (never wiping prior lists)
           - Verified campaign-level authorization (`CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS`)
           - Explicitly configured pre-authorized test contacts (`PREAUTHORIZED_WHATSAPP_TEST_CONTACTS`)
      3. Opt-outs, DNC flags, revocations, denials, conflicts, historical exclusions,
         deleted/duplicate leads, and bare phone numbers with zero authorization
         ALWAYS fail closed.
      4. Never manufactures evidence or grants marketing permission from CRM existence alone.
    """
    from app.config import settings

    effective_template = (
        template_name
        if template_name is not None and str(template_name).strip()
        else (getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1") or "aa_freshlead_welcome_v1")
    ).strip()
    effective_purpose = (
        str(message_purpose).strip().upper()
        if message_purpose is not None and str(message_purpose).strip()
        else resolve_whatsapp_template_purpose(effective_template)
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

        if (
            sync_persisted_evidence
            and lead is not None
            and active_db is not None
            and getattr(lead, "id", None) is not None
            and not getattr(lead, "historical_import", False)
            and not getattr(lead, "deleted", False)
            and not getattr(lead, "is_duplicate", False)
        ):
            payload_to_sync = raw_payload if isinstance(raw_payload, dict) else (
                lead.data if isinstance(getattr(lead, "data", None), dict) else None
            )
            if payload_to_sync:
                ConsentService.sync_explicit_consent_from_payload(active_db, lead, payload_to_sync)
            ConsentService.sync_verified_campaign_authorization(active_db, lead, request_id=request_id)
            ConsentService.sync_preauthorized_whatsapp_test_contact(active_db, lead, request_id=request_id)

        decision = evaluate_lead_consent(
            active_db,
            lead,
            "whatsapp",
            lead_id=lead_id if lead is None else lead.id,
            message_type=message_type,
            message_purpose=effective_purpose,
        )
        if request_id:
            logger.info(
                f"[{request_id}] WA_AUTHORIZATION_RESOLVED | lead_id={lead.id if lead else lead_id} | "
                f"template={effective_template} | purpose={effective_purpose} | "
                f"allowed={decision.allowed} | status={decision.status} | reason={decision.reason} | "
                f"source={decision.consent_source or 'none'} | evidence_ref={decision.evidence_ref or 'none'}"
            )
        return decision
    finally:
        if own_db is not None:
            try:
                own_db.close()
            except Exception:
                pass


def evaluate_lead_consent(
    db: Optional[Session],
    lead: Optional[models.Lead],
    channel: str,
    *,
    lead_id: Optional[int] = None,
    message_type: Optional[str] = None,
    message_purpose: str = "MARKETING",
    is_operational_group: bool = False,
    recipient: Optional[str] = None,
    group_name: Optional[str] = None,
) -> ConsentDecision:
    """Unified consent check wrapping ConsentService & HistoricalTeleCRMCampaignService.

    `message_purpose`:
      - "MARKETING" (default): requires explicit channel-specific permission, genuine general
        business communication permission (per Meta Business Messaging Policy — no WhatsApp-specific
        checkbox required), or verified non-enquiry-only campaign-level permission. Used for all
        recurring sequences, newsletters, campaigns, and Day 1–40 / smart intake follow-ups.
      - "WELCOME_ACKNOWLEDGEMENT": used for the ONE-TIME welcome acknowledgement template
        (`aa_freshlead_welcome_v1`). Accepts all MARKETING bases PLUS documented enquiry-response
        authorization, verified enquiry-scoped campaign-level permission, or existing
        customer-initiated WhatsApp conversation. Never accepts bare phone numbers with zero evidence.
      - "ENQUIRY_RESPONSE": used for the one-time welcome email (and WhatsApp enquiry ack).
        Never fabricates LeadConsentRecord rows.
    """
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
        if norm_channel == "email" and getattr(lead, "email_opted_out", False):
            return ConsentDecision(
                allowed=False,
                channel=norm_channel,
                status="OPTED_OUT",
                reason="email_unsubscribed",
                consent_timestamp=_parse_optional_timestamp(getattr(lead, "email_opted_out_at", None)),
            )
        if norm_channel == "whatsapp" and getattr(lead, "whatsapp_opted_out", False):
            return ConsentDecision(
                allowed=False,
                channel=norm_channel,
                status="OPTED_OUT",
                reason="whatsapp_opted_out",
                consent_timestamp=_parse_optional_timestamp(getattr(lead, "whatsapp_opted_out_at", None)),
            )

        if active_db is None:
            from app.database import SessionLocal
            own_db = SessionLocal()
            active_db = own_db

        ev = ConsentService.evaluate_channel_consent(active_db, lead, norm_channel, require_provenance=True)
        purpose_norm = str(message_purpose or "MARKETING").strip().upper()
        if not ev.granted:
            if purpose_norm == "ENQUIRY_RESPONSE" and norm_channel == "email":
                from app.config import settings
                if (
                    bool(getattr(settings, "ENQUIRY_RESPONSE_EMAIL_ENABLED", True))
                    and not getattr(lead, "historical_import", False)
                    and ev.status == "UNAVAILABLE_PENDING_REVIEW"
                    and str(ev.exclusion_reason or "").upper() in ("", "CONSENT_EVIDENCE_UNAVAILABLE_PENDING_REVIEW")
                ):
                    return ConsentDecision(
                        allowed=True,
                        channel="email",
                        status="ENQUIRY_RESPONSE_ELIGIBLE",
                        reason="requested_enquiry_response",
                        consent_source="fresh_enquiry_response",
                        consent_timestamp=_parse_optional_timestamp(
                            getattr(lead, "source_timestamp", None)
                            or getattr(lead, "first_seen_at", None)
                            or getattr(lead, "created_at", None)
                        ),
                        evidence_ref="fresh_educational_enquiry_response",
                    )
            if norm_channel == "whatsapp" and not getattr(lead, "historical_import", False):
                from app.config import settings
                excl_up = str(ev.exclusion_reason or "").upper()
                is_clean_missing = (
                    ev.status == "UNAVAILABLE_PENDING_REVIEW"
                    and excl_up in ("", "CONSENT_EVIDENCE_UNAVAILABLE_PENDING_REVIEW")
                )
                is_enquiry_only_block = (
                    ev.status == "UNAVAILABLE_PENDING_REVIEW"
                    and excl_up == "ENQUIRY_RESPONSE_ONLY_NOT_MARKETING"
                )
                # Verified campaign-level permission (zero per-lead config) for MARKETING
                if is_clean_missing and purpose_norm == "MARKETING":
                    from app.utils.comm_utils import is_enquiry_only_scope
                    camp_match = ConsentService.match_campaign_level_whatsapp_authorization(lead)
                    if camp_match is not None and not is_enquiry_only_scope(camp_match.get("scope")):
                        return ConsentDecision(
                            allowed=True,
                            channel="whatsapp",
                            status="CAMPAIGN_PERMISSION_GRANTED",
                            reason="verified_campaign_level_permission",
                            consent_source=camp_match["source"],
                            consent_timestamp=camp_match["authorized_at_iso"],
                            evidence_ref=camp_match["authorization_ref"],
                        )
                # One-time welcome acknowledgement bases (NEVER granted for recurring MARKETING)
                if (
                    purpose_norm in ("ENQUIRY_RESPONSE", "WELCOME_ACKNOWLEDGEMENT")
                    and bool(getattr(settings, "ENQUIRY_RESPONSE_WHATSAPP_ENABLED", True))
                    and (is_clean_missing or is_enquiry_only_block)
                ):
                    if is_enquiry_only_block:
                        return ConsentDecision(
                            allowed=True,
                            channel="whatsapp",
                            status="ENQUIRY_RESPONSE_AUTHORIZED",
                            reason="documented_enquiry_response_authorization",
                            consent_source=ev.consent_source or "telecrm_enquiry",
                            consent_timestamp=ev.consent_timestamp,
                            evidence_ref=ev.evidence_ref,
                        )
                    enq_auth = ConsentService.evaluate_enquiry_response_whatsapp_authorization(active_db, lead)
                    if enq_auth is not None:
                        return ConsentDecision(
                            allowed=True,
                            channel="whatsapp",
                            status=enq_auth["status"],
                            reason=enq_auth["reason"],
                            consent_source=enq_auth.get("consent_source"),
                            consent_timestamp=enq_auth.get("consent_timestamp"),
                            evidence_ref=enq_auth.get("evidence_ref"),
                        )
            return ConsentDecision(
                allowed=False,
                channel=norm_channel,
                status=ev.status,
                reason=(ev.exclusion_reason or ev.status or "consent_missing").lower(),
                consent_source=ev.consent_source,
                consent_timestamp=ev.consent_timestamp,
                evidence_ref=ev.evidence_ref,
            )

        # Enforce enquiry-only scope restriction on LeadConsentRecord rows for recurring MARKETING
        if (
            norm_channel == "whatsapp"
            and purpose_norm == "MARKETING"
            and active_db is not None
            and getattr(lead, "id", None) is not None
        ):
            from app.utils.comm_utils import is_enquiry_only_scope
            latest_rec = (
                active_db.query(models.LeadConsentRecord)
                .filter(
                    models.LeadConsentRecord.lead_id == lead.id,
                    models.LeadConsentRecord.channel == "whatsapp",
                )
                .order_by(models.LeadConsentRecord.id.desc())
                .first()
            )
            if latest_rec is not None and is_enquiry_only_scope(getattr(latest_rec, "permission_scope", None)):
                return ConsentDecision(
                    allowed=False,
                    channel="whatsapp",
                    status="UNAVAILABLE_PENDING_REVIEW",
                    reason="enquiry_response_only_not_marketing",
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
        granted_reason = (
            "general_permission_granted"
            if ev.status == "GENERAL_PERMISSION_GRANTED"
            else "consent_granted"
        )
        return ConsentDecision(
            allowed=True,
            channel=norm_channel,
            status=ev.status if ev.status in ("GRANTED", "GENERAL_PERMISSION_GRANTED") else "GRANTED",
            reason=granted_reason,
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
