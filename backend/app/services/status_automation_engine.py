"""
Status Automation Engine — Centralized Status-Driven Automation.

Every CRM status transition maps to data-driven automation rules.
Enforces strict idempotency (triggers once per unique status per lead).
Uses Jinja2 templates and maintains timeline audit trail.
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional, Any, List
from dataclasses import dataclass

import jinja2
from sqlalchemy.orm import Session

from app import crud, models, schemas
from app.config import settings
from app.services.email_service import EmailService
from app.services.telecrm_push_service import get_telecrm_push_service
from app.websocket_manager import manager

logger = logging.getLogger(__name__)

# Shared EmailService instance
_email_service = EmailService()

# Jinja2 environment for status email templates
_TEMPLATE_DIR = Path(__file__).resolve().parent.parent.parent / "templates" / "email"
_jinja_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(_TEMPLATE_DIR)),
    autoescape=True,
    trim_blocks=True,
    lstrip_blocks=True,
)


from dataclasses import dataclass, field


@dataclass
class AutomationRule:
    status_key: str
    display_name: str
    send_email: bool
    email_subject: str
    email_template: str
    cta_text: str
    cta_url: str
    description: str
    throttle_hours: Optional[int] = None
    is_terminal: bool = False
    followup_days: List[int] = field(default_factory=list)
    followup_templates: Dict[int, str] = field(default_factory=dict)
    followup_subjects: Dict[int, str] = field(default_factory=dict)


# ── DATA-DRIVEN AUTOMATION RULE REGISTRY ──────────────────────────────────────
# Section 1 Status -> Email Trigger Matrix & 3-Day Follow-Up Sequences
STATUS_AUTOMATION_RULES: Dict[str, AutomationRule] = {
    "fresh": AutomationRule(
        status_key="fresh",
        display_name="Fresh",
        send_email=True,
        email_subject="Welcome to Analytics Avenue, {{ candidate_name }} — Here's What Happens Next",
        email_template="fresh.html",
        cta_text="Explore the Curriculum",
        cta_url="https://analyticsavenue.in",
        description="Welcome & What Happens Next",
        followup_days=[],  # Fresh sequence managed by Awareness & Smart Lead Follow-Up
    ),
    "call not picked": AutomationRule(
        status_key="call not picked",
        display_name="Call Not Picked",
        send_email=True,
        email_subject="Analytics Avenue - Not Interested Closure",
        email_template="call_not_picked.html",
        cta_text="Pick a Time That Works",
        cta_url="https://analyticsavenue.in",
        description="We Tried Reaching You — throttled 48h",
        throttle_hours=48,
        followup_days=[2, 3],
        followup_templates={
            2: "call_not_picked.html",
            3: "call_back_later.html",
        },
        followup_subjects={
            2: "Following Up: Let's Connect at Your Convenience, {{ candidate_name }}",
            3: "Analytics Avenue Consultation & Program Details for {{ candidate_name }}",
        },
    ),
    "call back later": AutomationRule(
        status_key="call back later",
        display_name="Call Back Later",
        send_email=True,
        email_subject="No Rush, {{ candidate_name }} — We'll Call You at a Time That Works",
        email_template="call_back_later.html",
        cta_text="View Program Brochure",
        cta_url="https://edtech.analyticsavenue.in/assets/broucher/nationwide%20program%20Brouchure.pdf",
        description="At Your Convenience callback confirmation",
        followup_days=[1, 2, 3],
        followup_templates={
            1: "call_back_later.html",
            2: "fresh.html",
            3: "presentation_scheduled.html",
        },
        followup_subjects={
            1: "Following Up: Preferred Time for Your Consultation, {{ candidate_name }}",
            2: "Program Curriculum & Career Roadmap | Analytics Avenue",
            3: "Reserve Your 1-on-1 Career Walkthrough, {{ candidate_name }}",
        },
    ),
    "presentation scheduled": AutomationRule(
        status_key="presentation scheduled",
        display_name="Presentation Scheduled",
        send_email=True,
        email_subject="Your Program Walkthrough Is Confirmed, {{ candidate_name }}",
        email_template="presentation_scheduled.html",
        cta_text="Add to Calendar",
        cta_url="https://analyticsavenue.in",
        description="Your Session Is Confirmed walkthrough email",
        followup_days=[1, 2, 3],
        followup_templates={
            1: "presentation_scheduled.html",
            2: "presentation_scheduled.html",
            3: "presentation_scheduled.html",
        },
        followup_subjects={
            1: "Walkthrough Preparation & Key Highlights for {{ candidate_name }}",
            2: "2 Days Reminder: Your Session with Analytics Avenue",
            3: "Tomorrow: Program Walkthrough & Next Steps, {{ candidate_name }}",
        },
    ),
    "presentation done": AutomationRule(
        status_key="presentation done",
        display_name="Presentation Done",
        send_email=True,
        email_subject="Thanks for Joining, {{ candidate_name }} — Here's Your Next Step",
        email_template="presentation_done.html",
        cta_text="Talk to Your Counselor About Enrolling",
        cta_url="https://analyticsavenue.in",
        description="Thanks for Attending — Next Steps high intent email",
        followup_days=[1, 2, 3],
        followup_templates={
            1: "presentation_done.html",
            2: "fee_negotiation.html",
            3: "fee_pending.html",
        },
        followup_subjects={
            1: "Next Steps for Your Enrollment, {{ candidate_name }}",
            2: "Flexible Enrollment Options & Scholarships | Analytics Avenue",
            3: "Reserve Your Seat in the Upcoming Cohort, {{ candidate_name }}",
        },
    ),
    "fee negotiation": AutomationRule(
        status_key="fee negotiation",
        display_name="Fee Negotiation",
        send_email=True,
        email_subject="Flexible Options to Help You Get Started, {{ candidate_name }}",
        email_template="fee_negotiation.html",
        cta_text="Continue the Conversation With Your Counselor",
        cta_url="https://analyticsavenue.in",
        description="Flexible Options without committing to monetary figures",
        followup_days=[1, 2, 3],
        followup_templates={
            1: "fee_negotiation.html",
            2: "fee_issue.html",
            3: "fee_pending.html",
        },
        followup_subjects={
            1: "Flexible Payment Options for {{ candidate_name }}",
            2: "Let's Find the Best Payment Plan for You, {{ candidate_name }}",
            3: "Securing Your Cohort Placement, {{ candidate_name }}",
        },
    ),
    "fee pending": AutomationRule(
        status_key="fee pending",
        display_name="Fee Pending",
        send_email=True,
        email_subject="You're Almost In, {{ candidate_name }} — Complete Your Enrollment",
        email_template="fee_pending.html",
        cta_text="Complete Payment",
        cta_url="https://analyticsavenue.in",
        description="Complete Your Enrollment & fee pending",
        followup_days=[1, 2, 3],
        followup_templates={
            1: "fee_pending.html",
            2: "fee_pending.html",
            3: "fee_issue.html",
        },
        followup_subjects={
            1: "Reminder: Complete Your Enrollment, {{ candidate_name }}",
            2: "Your Seat is Reserved: Complete Payment to Confirm",
            3: "Need Assistance with Enrollment Payment? We're Here to Help",
        },
    ),
    "future prospect": AutomationRule(
        status_key="future prospect",
        display_name="Future Prospect",
        send_email=True,
        email_subject="Thinking It Over? Here's Something Useful in the Meantime, {{ candidate_name }}",
        email_template="future_prospect.html",
        cta_text="Browse Free Resources",
        cta_url="https://analyticsavenue.in",
        description="Long-horizon nurture & value resources",
        followup_days=[1, 2, 3],
        followup_templates={
            1: "future_prospect.html",
            2: "future_prospect.html",
            3: "fresh.html",
        },
        followup_subjects={
            1: "Free Learning Resources & Case Studies for {{ candidate_name }}",
            2: "Industry Insights & Portfolio Strategies | Analytics Avenue",
            3: "Explore Top Data & AI Career Paths with Analytics Avenue",
        },
    ),
    "not interested": AutomationRule(
        status_key="not interested",
        display_name="Not Interested",
        send_email=True,
        email_subject="Thanks for Your Time, {{ candidate_name }}",
        email_template="not_interested.html",
        cta_text="Visit Analytics Avenue",
        cta_url="https://analyticsavenue.in",
        description="Wishing You the Best respectful close",
        is_terminal=True,
        followup_days=[],
    ),
    "wrong number": AutomationRule(
        status_key="wrong number",
        display_name="Wrong Number",
        send_email=False,
        email_subject="",
        email_template="",
        cta_text="",
        cta_url="",
        description="Internal data-hygiene status only — skip and log",
        is_terminal=True,
        followup_days=[],
    ),
    "fee issue": AutomationRule(
        status_key="fee issue",
        display_name="Fee Issue",
        send_email=True,
        email_subject="Let's Resolve This Together, {{ candidate_name }}",
        email_template="fee_issue.html",
        cta_text="Contact Support",
        cta_url="https://wa.me/917550279838",
        description="Support-oriented fee issue resolution",
        followup_days=[1, 2, 3],
        followup_templates={
            1: "fee_issue.html",
            2: "fee_negotiation.html",
            3: "fee_pending.html",
        },
        followup_subjects={
            1: "Resolving Your Enrollment Questions, {{ candidate_name }}",
            2: "Flexible Options to Help You Get Started | Analytics Avenue",
            3: "Final Support Check-In for Your Cohort Enrollment",
        },
    ),
    "won": AutomationRule(
        status_key="won",
        display_name="Won",
        send_email=True,
        email_subject="Analytics Avenue - Welcome Aboard",
        email_template="won.html",
        cta_text="Access Your Onboarding Guide",
        cta_url="https://analyticsavenue.in",
        description="Welcome aboard & onboarding steps",
        is_terminal=True,
        followup_days=[],
    ),
    "payment received": AutomationRule(
        status_key="payment received",
        display_name="Payment Received",
        send_email=True,
        email_subject="Analytics Avenue - Enrollment Confirmed",
        email_template="payment_received.html",
        cta_text="Access Your Learning Portal",
        cta_url="https://analyticsavenue.in",
        description="Payment Received and Enrollment Confirmation email",
        is_terminal=True,
        followup_days=[],
    ),
    "lost": AutomationRule(
        status_key="lost",
        display_name="Lost",
        send_email=True,
        email_subject="Analytics Avenue - Not Interested Closure",
        email_template="lost.html",
        cta_text="Stay Connected",
        cta_url="https://analyticsavenue.in",
        description="Brand-preserving respectful close",
        is_terminal=True,
        followup_days=[],
    ),
    # ── Legacy / Fallback Aliases ──
    "contacted": AutomationRule(
        status_key="contacted",
        display_name="Contacted",
        send_email=True,
        email_subject="Thank You for Connecting with Analytics Avenue",
        email_template="fresh.html",
        cta_text="Schedule Consultation",
        cta_url="https://analyticsavenue.in",
        description="Contact Confirmation Email after initial interaction",
        followup_days=[1, 2, 3],
        followup_templates={
            1: "fresh.html",
            2: "call_back_later.html",
            3: "future_prospect.html",
        },
        followup_subjects={
            1: "Thank You for Connecting | Analytics Avenue",
            2: "Let's Schedule Your Career Consultation, {{ candidate_name }}",
            3: "Valuable Resources for Your Data & AI Journey",
        },
    ),
    "follow-up pending": AutomationRule(
        status_key="follow-up pending",
        display_name="Follow-up Pending",
        send_email=True,
        email_subject="Follow-up: Your Career Roadmap with Analytics Avenue",
        email_template="call_back_later.html",
        cta_text="Connect with Consultant",
        cta_url="https://analyticsavenue.in",
        description="Follow-up Reminder Email with key highlights",
        followup_days=[1, 2, 3],
        followup_templates={
            1: "call_back_later.html",
            2: "fresh.html",
            3: "presentation_scheduled.html",
        },
        followup_subjects={
            1: "Follow-up: Your Career Roadmap with Analytics Avenue",
            2: "Career Roadmap & Program Overview for {{ candidate_name }}",
            3: "Book Your 1-on-1 Consultation Session",
        },
    ),
    "interested": AutomationRule(
        status_key="interested",
        display_name="Interested",
        send_email=True,
        email_subject="Detailed Course Syllabus & Placement Support | Analytics Avenue",
        email_template="fresh.html",
        cta_text="Download Brochure",
        cta_url="https://edtech.analyticsavenue.in/assets/broucher/nationwide%20program%20Brouchure.pdf",
        description="Course Information & Syllabus Email",
        followup_days=[1, 2, 3],
        followup_templates={
            1: "fresh.html",
            2: "presentation_done.html",
            3: "call_back_later.html",
        },
        followup_subjects={
            1: "Detailed Syllabus & Placement Support for {{ candidate_name }}",
            2: "Priority Fast-Track Overview for {{ candidate_name }}",
            3: "Connect with Your Admissions Advisor | Analytics Avenue",
        },
    ),
    "hot": AutomationRule(
        status_key="hot",
        display_name="Hot",
        send_email=True,
        email_subject="Priority Enrollment Option: Analytics Avenue GenAI Cohort",
        email_template="presentation_done.html",
        cta_text="Secure Priority Seat",
        cta_url="https://analyticsavenue.in",
        description="Priority Sales & Fast-track Enrollment Email",
        followup_days=[1, 2, 3],
        followup_templates={
            1: "presentation_done.html",
            2: "fee_pending.html",
            3: "fee_negotiation.html",
        },
        followup_subjects={
            1: "Priority Fast-Track Cohort Option for {{ candidate_name }}",
            2: "Fast-Track Cohort Confirmation for {{ candidate_name }}",
            3: "Priority Grant & Enrollment Deadline, {{ candidate_name }}",
        },
    ),
    "not reachable": AutomationRule(
        status_key="not reachable",
        display_name="Not Reachable",
        send_email=False,
        email_subject="",
        email_template="",
        cta_text="",
        cta_url="",
        description="Not reachable logging only — no email",
        is_terminal=True,
        followup_days=[],
    ),
}


def normalize_status_key(raw_status: Optional[str]) -> str:
    """Normalize status string to registry lookup key."""
    if not raw_status:
        return "fresh"
    clean = raw_status.strip().lower().replace("_", " ")
    if clean.startswith("fresh"):
        return "fresh"
    if "presentation sched" in clean or "demo sched" in clean:
        return "presentation scheduled"
    if "presentation done" in clean or "demo done" in clean:
        return "presentation done"
    if "fee negotiat" in clean:
        return "fee negotiation"
    if "fee pend" in clean:
        return "fee pending"
    if "fee issue" in clean or "fee problem" in clean or "payment issue" in clean:
        return "fee issue"
    if "not interest" in clean:
        return "not interested"
    if "not picked" in clean or "missed" in clean or "call not picked" in clean:
        return "call not picked"
    if "not reachable" in clean:
        return "not reachable"
    if "call back" in clean:
        return "call back later"
    if "wrong" in clean:
        return "wrong number"
    if "future" in clean:
        return "future prospect"
    if "payment received" in clean or "payment_received" in clean or "paid" in clean:
        return "payment received"
    if "won" in clean or "enrolled" in clean:
        return "won"
    if "lost" in clean:
        return "lost"
    if "follow" in clean:
        return "follow-up pending"
    if "interest" in clean:
        return "interested"
    if "hot" in clean:
        return "hot"
    if "contact" in clean:
        return "contacted"
    return clean


def _safe_create_task(coro):
    """Safely spawn or run background task across async and sync test contexts."""
    try:
        loop = asyncio.get_running_loop()
        return loop.create_task(coro)
    except RuntimeError:
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                return loop.create_task(coro)
            else:
                return loop.run_until_complete(coro)
        except Exception as e:
            logger.warning(f"Could not spawn background task: {e}")
            return None


class StatusAutomationEngine:
    """
    Centralized Engine handling lead status transitions, push updates,
    timeline recording, and status-driven email automation.
    """

    @staticmethod
    def process_status_change(
        db: Session,
        lead_id: int,
        new_status: str,
        source: str = "telecrm",
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Process a status transition for a lead.

        Supports Scenario A (TeleCRM -> Backend) and Scenario B (App UI -> Backend -> TeleCRM).

        Returns sync summary dict.
        """
        lead = crud.get_lead(db, lead_id)
        if not lead:
            logger.error(f"STATUS_SYNC_FAILED | reason=lead_not_found | lead_id={lead_id}")
            return {"success": False, "error": "Lead not found"}

        old_status = lead.status or "Fresh"
        now_utc = datetime.now(tz=timezone.utc)
        status_key = normalize_status_key(new_status)
        rule = STATUS_AUTOMATION_RULES.get(status_key)

        is_identical = old_status.strip().lower() == new_status.strip().lower()

        # ── STATUS CHANGE & COOLDOWN DETECTION ────────────────────────────────
        # For throttled statuses (e.g. Call Not Picked), check if 48h cooldown allows re-send
        if is_identical:
            if rule and rule.throttle_hours and rule.send_email and lead.email:
                campaign_tag = f"status_{status_key}"
                sent_record = crud.get_sent_email(db, lead.id, campaign_type=campaign_tag, template_version="1.0")
                last_sent_at = (sent_record.sent_at if sent_record else None) or lead.last_status_email_sent_at
                if last_sent_at:
                    if last_sent_at.tzinfo is None:
                        last_sent_at = last_sent_at.replace(tzinfo=timezone.utc)
                    elapsed = now_utc - last_sent_at
                    if elapsed < timedelta(hours=rule.throttle_hours):
                        rem_hours = rule.throttle_hours - (elapsed.total_seconds() / 3600.0)
                        logger.info(
                            f"STATUS_SYNC_SKIPPED | reason=cooldown_active | lead_id={lead_id} | "
                            f"status={new_status!r} | hours_remaining={rem_hours:.2f}"
                        )
                        return {
                            "success": True,
                            "lead_id": lead_id,
                            "old_status": old_status,
                            "new_status": new_status,
                            "status_changed": False,
                            "telecrm_synced": False,
                            "email_triggered": False,
                            "reason": "cooldown_active",
                        }
            else:
                logger.info(
                    f"STATUS_SYNC_SKIPPED | reason=identical_status | lead_id={lead_id} | "
                    f"status={new_status!r} | source={source}"
                )
                return {
                    "success": True,
                    "lead_id": lead_id,
                    "old_status": old_status,
                    "new_status": new_status,
                    "status_changed": False,
                    "telecrm_synced": False,
                    "email_triggered": False,
                }

        logger.info(
            f"STATUS_CHANGED | lead_id={lead_id} | old_status={old_status!r} | "
            f"new_status={new_status!r} | source={source} | telecrm_id={lead.lead_id}"
        )

        # Update DB lead fields
        lead.status = new_status
        lead.status_updated_at = now_utc
        lead.status_source = source
        lead.last_synced_at = now_utc
        lead.status_version = (lead.status_version or 0) + 1
        db.commit()
        db.refresh(lead)

        status_slug = status_key.replace(" ", "_")

        # ── CANCEL OBSOLETE FOLLOW-UPS ON STATUS CHANGE ────────────────────────
        if rule and rule.is_terminal:
            try:
                crud.cancel_all_lead_followup_sequences(
                    db=db,
                    lead_id=lead.id,
                    reason=f"terminal_status_{status_slug}"
                )
                from app.services.onboarding_workflow import OnboardingWorkflow
                OnboardingWorkflow.on_followups_stopped_or_completed(
                    db,
                    lead,
                    reason=f"closed_status_{status_slug}",
                    channel="crm",
                )
                db.commit()
                logger.info(
                    f"ALL_FOLLOWUP_SEQUENCES_CANCELLED | lead_id={lead.id} | "
                    f"reason=terminal_status_{status_slug}"
                )
            except Exception as term_err:
                logger.warning(f"Error cancelling all sequences on terminal status: {term_err}")
        else:
            # Cancel prior status-specific follow-ups
            try:
                crud.cancel_lead_status_followups(
                    db=db,
                    lead_id=lead.id,
                    reason=f"status_changed_to_{status_slug}"
                )
            except Exception as stat_err:
                logger.warning(f"Error cancelling prior status followups: {stat_err}")

            # Cancel initial 5m/30m/1h/6h follow-ups if moving away from fresh
            if status_key != "fresh":
                try:
                    from app.services.followup_scheduler import FollowupScheduler
                    FollowupScheduler.cancel_initial_followups(
                        db=db,
                        lead_id=lead.id,
                        reason=f"status_changed_to_{status_slug}"
                    )
                except Exception as can_err:
                    logger.warning(f"Error cancelling initial followups on status change: {can_err}")

        # ── TIMELINE EVENT: STATUS_CHANGED ──────────
        timeline_msg = f"Status changed from '{old_status}' to '{new_status}' (Source: {source})"
        if reason:
            timeline_msg += f" - Note: {reason}"

        crud.create_initial_communication_event(
            db,
            lead_id=lead.id,
            channel="crm_group",
            message_type="STATUS_CHANGED",
            recipient=lead.phone or lead.email or "system",
            message=timeline_msg,
            delivery_status="COMPLETED",
            template_name=f"status_change_{status_slug}",
            message_version="1.0",
            priority=2,
        )

        # ── SCENARIO B: App UI -> TeleCRM Push Update ──────────────────────────
        telecrm_synced = False
        if source == "app_ui":
            lead.telecrm_push_pending = True
            db.commit()

            _safe_create_task(
                StatusAutomationEngine._async_push_to_telecrm(
                    lead.id, lead.phone or "", new_status, lead.name or "", lead.email or ""
                )
            )
            telecrm_synced = True

        # ── EMAIL AUTOMATION TRIGGER (DAY 0 IMMEDIATE EMAIL) ───────────────────
        email_triggered = False
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.info(
                f"AUTOMATION_SKIPPED | reason=outbound_automation_disabled | "
                f"lead_id={lead.id} | status_key={status_key}"
            )
        elif rule and rule.send_email and lead.email:
            from app.services.consent_service import evaluate_lead_consent
            consent_res = evaluate_lead_consent(db, lead, "email", lead_id=lead.id)
            if not consent_res.allowed or getattr(lead, "historical_import", False):
                supp_reason = "historical_import" if getattr(lead, "historical_import", False) else consent_res.reason
                logger.info(
                    f"AUTOMATION_SKIPPED | reason={supp_reason} | lead_id={lead.id} | "
                    f"status_key={status_key}"
                )
            else:
                campaign_tag = f"status_{status_slug}"
                is_distinct_transition = normalize_status_key(old_status) != status_key

                already_sent = False

                # Special case for Fresh: Skip status email if welcome email has already been sent
                if status_key == "fresh":
                    if (
                        lead.welcome_email_sent
                        or crud.has_sent_email(db, lead.id, "welcome", "2.0")
                        or crud.has_sent_email(db, lead.id, "status_fresh", "1.0")
                    ):
                        already_sent = True
                elif rule.throttle_hours:
                    # Throttled status (Call Not Picked): allow once per distinct transition;
                    # on repeated consecutive attempts, enforce 48h cooldown
                    sent_record = crud.get_sent_email(db, lead.id, campaign_type=campaign_tag, template_version="1.0")
                    if sent_record and not is_distinct_transition:
                        last_sent_at = sent_record.sent_at or lead.last_status_email_sent_at
                        if last_sent_at:
                            if last_sent_at.tzinfo is None:
                                last_sent_at = last_sent_at.replace(tzinfo=timezone.utc)
                            elapsed = now_utc - last_sent_at
                            if elapsed < timedelta(hours=rule.throttle_hours):
                                already_sent = True
                                rem_hours = rule.throttle_hours - (elapsed.total_seconds() / 3600.0)
                                logger.info(
                                    f"AUTOMATION_SKIPPED | reason=cooldown_active | lead_id={lead.id} | "
                                    f"status_key={status_key} | hours_remaining={rem_hours:.2f}"
                                )
                else:
                    already_sent = crud.has_sent_email(db, lead.id, campaign_type=campaign_tag, template_version="1.0")

                if already_sent:
                    logger.info(
                        f"AUTOMATION_SKIPPED | reason=already_sent | lead_id={lead.id} | "
                        f"status_key={status_key}"
                    )
                else:
                    email_triggered = True
                    # Record / update idempotency timestamp immediately
                    crud.update_or_record_sent_email(db, lead.id, campaign_type=campaign_tag, template_version="1.0")

                    # Dynamic subject rendering for timeline event
                    try:
                        subject_tmpl = _jinja_env.from_string(rule.email_subject)
                        queued_subject = subject_tmpl.render(
                            candidate_name=lead.name or "Learner",
                            first_name=(lead.name.split()[0] if lead.name else "Learner"),
                        )
                    except Exception:
                        queued_subject = rule.email_subject.replace("{{ candidate_name }}", lead.name or "Learner")

                    # Create timeline event STATUS_EMAIL_QUEUED
                    comm_ev = crud.create_initial_communication_event(
                        db,
                        lead_id=lead.id,
                        channel="email",
                        message_type="STATUS_EMAIL_QUEUED",
                        recipient=lead.email,
                        subject=queued_subject,
                        message=f"Queued automation email for status '{new_status}'",
                        delivery_status="QUEUED",
                        template_name=rule.email_template,
                        message_version="1.0",
                        priority=2,
                    )

                    # Dispatch background task to send the status email
                    _safe_create_task(
                        StatusAutomationEngine._async_send_status_email(
                            lead_id=lead.id,
                            status_key=status_key,
                            rule=rule,
                            comm_event_id=comm_ev.id if comm_ev else None,
                        )
                    )

        elif rule and not rule.send_email:
            logger.info(
                f"AUTOMATION_SKIPPED | reason=no_email_required_for_status | "
                f"lead_id={lead.id} | status_key={status_key}"
            )

        # ── SCHEDULE 3-DAY STATUS EMAIL FOLLOW-UP SEQUENCE ────────────────────
        # For non-terminal active statuses, schedule Day 1, Day 2, Day 3 follow-ups
        status_followups_scheduled = 0
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.info(
                f"STATUS_FOLLOWUPS_SKIPPED | reason=outbound_automation_disabled | "
                f"lead_id={lead.id} | status_key={status_key}"
            )
        elif not (rule and rule.is_terminal) and rule and rule.followup_days and lead.email:
            from app.services.consent_service import evaluate_lead_consent
            followup_consent = evaluate_lead_consent(db, lead, "email", lead_id=lead.id)
            if not followup_consent.allowed or getattr(lead, "historical_import", False):
                logger.info(
                    f"STATUS_FOLLOWUPS_SKIPPED | reason={followup_consent.reason} | "
                    f"lead_id={lead.id} | status_key={status_key}"
                )
            else:
                from app.services.business_hours import next_business_hour_slot
                for day in rule.followup_days:
                    target_dt = now_utc + timedelta(days=day)
                    slot_dt = next_business_hour_slot(target_dt)
                    tmpl_key = rule.followup_templates.get(day, rule.email_template)
                    idemp_key = f"lead:{lead.id}:status:{status_slug}:day_{day}:v{lead.status_version}"

                    row = crud.create_followup_schedule(
                        db=db,
                        lead_id=lead.id,
                        followup_type=f"STATUS_EMAIL_DAY_{day}",
                        scheduled_at=slot_dt,
                        idempotency_key=idemp_key,
                        template_key=tmpl_key,
                    )
                    if row:
                        status_followups_scheduled += 1
                        logger.info(
                            f"STATUS_FOLLOWUP_SCHEDULED | lead_id={lead.id} | status={status_key} | "
                        f"day={day} | scheduled_at={slot_dt.isoformat()} | idemp_key={idemp_key}"
                    )

        # ── WHATSAPP META TEMPLATE AUTOMATION TRIGGER ─────────────────────────
        # Automatically send approved Meta WhatsApp templates for matching CRM statuses
        # Enforces historical cutoff (past leads are skipped)
        STATUS_WHATSAPP_TEMPLATE_MAP = {
            "call not picked": "call_not_picked",
            "presentation scheduled": "presentation_schedule_day_1",
            "fee pending": "fee_pending_reminder",
            "fee negotiation": "fee_pending_reminder",
            "fee issue": "fee_pending_reminder",
            "won": "won_onboarding",
            "payment received": "won_onboarding",
        }

        wa_template_key = STATUS_WHATSAPP_TEMPLATE_MAP.get(status_key)
        wa_triggered = False
        if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False):
            logger.info(
                f"STATUS_WHATSAPP_SKIPPED | reason=outbound_automation_disabled | "
                f"lead_id={lead.id} | status_key={status_key}"
            )
        elif wa_template_key and lead.phone and not getattr(lead, "historical_import", False):
            from app.services.whatsapp_templates import enqueue_pipeline_whatsapp_template
            wa_req_id = f"wa_stat_{status_key.replace(' ', '_')}_{lead.id}_{int(now_utc.timestamp())}"
            enqueued, wa_reason = enqueue_pipeline_whatsapp_template(
                db=db,
                lead=lead,
                template_key=wa_template_key,
                extra_data=lead.data if isinstance(lead.data, dict) else {},
                request_id=wa_req_id,
                priority=2,
            )
            wa_triggered = enqueued
            if enqueued:
                logger.info(
                    f"[{wa_req_id}] STATUS_WHATSAPP_ENQUEUED | lead_id={lead.id} | "
                    f"status_key={status_key} | template_key={wa_template_key}"
                )
            else:
                logger.info(
                    f"[{wa_req_id}] STATUS_WHATSAPP_SKIPPED | lead_id={lead.id} | "
                    f"status_key={status_key} | reason={wa_reason}"
                )

        # ── WEBSOCKET BROADCAST ─────────────────────────────────────────────
        ws_payload = {
            "lead_id": lead.id,
            "external_lead_id": lead.lead_id,
            "old_status": old_status,
            "new_status": new_status,
            "source": source,
            "status_updated_at": now_utc.isoformat(),
            "telecrm_synced": telecrm_synced,
            "email_triggered": email_triggered,
            "status_followups_scheduled": status_followups_scheduled,
        }
        _safe_create_task(
            manager.broadcast({
                "type": "STATUS_CHANGED",
                "data": ws_payload
            })
        )
        _safe_create_task(
            manager.broadcast({
                "type": "LEAD_STATUS_UPDATED",
                "data": ws_payload
            })
        )
        _safe_create_task(
            manager.send_lead_update(lead.id, "status_changed", ws_payload)
        )

        return {
            "success": True,
            "lead_id": lead.id,
            "external_lead_id": lead.lead_id,
            "old_status": old_status,
            "new_status": new_status,
            "status_source": source,
            "telecrm_synced": telecrm_synced,
            "email_triggered": email_triggered,
            "status_followups_scheduled": status_followups_scheduled,
            "timeline_updated": True,
            "status_updated_at": now_utc,
        }

    @staticmethod
    async def _async_push_to_telecrm(
        db_lead_id: int, phone: str, new_status: str, name: str, email: str
    ) -> None:
        """Background task to push status update to TeleCRM."""
        push_service = get_telecrm_push_service()
        success = await push_service.update_lead_status(
            phone=phone,
            new_status=new_status,
            name=name,
            email=email,
        )

        from app.database import SessionLocal
        db = SessionLocal()
        try:
            lead = crud.get_lead(db, db_lead_id)
            if lead:
                lead.telecrm_push_pending = False
                if not success:
                    lead.telecrm_push_error = f"Failed to push status update '{new_status}' to TeleCRM"
                else:
                    lead.telecrm_push_error = None
                    lead.last_synced_at = datetime.now(tz=timezone.utc)
                db.commit()
        except Exception as e:
            logger.error(f"TELECRM_PUSH_STATUS_DB_UPDATE_ERROR | lead_id={db_lead_id} | error={e}")
        finally:
            db.close()

    @staticmethod
    async def _async_send_status_email(
        lead_id: int,
        status_key: str,
        rule: AutomationRule,
        comm_event_id: Optional[int] = None,
    ) -> None:
        """
        Background task to construct, render via Jinja2, and deliver status automation email.
        """
        from app.database import SessionLocal
        db = SessionLocal()
        try:
            lead = crud.get_lead(db, lead_id)
            if not lead or not lead.email:
                return

            if not getattr(settings, "OUTBOUND_AUTOMATION_ENABLED", False) or getattr(lead, "historical_import", False):
                if comm_event_id:
                    crud.update_communication_event_status(
                        db, event_id=comm_event_id, delivery_status="SUPPRESSED", failure_reason="outbound_disabled_or_historical"
                    )
                return

            from app.services.consent_service import evaluate_lead_consent
            consent_res = evaluate_lead_consent(db, lead, "email", lead_id=lead.id)
            if not consent_res.allowed or getattr(lead, "handoff_active", False):
                supp_reason = "handoff_active" if getattr(lead, "handoff_active", False) else consent_res.reason
                logger.info(f"STATUS_EMAIL_SUPPRESSED | lead_id={lead.id} | status_key={status_key} | reason={supp_reason}")
                if comm_event_id:
                    crud.update_communication_event_status(
                        db, event_id=comm_event_id, delivery_status="SUPPRESSED", failure_reason=supp_reason
                    )
                return

            lead_name = lead.name or "Learner"
            first_name = lead_name.split()[0] if lead_name and lead_name.strip() else "Learner"

            # Render dynamic subject with Jinja2 if needed
            try:
                subject_tmpl = _jinja_env.from_string(rule.email_subject)
                rendered_subject = subject_tmpl.render(
                    candidate_name=lead_name,
                    first_name=first_name,
                )
            except Exception as e:
                logger.warning(f"Subject template render failed: {e}")
                rendered_subject = (
                    rule.email_subject
                    .replace("{{ candidate_name }}", lead_name)
                    .replace("{{ first_name }}", first_name)
                )

            # Template context
            extra_data = lead.data or {} if isinstance(lead.data, dict) else {}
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
                logger.error(
                    f"JINJA_RENDER_ERROR | template={template_rel_path} | error={tmpl_err}\n"
                    + traceback.format_exc()
                )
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

            # Send via SMTP using EmailService
            outcome_out: dict = {}
            success = await _email_service._send_with_retry(
                to_email=lead.email,
                to_name=lead_name,
                subject=rendered_subject,
                plain_text=plain_text,
                html=full_html,
                event_tag=f"STATUS_EMAIL_{status_key.upper().replace(' ', '_')}",
                template_name=rule.email_template,
                template_version="1.0",
                lead_id=lead.id,
                outcome_out=outcome_out,
            )

            now_utc = datetime.now(tz=timezone.utc)
            if success:
                lead.last_status_email_sent = rendered_subject
                lead.last_status_email_sent_at = now_utc
                db.commit()

                if comm_event_id:
                    crud.update_communication_event_status(
                        db,
                        event_id=comm_event_id,
                        delivery_status="SENT",
                        message=f"Status automation email '{rendered_subject}' delivered to {lead.email}",
                    )

                # Record timeline event: STATUS_EMAIL_SENT
                crud.create_initial_communication_event(
                    db,
                    lead_id=lead.id,
                    channel="email",
                    message_type="STATUS_EMAIL_SENT",
                    recipient=lead.email,
                    subject=rendered_subject,
                    message=f"Sent automation email for status '{rule.display_name}'",
                    delivery_status="SENT",
                    template_name=rule.email_template,
                    message_version="1.0",
                    priority=2,
                )

                logger.info(
                    f"EMAIL_TRIGGERED | lead_id={lead.id} | status={rule.display_name} | "
                    f"template={rule.email_template} | recipient={lead.email}"
                )
            elif outcome_out.get("is_timeout"):
                timeout_reason = str(outcome_out.get("reason") or "smtp_uncertain_timeout")[:500]
                if comm_event_id:
                    crud.update_communication_event_status(
                        db,
                        event_id=comm_event_id,
                        delivery_status="UNCERTAIN_TIMEOUT",
                        message=f"Status automation email ended in uncertain timeout ({timeout_reason})",
                    )
                logger.warning(
                    f"STATUS_AUTOMATION_EMAIL_UNCERTAIN_TIMEOUT | lead_id={lead.id} | "
                    f"status={rule.display_name} | reason={timeout_reason}"
                )
            else:
                if comm_event_id:
                    crud.update_communication_event_status(
                        db,
                        event_id=comm_event_id,
                        delivery_status="FAILED",
                        message=f"Failed to deliver status email to {lead.email}",
                    )

        except Exception as exc:
            logger.error(
                f"STATUS_EMAIL_SEND_EXCEPTION | lead_id={lead_id} | error={exc}\n"
                + traceback.format_exc()
            )
        finally:
            db.close()
