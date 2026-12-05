import logging
from typing import Optional, Tuple
from app.models import Lead

logger = logging.getLogger(__name__)

class NotificationEligibility:
    """
    Validates eligibility of CRM updates and consultant alerts
    to filter out spam, newsletters, automated messages, and non-actionable failures.
    """

    @classmethod
    def is_eligible(
        cls,
        lead: Optional[Lead],
        channel: str,
        intent: Optional[str] = None,
        category: Optional[str] = None,
        notification_type: str = "handoff_alert",
        failure_reason: Optional[str] = None
    ) -> Tuple[bool, str]:
        """
        Main gatekeeper for WhatsApp consultant notifications.
        
        Returns:
            (is_eligible: bool, reason_description: str)
        """
        # 1. Source Isolation & Routing Policy
        # Email pipeline alerts should NOT automatically trigger WhatsApp notifications
        if channel == "email":
            # Allow email notifications if it's a genuine active lead and the action is direct consultation booking
            if lead and getattr(lead, "conversation_state", "") == "CONSULTATION" and notification_type == "consultation":
                logger.info(
                    f"[NOTIFICATION_ELIGIBILITY] ALLOWED | lead_id={lead.id} | channel=email | "
                    f"reason=genuine_active_consultation_request"
                )
                return True, "Genuine consultation request from active email lead"
            
            # Reject email pipeline alerts on WhatsApp CRM Group
            return False, f"Source channel is email. Silently isolated from WhatsApp CRM group. Type: {notification_type}"

        # 2. Check Lead context if available
        if lead:
            lead_name = (lead.name or "").lower()
            lead_phone = lead.phone or ""
            lead_source = (lead.source or "").lower()
            lead_state = getattr(lead, "conversation_state", "NEW")

            # Validate Lead type: Skip internal test accounts or system placeholders
            # Matches: name contains 'test' or name is a known test pattern
            # AND phone starts with known test prefixes (9199999xxx or similar)
            _TEST_PHONE_PREFIXES = ("9199999", "9191999", "919000000", "0000000000", "1111111111")
            is_test_name = any(t in lead_name for t in ("test", "dummy", "sample", "debug", "bot"))
            is_test_phone = any(lead_phone.startswith(pfx) for pfx in _TEST_PHONE_PREFIXES)
            if is_test_name and is_test_phone:
                return False, "Lead is classified as internal testing account"

            # Check if the lead was flagged as spam/unwanted previously
            lead_data = lead.data or {}
            if lead_data.get("is_spam") or lead_data.get("unsubscribed"):
                return False, "Lead has been flagged as spam or unsubscribed"

            # Check if lead name / email indicates system/automated emails
            system_patterns = ["no-reply", "noreply", "notification", "billing", "careers", "jobs", "support", "system", "monitoring"]
            if any(p in lead_name for p in system_patterns) or (lead.email and any(p in lead.email.lower() for p in system_patterns)):
                return False, "Lead name/email indicates system or automated notifications"

        # 3. Intent & Category Spam Classification
        spam_keywords = {
            "spam", "newsletter", "promotional", "verification_otp", "system_alert",
            "advertisement", "transactional", "verification", "otp", "auto_reply",
            "internal_email", "html_template", "marketing", "recruitment_campaign",
            "html_template_only", "system_notification"
        }

        if intent and intent.lower() in spam_keywords:
            return False, f"Message classified as noise/spam intent: {intent}"

        if category and category.lower() in spam_keywords:
            return False, f"Message classified as noise/spam category: {category}"

        # 4. Pipeline Failure Policy Check
        # Only notify consultants about customer-facing, actionable pipeline errors.
        # PRODUCTION POLICY: QA failures, retrieval failures, reasoning leaks, timeouts,
        # and other internal errors are NEVER actionable for CRM group notification.
        if notification_type == "pipeline_failure":
            if not failure_reason:
                return False, "Pipeline failure lacks detailed reason context"
            
            # Non-actionable or internal system failures — must NEVER reach CRM group:
            non_actionable_failures = [
                "validation_deflection",           # AI validation deflection
                "spam_detected",                   # Spam classification
                "transient_dns_retry",             # Transient connectivity issues
                "rate_limit_exceeded",             # Inbound rate limiter
                # PRODUCTION POLICY (added): internal pipeline failures must be silently handled
                "qa_grounding_or_quality_failed",  # QA validation failure
                "pipeline_retrieval_failed",       # RAG/retrieval failure
                "reasoning_leak",                  # Model reasoning leak
                "timeout",                         # Request timeout
                "rate_limit",                      # Groq/LLM rate limit
                "model_error",                     # LLM error
                "rag_failure",                     # FAISS/BM25 failure
                "retrieval_failed",                # Generic retrieval failure
            ]
            if any(f in failure_reason.lower() for f in non_actionable_failures):
                return False, f"Pipeline failure is non-actionable or internal (suppressed from CRM group): {failure_reason}"

        # 5. Intent Validation
        # For consultation alerts, the sales decision / consultation request itself is authoritative.
        # Never suppress an explicit consultation request because the informational classifier selected an unrelated sub-intent.
        if notification_type == "consultation":
            return True, "Eligible for consultation notification (sales decision authorized)"

        return True, "Eligible for notification"
