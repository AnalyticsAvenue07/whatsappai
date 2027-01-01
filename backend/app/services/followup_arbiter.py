"""
followup_arbiter.py — Central Outbound Follow-Up Arbiter.

Single unified authority that decides whether a candidate lead is eligible to receive
a proactive follow-up message at this exact moment.

Checks:
1. Lead existence and valid phone
2. Marketing opt-out and global opt-out
3. Closed/won/lost business stages
4. Active human handoff / counselor lock
5. Candidate reply state (for initial no-reply sequence)
6. Proactive message cooldown per lead
7. Concurrent processing collision
8. Business hours gate (09:00–22:00 IST)
9. Meta Cloud API 24h window & template parameter contract compatibility
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple, Dict, Any

from sqlalchemy.orm import Session

from app import models, crud
from app.config import settings
from app.services.business_hours import is_business_hours, next_business_hour_slot

logger = logging.getLogger(__name__)

# Closed statuses where proactive marketing outreach is permanently disabled
CLOSED_STATUSES = {
    "won",
    "lost",
    "enrolled",
    "completed",
    "closed",
    "closed - no response",
    "closed – no response",
    "not interested",
    "wrong number",
    "fee paid",
    "batch assigned",
    "payment received",
    "dropped",
    "inactive",
}


@dataclass
class ArbiterDecision:
    allowed: bool
    status: str          # "ALLOW" | "DEFER" | "SUPPRESS" | "CANCEL"
    reason: str
    next_eligible_at: Optional[datetime] = None


class FollowupArbiter:
    """
    Central Outbound Follow-Up Arbiter.
    Evaluates all proactive outreach to ensure the right lead receives the right message
    at the right business stage without multi-workflow collision or spamming.
    """

    @classmethod
    def evaluate(
        cls,
        db: Session,
        lead_id: int,
        followup_type: str,
        schedule_id: Optional[int] = None,
        now_dt: Optional[datetime] = None,
    ) -> ArbiterDecision:
        """
        Runs the full 9-point outbound eligibility evaluation immediately before dispatch.
        """
        now = now_dt or datetime.now(timezone.utc)

        # 0. Outbound Automation Master Safety Switch Guard
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            return ArbiterDecision(
                allowed=False,
                status="DEFER",
                reason="outbound_automation_disabled",
                next_eligible_at=now + timedelta(minutes=15),
            )

        # ── 1. Lead Existence & Channel Validation ──────────────────────────
        lead = crud.get_lead(db, lead_id)
        if not lead:
            return ArbiterDecision(
                allowed=False,
                status="SUPPRESS",
                reason="lead_not_found"
            )

        if getattr(lead, "deleted", False):
            return ArbiterDecision(
                allowed=False,
                status="CANCEL",
                reason="lead_deleted"
            )

        if getattr(lead, "is_duplicate", False):
            return ArbiterDecision(
                allowed=False,
                status="CANCEL",
                reason="duplicate_lead"
            )

        is_email_followup = followup_type.startswith("STATUS_EMAIL")

        if is_email_followup:
            if not lead.email or not str(lead.email).strip():
                return ArbiterDecision(
                    allowed=False,
                    status="SUPPRESS",
                    reason="missing_email_address"
                )
        else:
            phone = (lead.phone or "").strip()
            clean_phone = phone.replace("whatsapp:", "").replace("+", "").replace(" ", "").replace("-", "")
            if not clean_phone.isdigit() or len(clean_phone) < 8:
                return ArbiterDecision(
                    allowed=False,
                    status="SUPPRESS",
                    reason="invalid_phone_number"
                )

        # ── 2. Opt-Out Check ──────────────────────────────────────────────────
        if getattr(lead, "marketing_opted_out", False) or getattr(lead, "opted_out", False):
            return ArbiterDecision(
                allowed=False,
                status="CANCEL",
                reason="candidate_opted_out"
            )

        # ── 3. Historical Import / Cutoff Check ────────────────────────────────
        if getattr(lead, "historical_import", False):
            return ArbiterDecision(
                allowed=False,
                status="SUPPRESS",
                reason="historical_lead_excluded"
            )

        # ── 3b. Centralized Channel-Specific Marketing Consent Check ──────────
        from app.services.consent_service import evaluate_lead_consent, resolve_whatsapp_authorization
        if is_email_followup:
            consent_res = evaluate_lead_consent(db, lead, "email")
        else:
            consent_res = resolve_whatsapp_authorization(db, lead, message_purpose="MARKETING")
        if not consent_res.allowed:
            dec_status = "CANCEL" if consent_res.status in ("OPTED_OUT", "DENIED") else "SUPPRESS"
            return ArbiterDecision(
                allowed=False,
                status=dec_status,
                reason=f"consent_suppressed:{consent_res.reason}"
            )

        # ── 4. Closed / Won / Lost Status Check ───────────────────────────────
        current_status = (lead.status or "").strip().lower()
        if current_status in CLOSED_STATUSES:
            return ArbiterDecision(
                allowed=False,
                status="CANCEL",
                reason=f"lead_status_closed_{current_status}"
            )

        # ── 5. Active Human Handoff / Counselor Lock ──────────────────────────
        if getattr(lead, "handoff_active", False) or lead.conversation_state in (
            "HANDOFF_ACTIVE", "HANDOFF_REQUESTED", "PAUSED"
        ):
            return ArbiterDecision(
                allowed=False,
                status="CANCEL",
                reason="human_handoff_active"
            )

        if getattr(lead, "consultation_requested", False) and (
            followup_type.startswith("INITIAL_")
            or followup_type.startswith("POST_CONVERSATION_")
            or followup_type == "MEMORY"
        ):
            return ArbiterDecision(
                allowed=False,
                status="CANCEL",
                reason="consultation_already_requested"
            )

        # ── 6. Candidate Reply & Active Conversation Check ────────────────────
        # For initial no-reply follow-ups (5m, 30m, 1h, 6h):
        if followup_type.startswith("INITIAL_"):
            # Task T3: Suppress nurture follow-ups when lead sent inbound in last 30m or per-user lock is held
            if getattr(settings, "ENABLE_FOLLOWUP_INBOUND_RACE_GUARD", True):
                last_inbound = getattr(lead, "last_customer_message_at", None)
                if last_inbound:
                    if last_inbound.tzinfo is None:
                        last_inbound = last_inbound.replace(tzinfo=timezone.utc)
                    mins_since = (now - last_inbound).total_seconds() / 60.0
                    window_mins = getattr(settings, "SUPPRESS_NURTURE_INBOUND_WINDOW_MINUTES", 30)
                    if mins_since < window_mins:
                        logger.info(
                            f"NURTURE_FOLLOWUP_SUPPRESSED | lead_id={lead.id} | type={followup_type} | "
                            f"reason=recent_inbound_{mins_since:.1f}m < {window_mins}m"
                        )
                        return ArbiterDecision(
                            allowed=False,
                            status="CANCEL",
                            reason="candidate_recently_active_inbound"
                        )

            if getattr(settings, "ENABLE_FOLLOWUP_USER_LOCK_CHECK", True):
                from app.utils.lock_manager import DBLockManager
                user_phone = (lead.phone or "").strip()
                if user_phone and DBLockManager.is_locked(db, f"lock:user:{user_phone}"):
                    logger.info(
                        f"NURTURE_FOLLOWUP_SUPPRESSED | lead_id={lead.id} | type={followup_type} | "
                        f"reason=user_lock_held"
                    )
                    return ArbiterDecision(
                        allowed=False,
                        status="DEFER",
                        reason="user_lock_held_in_flight",
                        next_eligible_at=now + timedelta(minutes=5)
                    )

            # CRITICAL GATE: Sequence can only run if initial welcome WhatsApp was authoritatively delivered
            greeting_anchored = bool(getattr(lead, "greeting_sent_at", None) or getattr(lead, "greeting_delivered_at", None))
            greeting_delivered = bool(getattr(lead, "welcome_whatsapp_sent", False) or getattr(lead, "greeting_delivered_at", None))
            if (
                not greeting_delivered
                or not greeting_anchored
                or getattr(lead, "whatsapp_status", "") in ("FAILED", "DEAD_LETTER")
            ):
                reason = "greeting_delivery_failed" if getattr(lead, "whatsapp_status", "") in ("FAILED", "DEAD_LETTER") else "welcome_greeting_not_sent"
                return ArbiterDecision(
                    allowed=False,
                    status="CANCEL",
                    reason=reason,
                )

            from app.services.onboarding_workflow import OnboardingWorkflow
            has_reply, reply_reason = OnboardingWorkflow.has_incoming_conversation_or_reply(db, lead)
            if has_reply:
                return ArbiterDecision(
                    allowed=False,
                    status="CANCEL",
                    reason=reply_reason or "candidate_already_replied",
                )

            # Check if sequence was stopped
            if getattr(lead, "initial_followup_sequence_stopped", False):
                stop_reason = str(getattr(lead, "sequence_stop_reason", "") or "")
                from app.services.followup_scheduler import classify_stop_reason
                normalized_reason, is_terminal = classify_stop_reason(stop_reason, lead)
                if not is_terminal and greeting_delivered:
                    lead.initial_followup_sequence_stopped = False
                    lead.sequence_stop_reason = None
                    try:
                        db.commit()
                    except Exception:
                        pass
                else:
                    return ArbiterDecision(
                        allowed=False,
                        status="CANCEL",
                        reason=f"initial_sequence_already_stopped_{normalized_reason or stop_reason or 'unknown'}"
                    )

            # Terminal states or active conversation / reply checks stop initial follow-ups
            if lead.conversation_state in ("CONSULTATION", "ENROLLED", "COMPLETED", "ACTIVE_CONVERSATION", "REPLIED") or current_status == "replied":
                reason = (
                    "candidate_already_replied"
                    if (lead.conversation_state in ("ACTIVE_CONVERSATION", "REPLIED") or current_status == "replied")
                    else "candidate_already_reached_terminal_state"
                )
                return ArbiterDecision(
                    allowed=False,
                    status="CANCEL",
                    reason=reason
                )

            greeting_anchor = getattr(lead, "greeting_delivered_at", None) or getattr(lead, "greeting_sent_at", None)
            if greeting_anchor is not None:
                if greeting_anchor.tzinfo is None:
                    greeting_anchor = greeting_anchor.replace(tzinfo=timezone.utc)
                inbound_conv = (
                    db.query(models.Conversation)
                    .filter(
                        models.Conversation.lead_id == lead.id,
                        models.Conversation.direction.in_(["incoming", "inbound"]),
                        models.Conversation.timestamp > greeting_anchor,
                    )
                    .first()
                )
                if isinstance(inbound_conv, models.Conversation):
                    return ArbiterDecision(
                        allowed=False,
                        status="CANCEL",
                        reason="candidate_already_replied"
                    )

        # For post-conversation consultant follow-ups (15m, 1h):
        if followup_type.startswith("POST_CONVERSATION_"):
            if getattr(lead, "post_conversation_followup_stopped", False):
                return ArbiterDecision(
                    allowed=False,
                    status="CANCEL",
                    reason="post_conversation_sequence_stopped"
                )

            if lead.conversation_state in ("ACTIVE_CONVERSATION", "HANDOFF_ACTIVE", "HANDOFF_REQUESTED", "CONSULTATION", "PAUSED"):
                return ArbiterDecision(
                    allowed=False,
                    status="CANCEL",
                    reason="conversation_currently_active_or_handoff"
                )

            # Require real prior candidate interaction
            has_prior_interaction = (
                lead.last_customer_message_at is not None
                or db.query(models.Conversation).filter(
                    models.Conversation.lead_id == lead.id,
                    models.Conversation.direction == "incoming"
                ).first() is not None
            )
            if not has_prior_interaction:
                return ArbiterDecision(
                    allowed=False,
                    status="CANCEL",
                    reason="no_prior_candidate_interaction"
                )

            # If candidate sent an inbound message after conversation stopped
            conv_stopped = getattr(lead, "conversation_stopped_at", None)
            last_cust_msg = getattr(lead, "last_customer_message_at", None)
            if conv_stopped and last_cust_msg:
                if conv_stopped.tzinfo is None:
                    conv_stopped = conv_stopped.replace(tzinfo=timezone.utc)
                if last_cust_msg.tzinfo is None:
                    last_cust_msg = last_cust_msg.replace(tzinfo=timezone.utc)
                if last_cust_msg > conv_stopped:
                    return ArbiterDecision(
                        allowed=False,
                        status="CANCEL",
                        reason="candidate_replied_after_conversation_stopped"
                    )

        # ── 7. Concurrent Follow-Up Processing Check ─────────────────────────
        if schedule_id:
            other_processing = (
                db.query(models.LeadFollowupSchedule)
                .filter(
                    models.LeadFollowupSchedule.lead_id == lead_id,
                    models.LeadFollowupSchedule.id != schedule_id,
                    models.LeadFollowupSchedule.status == "PROCESSING",
                    models.LeadFollowupSchedule.locked_until > now,
                )
                .first()
            )
            if isinstance(other_processing, models.LeadFollowupSchedule):
                return ArbiterDecision(
                    allowed=False,
                    status="DEFER",
                    reason="another_followup_currently_processing",
                    next_eligible_at=now + timedelta(minutes=5)
                )

        # ── 8. Proactive Message Cooldown ─────────────────────────────────────
        cooldown_mins = getattr(settings, "PROACTIVE_MESSAGE_COOLDOWN_MINUTES", 15)
        if followup_type == "INITIAL_5M":
            # For 5m follow-up, enforce a 3-minute minimum floor after greeting/proactive send
            min_cooldown_seconds = 180
        elif followup_type in ("INITIAL_30M", "POST_CONVERSATION_15M"):
            min_cooldown_seconds = 600  # 10-minute floor
        else:
            min_cooldown_seconds = cooldown_mins * 60

        last_proactive = getattr(lead, "last_proactive_message_at", None)
        if last_proactive:
            if last_proactive.tzinfo is None:
                last_proactive = last_proactive.replace(tzinfo=timezone.utc)
            elapsed_seconds = (now - last_proactive).total_seconds()

            # Only enforce cooldown if the last message was very recent (< min_cooldown_seconds)
            if elapsed_seconds < min_cooldown_seconds:
                remaining_cooldown = min_cooldown_seconds - elapsed_seconds
                defer_slot = next_business_hour_slot(now + timedelta(seconds=remaining_cooldown))
                return ArbiterDecision(
                    allowed=False,
                    status="DEFER",
                    reason=f"proactive_cooldown_active_{int(remaining_cooldown)}s_remaining",
                    next_eligible_at=defer_slot
                )

        # ── 9. Business Hours Gate (09:00:00 <= IST < 22:00:00) ───────────────
        if not is_business_hours(now):
            next_slot = next_business_hour_slot(now)
            return ArbiterDecision(
                allowed=False,
                status="DEFER",
                reason="outside_business_hours",
                next_eligible_at=next_slot
            )

        # ── 10. WhatsApp Customer Service Window (24h) Check ──────────────────
        if followup_type.startswith("INITIAL_"):
            from app.services.whatsapp_client import get_whatsapp_client
            wa_client = get_whatsapp_client()
            if not wa_client.is_session_window_open(lead):
                recheck_slot = now + timedelta(minutes=getattr(settings, "FOLLOWUP_RECHECK_INTERVAL_MINUTES", 5))
                return ArbiterDecision(
                    allowed=False,
                    status="DEFER",
                    reason="whatsapp_session_window_closed",
                    next_eligible_at=recheck_slot,
                )

        # ── All Checks Passed ─────────────────────────────────────────────────
        return ArbiterDecision(
            allowed=True,
            status="ALLOW",
            reason="all_eligibility_checks_passed"
        )
