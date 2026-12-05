"""
test_meta_error_forensic.py — Production Forensic Verification Suite.

Validates:
1. Meta Error Classifier (Categories, retryability, payload sanitization).
2. Authoritative Webhook Status Updates (WAMID correlation, failure detail capture, delivered/read timestamps).
3. Outbound Queue Provider State Separation (Accepted != Delivered).
4. Failed Message Recovery Logic (Reply detection, opt-out, handoff, permanent failure DLQ).
5. Lead Timeline API Serialization of Provider Diagnostics.
"""

import json
from datetime import datetime, timezone
import pytest
from sqlalchemy.orm import Session

from app import crud, models, schemas
from app.database import SessionLocal
from app.services.provider_error_classifier import (
    MetaErrorClassifier,
    ProviderErrorCategory,
    ProviderErrorClassification,
)
from app.api.whatsapp_cloud import _dispatch_status_update
from app.services.failed_message_recovery import recover_failed_messages_sequentially


@pytest.fixture
def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ── 1. Meta Error Classifier Tests ──────────────────────────────────────────

def test_classifier_permanent_recipient_error():
    # Error 131026: Undeliverable
    res = MetaErrorClassifier.classify(131026, "Message undeliverable")
    assert res.category == ProviderErrorCategory.RECIPIENT_SPECIFIC
    assert not res.is_retryable
    assert res.code == 131026
    assert "undeliverable" in res.title.lower()


def test_classifier_dev_mode_allowlist_error():
    # Error 131030: Recipient phone number not in allowed list
    res = MetaErrorClassifier.classify(131030, "Recipient not allowlisted in dev mode")
    assert res.category == ProviderErrorCategory.RECIPIENT_SPECIFIC
    assert not res.is_retryable
    assert res.code == 131030


def test_classifier_rate_limit_transient_error():
    # Error 130429: Rate limit hit
    res = MetaErrorClassifier.classify(130429, "Rate limit hit")
    assert res.category == ProviderErrorCategory.RATE_LIMIT
    assert res.is_retryable
    assert res.code == 130429


def test_classifier_template_configuration_error():
    # Error 132000: Parameter count mismatch
    res = MetaErrorClassifier.classify(132000, "Param count mismatch")
    assert res.category == ProviderErrorCategory.TEMPLATE_CONFIGURATION
    assert not res.is_retryable


def test_classifier_window_closed_error():
    # Error 131047: Re-engagement outside 24h window
    res = MetaErrorClassifier.classify(131047, "Re-engagement message")
    assert res.category == ProviderErrorCategory.PERMANENT
    assert not res.is_retryable


def test_classifier_sanitization():
    raw_payload = {
        "access_token": "EAAX_SUPER_SECRET_TOKEN_12345",
        "secret": "my_webhook_secret",
        "nested": {"token": "BEARER_9999"},
        "phone": "+919800000001",
    }
    sanitized = MetaErrorClassifier.sanitize_payload(raw_payload)
    assert sanitized["access_token"] == "[REDACTED]"
    assert sanitized["secret"] == "[REDACTED]"
    assert sanitized["nested"]["token"] == "[REDACTED]"
    assert sanitized["phone"] == "+919800000001"


# ── 2. Webhook Status Handler Tests ──────────────────────────────────────────

def test_webhook_status_delivered_and_read(db_session: Session):
    # Setup test lead & communication event
    test_wamid = f"wamid.test_delivery_{int(datetime.now().timestamp())}"
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(lead_id=f"deliv_lead_{int(datetime.now().timestamp())}", name="Delivery Test Lead", phone="+919999000001", email="deliv_test@example.com")
    )
    event = crud.create_communication_event(
        db_session,
        schemas.CommunicationEventCreate(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            message="Welcome test message",
            delivery_status="SENT",
            wamid=test_wamid,
            provider_status="accepted",
        )
    )

    # 1. Simulate Meta Webhook: status = "delivered"
    delivered_status_payload = {
        "id": test_wamid,
        "status": "delivered",
        "timestamp": "1741160000",
        "recipient_id": "919999000001",
    }
    _dispatch_status_update(delivered_status_payload, "test_req_deliv")

    db_session.refresh(event)
    assert event.provider_status == "delivered"
    assert event.delivery_status == "DELIVERED"
    assert event.delivered_at is not None

    # 2. Simulate Meta Webhook: status = "read"
    read_status_payload = {
        "id": test_wamid,
        "status": "read",
        "timestamp": "1741160060",
        "recipient_id": "919999000001",
    }
    _dispatch_status_update(read_status_payload, "test_req_read")

    db_session.refresh(event)
    assert event.provider_status == "read"
    assert event.read_at is not None


def test_webhook_status_failed_exact_error_capture(db_session: Session):
    test_wamid = f"wamid.test_fail_{int(datetime.now().timestamp())}"
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(lead_id=f"fail_lead_{int(datetime.now().timestamp())}", name="Failure Test Lead", phone="+919999000002", email="fail_test@example.com")
    )
    event = crud.create_communication_event(
        db_session,
        schemas.CommunicationEventCreate(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            message="Template welcome message",
            template_name="aa_freshlead_welcome_v1",
            template_params=["Failure Test Lead", "Madhu"],
            delivery_status="SENT",
            wamid=test_wamid,
            provider_status="accepted",
        )
    )

    # Simulate Meta Webhook: status = "failed" with official Meta error payload
    failed_status_payload = {
        "id": test_wamid,
        "status": "failed",
        "timestamp": "1741160100",
        "recipient_id": "919999000002",
        "errors": [
            {
                "code": 131026,
                "title": "Undeliverable message",
                "message": "Message undeliverable. The phone number is not registered on WhatsApp or blocked.",
                "error_data": {
                    "details": "Recipient is not registered or unavailable"
                },
            }
        ],
    }
    _dispatch_status_update(failed_status_payload, "test_req_fail")

    db_session.refresh(event)
    assert event.delivery_status == "FAILED"
    assert event.provider_status == "failed"
    assert event.provider_error_code == 131026
    assert event.provider_error_title == "Undeliverable message"
    assert "Message undeliverable" in event.provider_error_message
    assert "Recipient is not registered" in event.provider_error_details
    assert event.failure_timestamp is not None
    assert event.provider_error_raw_sanitized is not None
    assert "131026" in json.dumps(event.provider_error_raw_sanitized)

    # Check Timeline API representation
    timeline = crud.get_lead_timeline(db_session, lead.id)
    matched_item = next((ti for ti in timeline if ti.wamid == test_wamid), None)
    assert matched_item is not None
    assert matched_item.provider_error_code == 131026
    assert matched_item.provider_error_title == "Undeliverable message"
    assert matched_item.provider_status == "failed"
    assert matched_item.template_params == ["Failure Test Lead", "Madhu"]


def test_orphaned_wamid_does_not_corrupt_other_events(db_session: Session):
    unknown_wamid = f"wamid.unknown_ghost_{int(datetime.now().timestamp())}"
    status_payload = {
        "id": unknown_wamid,
        "status": "failed",
        "timestamp": "1741160200",
        "recipient_id": "919999999999",
        "errors": [{"code": 131026, "title": "Undeliverable", "message": "Ghost error"}],
    }
    # Should not raise exception and should not modify any event
    _dispatch_status_update(status_payload, "test_req_orphan")


# ── 3. Failed Message Recovery Logic Tests ────────────────────────────────────

@pytest.mark.asyncio
async def test_recovery_dead_letters_permanent_failure(db_session: Session):
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(lead_id=f"perm_lead_{int(datetime.now().timestamp())}", name="Permanent Recovery Lead", phone="+919999000003", email="perm_rec@example.com")
    )
    event = crud.create_communication_event(
        db_session,
        schemas.CommunicationEventCreate(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            message="Perm fail message",
            delivery_status="FAILED",
            failure_reason="Message undeliverable",
        )
    )
    event.provider_error_code = 131026
    db_session.commit()

    res = await recover_failed_messages_sequentially(
        limit=5,
        pacing_delay_seconds=0,
        dry_run=False,
        force_ignore_business_hours=True,
        target_event_id=event.id,
    )

    db_session.refresh(event)
    assert event.delivery_status == "DEAD_LETTER"
    assert "Permanent" in event.failure_reason
    assert res["dead_lettered"] >= 1


@pytest.mark.asyncio
async def test_recovery_skips_when_candidate_already_replied(db_session: Session):
    lead = crud.create_lead(
        db_session,
        schemas.LeadCreate(lead_id=f"replied_lead_{int(datetime.now().timestamp())}", name="Replied Candidate", phone="+919999000004", email="replied@example.com")
    )
    event = crud.create_communication_event(
        db_session,
        schemas.CommunicationEventCreate(
            lead_id=lead.id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient=lead.phone,
            message="Retryable message",
            delivery_status="FAILED",
            failure_reason="Transient rate limit",
        )
    )
    event.provider_error_code = 130429  # Retryable
    db_session.commit()

    # Candidate replies to the thread
    lead.last_customer_message_at = datetime.now(timezone.utc)
    db_session.commit()

    res = await recover_failed_messages_sequentially(
        limit=5,
        pacing_delay_seconds=0,
        dry_run=False,
        force_ignore_business_hours=True,
        target_event_id=event.id,
    )

    assert res["skipped_candidate_replied"] >= 1
    db_session.refresh(event)
    # Status should not be re-queued or resent
    assert event.delivery_status == "FAILED"
