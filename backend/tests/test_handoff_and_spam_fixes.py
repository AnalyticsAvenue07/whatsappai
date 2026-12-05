import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

from app.models import Lead
from app.services.email_classifier import EmailClassifier, EmailCategory
from app.services.notification_eligibility import NotificationEligibility
from app.services.handoff_lifecycle import HandoffLifecycle, HandoffExpiryScanner

@pytest.fixture
def anyio_backend():
    return 'asyncio'

def test_email_classifier():
    # 1. Customer Inquiry (should pass)
    customer_email = {
        "sender_email": "student@gmail.com",
        "subject": "Inquiry about Data Analytics Program",
        "body": "Hi, I am interested in enrolling in the Data Analytics class. What are the fees and duration?",
    }
    cat, conf, reason = EmailClassifier.classify(customer_email)
    assert cat == EmailCategory.CUSTOMER_INQUIRY
    assert conf >= 0.8

    # 2. OOO / Auto-Reply
    ooo_email = {
        "sender_email": "advisor@analyticsavenue.in",
        "subject": "Out of office: Re: Admissions Inquiry",
        "body": "Thank you for your email. I am currently out of office on vacation and will return tomorrow.",
        "auto-submitted": "auto-replied",
    }
    cat, conf, reason = EmailClassifier.classify(ooo_email)
    assert cat == EmailCategory.AUTO_REPLY

    # 3. Google Cloud newsletter / billing
    gcp_email = {
        "sender_email": "billing@google.com",
        "subject": "Google Cloud Platform Invoice Available",
        "body": "Your monthly Google Cloud billing invoice is now ready for view. Total charged is $12.50.",
    }
    cat, conf, reason = EmailClassifier.classify(gcp_email)
    assert cat == EmailCategory.SYSTEM_NOTIFICATION

    # 4. Naukri / Recruitment campaign
    recruitment_email = {
        "sender_email": "campaigns@naukri.com",
        "subject": "New Job Matches for Your Profile",
        "body": "Hi Candidate, check out these new job openings. Unsubscribe from this mailing list.",
    }
    cat, conf, reason = EmailClassifier.classify(recruitment_email)
    assert cat == EmailCategory.RECRUITMENT_CAMPAIGN

    # 5. Generic newsletter with List-Unsubscribe header
    newsletter_email = {
        "sender_email": "news@medium.com",
        "subject": "Weekly Tech Insights",
        "body": "Here are some top articles for you. Click here to unsubscribe.",
        "list-unsubscribe": "<https://medium.com/unsubscribe/12345>",
    }
    cat, conf, reason = EmailClassifier.classify(newsletter_email)
    assert cat == EmailCategory.NEWSLETTER

    # 6. Verification OTP code
    otp_email = {
        "sender_email": "no-reply@auth.analyticsavenue.com",
        "subject": "Your Verification Code",
        "body": "Your OTP code is 482910. Enter this code to verify your identity.",
    }
    cat, conf, reason = EmailClassifier.classify(otp_email)
    assert cat == EmailCategory.VERIFICATION_OTP


def test_notification_eligibility():
    # Email channel isolated
    eligible, reason = NotificationEligibility.is_eligible(lead=None, channel="email", notification_type="pipeline_failure")
    assert not eligible
    assert "email" in reason.lower()

    # WhatsApp candidate-facing failure is eligible
    lead = Lead(name="Jane Doe", phone="919876543211", conversation_state="ACTIVE_CONVERSATION")
    eligible, reason = NotificationEligibility.is_eligible(lead=lead, channel="whatsapp", notification_type="pipeline_failure", failure_reason="qa_grounding_failed")
    assert eligible

    # Spam category isolated
    eligible, reason = NotificationEligibility.is_eligible(lead=lead, channel="whatsapp", intent="newsletter")
    assert not eligible

    # Internal test accounts isolated
    test_lead = Lead(name="Test Account", phone="919999912345", conversation_state="ACTIVE_CONVERSATION")
    eligible, reason = NotificationEligibility.is_eligible(lead=test_lead, channel="whatsapp", notification_type="handoff_alert")
    assert not eligible


def test_handoff_lifecycle_db_transitions():
    db = MagicMock()
    lead = Lead(
        id=42,
        name="Alex Smith",
        phone="919876543212",
        conversation_state="ACTIVE_CONVERSATION",
        handoff_active=False
    )
    
    # Mock crud methods
    with patch("app.crud.get_lead", return_value=lead), \
         patch("app.crud.complete_handoff") as mock_complete, \
         patch("app.crud.expire_handoff") as mock_expire:
         
        # Test completion
        HandoffLifecycle.complete(db, lead, "test_req_1")
        mock_complete.assert_called_once_with(db, 42)
        
        # Test expiration
        lead.handoff_started_at = datetime.now(tz=timezone.utc) - timedelta(hours=5)
        HandoffLifecycle.expire(db, lead, "test_req_2")
        mock_expire.assert_called_once_with(db, 42)


@pytest.mark.anyio
async def test_handoff_expiry_scanner():
    db = MagicMock()
    expired_lead = Lead(
        id=99,
        name="Stuck Lead",
        phone="919876543213",
        handoff_active=True,
        handoff_started_at=datetime.now(tz=timezone.utc) - timedelta(hours=6),
        conversation_state="HANDOFF_ACTIVE"
    )
    
    # Mock database session query results
    db.query.return_value.filter.return_value.all.return_value = [expired_lead]
    
    with patch("app.services.handoff_lifecycle.SessionLocal", return_value=db), \
         patch("app.services.handoff_lifecycle.HandoffLifecycle.expire") as mock_lifecycle_expire:
         
        await HandoffExpiryScanner.scan_once()
        mock_lifecycle_expire.assert_called_once()
        # Ensure lead is expired and state resets
        assert mock_lifecycle_expire.call_args[0][1].id == 99
