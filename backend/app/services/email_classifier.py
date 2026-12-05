import logging
import re
from enum import Enum
from typing import Dict, Any, Tuple

logger = logging.getLogger(__name__)

class EmailCategory(str, Enum):
    CUSTOMER_INQUIRY = "customer_inquiry"
    NEWSLETTER = "newsletter"
    MARKETING = "marketing"
    TRANSACTIONAL = "transactional"
    VERIFICATION_OTP = "verification_otp"
    SYSTEM_NOTIFICATION = "system_notification"
    AUTO_REPLY = "auto_reply"
    RECRUITMENT_CAMPAIGN = "recruitment_campaign"
    HTML_TEMPLATE_ONLY = "html_template_only"
    SPAM = "spam"
    UNKNOWN = "unknown"

class EmailClassifier:
    """
    Lightweight, high-performance rule-based email classifier.
    Analyzes sender headers, subject lines, body patterns, and metadata.
    Avoids LLM latency and cost for early-stage screening.
    """

    # Sender domains or prefixes matching newsletters/marketing/billing/system
    SPAM_SENDER_PATTERNS = [
        re.compile(r"^(noreply|no-reply|notifications|alert|info|billing|marketing|news|newsletter|careers|jobs|team|support|system|monitoring|status)@", re.IGNORECASE),
        re.compile(r"@(googlecloud|naukri|linkedin|github|facebook|twitter|instagram|aws|amazon|digitalocean|medium|devpost|hashnode|slack|zoom|microsoft|heroku|render|vercel|netlify|stripmail|sendgrid|mailchimp|hubspot|salesforce)\.", re.IGNORECASE)
    ]

    # Subject keywords for various non-customer categories
    SUBJECT_PATTERNS = {
        EmailCategory.VERIFICATION_OTP: re.compile(
            r"\b(otp|verification|verify|one time password|code|confirm|activation|passcode)\b", re.IGNORECASE
        ),
        EmailCategory.SYSTEM_NOTIFICATION: re.compile(
            r"\b(alert|incident|failed|succeeded|warning|monitoring|downtime|cpu|memory|disk|billing|invoice|receipt|payment|statement|subscription|charged)\b", re.IGNORECASE
        ),
        EmailCategory.RECRUITMENT_CAMPAIGN: re.compile(
            r"\b(naukri|job|career|hiring|recruitment|apply|application|candidate|cv|resume|interview|assessment)\b", re.IGNORECASE
        ),
        EmailCategory.NEWSLETTER: re.compile(
            r"\b(newsletter|digest|weekly|monthly|bulletin|roundup|update|read|blog|article|insights|trends)\b", re.IGNORECASE
        ),
        EmailCategory.MARKETING: re.compile(
            r"\b(discount|offer|promo|sale|coupon|deal|pricing|free|save|off|marketing|advertising|campaign|join us|webinar|event|gift|voucher)\b", re.IGNORECASE
        ),
        EmailCategory.AUTO_REPLY: re.compile(
            r"^(out of office|ooo|autoreply|auto-reply|vacation response|undeliverable|returned mail|delivery status notification|failure notice)", re.IGNORECASE
        )
    }

    # Body pattern keywords for various categories
    BODY_PATTERNS = {
        EmailCategory.VERIFICATION_OTP: re.compile(
            r"\b(otp|verification code|verify your|security code|one-time password|confirm your email)\b", re.IGNORECASE
        ),
        EmailCategory.NEWSLETTER: re.compile(
            r"\b(unsubscribe|view in browser|read online|weekly update|monthly update|privacy policy|manage preferences)\b", re.IGNORECASE
        ),
        EmailCategory.MARKETING: re.compile(
            r"\b(unsubscribe|click here|limited time|discount code|shop now|special offer|promotional message)\b", re.IGNORECASE
        ),
        EmailCategory.SYSTEM_NOTIFICATION: re.compile(
            r"\b(billing details|payment was|your invoice|your account|aws|google cloud|service alert|monitoring system|automatic charge)\b", re.IGNORECASE
        )
    }

    @classmethod
    def classify(cls, email_data: Dict[str, Any]) -> Tuple[EmailCategory, float, str]:
        """
        Classifies an inbound email based on headers, sender, subject, and body content.
        
        Returns:
            (EmailCategory, confidence_score, classification_reason)
        """
        sender_email = email_data.get("sender_email", "").strip().lower()
        subject = email_data.get("subject", "").strip()
        body = email_data.get("body", "").strip()
        references = email_data.get("references", "")
        in_reply_to = email_data.get("in_reply_to", "")

        # 0. Thread safety check: if it is a reply/reference to our own emails, let it pass
        # (unless it's an auto-reply or bounce)
        is_thread_response = bool(references or in_reply_to)

        # 1. Check RFC Auto-Submitted Headers
        # (Typically standard for auto-generated messages, system notifications, or auto-responses)
        headers_lower = {k.lower(): str(v).lower() for k, v in email_data.items()}
        precedence = headers_lower.get("precedence", "")
        auto_submitted = headers_lower.get("auto-submitted", "")
        list_id = headers_lower.get("list-id", "")
        list_unsubscribe = headers_lower.get("list-unsubscribe", "")

        if auto_submitted and auto_submitted != "no":
            # Auto-replies or auto-generated notifications
            if "vacation" in body.lower() or "out of office" in body.lower() or "ooo" in subject.lower():
                return EmailCategory.AUTO_REPLY, 0.95, "Auto-Submitted header and vacation/OOO keywords detected"
            return EmailCategory.SYSTEM_NOTIFICATION, 0.85, f"Auto-Submitted header detected: {auto_submitted}"

        if precedence in ("bulk", "junk", "list"):
            return EmailCategory.NEWSLETTER, 0.90, f"Precedence header is '{precedence}'"

        if list_id or list_unsubscribe:
            return EmailCategory.NEWSLETTER, 0.95, "Mailing list headers (List-Id / List-Unsubscribe) detected"

        # 2. Analyze Subject Line
        for category, pattern in cls.SUBJECT_PATTERNS.items():
            if pattern.search(subject):
                # If it's a thread response, we should be careful with OTP / Marketing classifications
                # but newsletters/system alerts are usually not human responses.
                if is_thread_response and category in (EmailCategory.MARKETING, EmailCategory.VERIFICATION_OTP):
                    continue
                return category, 0.90, f"Subject keyword pattern matched for {category.value}"

        # 3. Analyze Sender Address
        for pattern in cls.SPAM_SENDER_PATTERNS:
            if pattern.search(sender_email):
                # Sender matches system/no-reply or known automated domain.
                # Let's verify context.
                # If there are job keywords, categorize as RECRUITMENT_CAMPAIGN.
                if "naukri" in sender_email or "career" in sender_email or "job" in sender_email:
                    return EmailCategory.RECRUITMENT_CAMPAIGN, 0.95, f"Sender matches recruitment domain/prefix: {sender_email}"
                if "billing" in sender_email or "invoice" in sender_email or "status" in sender_email:
                    return EmailCategory.SYSTEM_NOTIFICATION, 0.90, f"Sender matches system/billing prefix: {sender_email}"
                if "newsletter" in sender_email or "news" in sender_email:
                    return EmailCategory.NEWSLETTER, 0.90, f"Sender matches newsletter prefix: {sender_email}"
                # Fallback to general system category
                return EmailCategory.SYSTEM_NOTIFICATION, 0.80, f"Automated sender pattern matched: {sender_email}"

        # 4. Analyze Body Keywords & Content
        body_lower = body.lower()
        
        # Check for HTML template traits (e.g. signature containing common automated newsletter footers)
        if "unsubscribe" in body_lower or "manage preferences" in body_lower or "view online" in body_lower:
            # Check if there is recruitment text
            if "naukri" in body_lower or "recruitment" in body_lower or "job description" in body_lower:
                return EmailCategory.RECRUITMENT_CAMPAIGN, 0.90, "Recruitment platform keywords and unsubscribe links in body"
            return EmailCategory.NEWSLETTER, 0.85, "Newsletter footprint (unsubscribe/preferences links) in body"

        for category, pattern in cls.BODY_PATTERNS.items():
            if pattern.search(body):
                if is_thread_response and category in (EmailCategory.MARKETING, EmailCategory.VERIFICATION_OTP):
                    continue
                return category, 0.80, f"Body content keywords matched for {category.value}"

        # 5. Length & Structure Check (e.g. HTML template or automated status message with no business inquiry)
        body_lines = [l.strip() for l in body.split("\n") if l.strip()]
        if len(body_lines) < 2 and not any(w in body_lower for w in ["course", "fee", "program", "duration", "class", "admission", "enroll"]):
            # Very short email without any educational inquiry words
            if re.search(r"^\d{4,8}$", body.strip()):
                return EmailCategory.VERIFICATION_OTP, 0.90, "Body consists only of a numeric code (likely OTP)"
            if "otp" in body_lower or "code" in body_lower:
                return EmailCategory.VERIFICATION_OTP, 0.85, "Short body matches verification code traits"

        # 6. Default to CUSTOMER_INQUIRY or UNKNOWN
        # If it looks like a normal human inquiry, let it pass
        if any(keyword in body_lower for keyword in ["course", "program", "fees", "syllabus", "admission", "duration", "placement", "career", "class", "details"]):
            return EmailCategory.CUSTOMER_INQUIRY, 0.90, "Inquiry keywords matched"

        return EmailCategory.UNKNOWN, 0.50, "No strong classification matches"
