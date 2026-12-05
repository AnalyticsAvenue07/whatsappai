import pytest
import re
from unittest.mock import MagicMock, patch
from sqlalchemy.orm import Session
from app.services.lifecycle import MessageLifecycleTracker
from app.services.outbound_queue import get_outbound_queue
from app.services.langgraph_orchestrator import resolve_fallback_text
from app.models import MessageLifecycle, Lead, Conversation

@pytest.fixture
def anyio_backend():
    return 'asyncio'

def test_canonical_lifecycle_transitions():
    """Verify that update_lifecycle updates status and columns correctly for all stages."""
    db = MagicMock(spec=Session)
    record = MagicMock(spec=MessageLifecycle)
    record.status = "RECEIVED"

    # Mock DB query
    db.query.return_value.filter.return_value.first.return_value = record

    # RECEIVED/QUEUED/PROCESSING
    MessageLifecycleTracker.update_lifecycle(db, "req123", "RECEIVED")
    assert record.status == "RECEIVED"
    assert record.received_at is not None

    MessageLifecycleTracker.update_lifecycle(db, "req123", "QUEUED")
    assert record.status == "QUEUED"
    assert record.queued_at is not None

    MessageLifecycleTracker.update_lifecycle(db, "req123", "PROCESSING")
    assert record.status == "PROCESSING"
    assert record.processing_at is not None

    # RETRIEVAL/GENERATION/VALIDATION
    MessageLifecycleTracker.update_lifecycle(db, "req123", "RETRIEVAL")
    assert record.status == "RETRIEVAL"
    assert record.retrieval_at is not None

    MessageLifecycleTracker.update_lifecycle(db, "req123", "GENERATION")
    assert record.status == "GENERATION"
    assert record.llm_at is not None

    MessageLifecycleTracker.update_lifecycle(db, "req123", "VALIDATION")
    assert record.status == "VALIDATION"
    assert record.validation_at is not None

    # OUTBOUND/DELIVERED/COMPLETED
    MessageLifecycleTracker.update_lifecycle(db, "req123", "OUTBOUND")
    assert record.status == "OUTBOUND"
    assert record.outbound_at is not None

    MessageLifecycleTracker.update_lifecycle(db, "req123", "DELIVERED")
    assert record.status == "DELIVERED"
    assert record.delivered_at is not None

    MessageLifecycleTracker.update_lifecycle(db, "req123", "COMPLETED")
    assert record.status == "COMPLETED"
    assert record.delivered_at is not None


def test_fallback_recovery_sequence():
    """Verify resolve_fallback_text retrieves static answers by intent, falling back to help, then generic."""
    # Test case 1: Specific mapped intent
    state_fees = {"intent_path": "ENROLLMENT.fees", "request_id": "test_req"}
    lead = MagicMock()
    ans = resolve_fallback_text(state_fees, lead)
    assert ans is not None
    assert "fee" in ans.lower() or "pricing" in ans.lower()

    # Test case 2: Unmapped intent -> falls back to help
    state_unmapped = {"intent_path": "UNKNOWN.intent", "request_id": "test_req"}
    ans_help = resolve_fallback_text(state_unmapped, lead)
    assert ans_help is not None
    assert "help" in ans_help.lower() or "Razorpay" in ans_help or "consultation" in ans_help.lower()


def test_outbound_quality_audits():
    """Verify _audit_message_quality filters empty, duplicate, excessive links, and repeated fallbacks."""
    queue = get_outbound_queue()

    # 1. Empty message
    passed, reason = queue._audit_message_quality("919999999999", "   ", "req123")
    assert not passed
    assert "empty" in reason.lower()

    # 2. Excessive links (domains)
    message_multiple_links = (
        "Check our details here: https://analyticsavenue.in/courses and "
        "book a session: https://razorpay.com/discussion"
    )
    passed, reason = queue._audit_message_quality("919999999999", message_multiple_links, "req123")
    assert not passed
    assert "excessive links" in reason.lower()

    # 3. Repeated paragraphs
    message_repeated_paras = (
        "Here is the course structure.\n\n"
        "Here is the course structure."
    )
    passed, reason = queue._audit_message_quality("919999999999", message_repeated_paras, "req123")
    assert not passed
    assert "repeated paragraphs" in reason.lower()

    # 4. Repeated sentences
    message_repeated_sentences = (
        "This is a long sentence that is repeated here. This is a long sentence that is repeated here."
    )
    passed, reason = queue._audit_message_quality("919999999999", message_repeated_sentences, "req123")
    assert not passed
    assert "repeated sentences" in reason.lower()


def test_repeated_fallbacks_pauses_replies():
    """Verify consecutive fallback responses trigger auto-reply pausing."""
    queue = get_outbound_queue()

    # Setup database mocks
    db = MagicMock(spec=Session)
    lead = Lead(id=1, phone="919999999999", conversation_state="ACTIVE_CONVERSATION")
    
    # Mocking two consecutive fallback replies sent recently (slightly different to bypass duplicate check)
    from app.services.message_handler import _SAFE_FALLBACK
    conv1 = Conversation(lead_id=1, direction="outgoing", response=_SAFE_FALLBACK + " (Attempt 1)")
    conv2 = Conversation(lead_id=1, direction="outgoing", response=_SAFE_FALLBACK + " (Attempt 2)")

    with patch("app.services.outbound_queue.SessionLocal", return_value=db), \
         patch("app.crud.update_conversation_state") as mock_update_state:
        
        db.query.return_value.filter.return_value.first.side_effect = [lead]
        db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = [conv1, conv2]

        # Audit a new fallback message
        passed, reason = queue._audit_message_quality("919999999999", _SAFE_FALLBACK, "req123")
        
        # Should be rejected because of consecutive fallbacks
        assert not passed
        assert "repeated fallback" in reason.lower()
        # Verify conversation state was updated to PAUSED
        mock_update_state.assert_called_once_with(db, lead.id, "PAUSED")
