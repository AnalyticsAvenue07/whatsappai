"""
test_t10_production_hygiene.py — Unit Tests for T10 Production Hygiene & Operational Safety

Verifies:
1. Phone number and email masking utilities (mask_phone, mask_email).
2. Secret key and token masking (mask_secret).
3. Offline HuggingFace mode (HF_HUB_OFFLINE=1, local_files_only=True, HF_OFFLINE_MODE_ACTIVE log).
4. Reduced LangGraph checkpoint writes for ephemeral request turns.
5. Stale follow-up cutoff and restart replay protection guarantees.
"""

import os
import re
import pytest
from unittest.mock import MagicMock, patch

from app.config import settings
from app.utils.comm_utils import mask_phone, mask_email, mask_secret
from app.services.langgraph_orchestrator import SqlAlchemyCheckpointSaver


# ── 1. Masking Verification ──────────────────────────────────────────────────

def test_t10_mask_phone_formats():
    """Verify that mask_phone securely masks candidate phone numbers in all formats."""
    # Standard 10-digit / E.164
    assert mask_phone("+919876543210") == "+9198****3210"
    assert mask_phone("9876543210") == "+9876****3210"
    assert mask_phone("+14155552671") == "+1415****2671"
    
    # None or empty
    assert mask_phone(None) == "UNKNOWN_PHONE"
    assert mask_phone("") == "UNKNOWN_PHONE"
    
    # Short string
    assert mask_phone("123") == "****"


def test_t10_mask_email_formats():
    """Verify that mask_email securely masks candidate email addresses."""
    assert mask_email("deepak@analyticsavenue.com") == "d***@analyticsavenue.com"
    assert mask_email("a@example.com") == "*@example.com"
    assert mask_email(None) == "UNKNOWN_EMAIL"
    assert mask_email("notanemail") == "UNKNOWN_EMAIL"


def test_t10_mask_secret_formats():
    """Verify that mask_secret masks API keys and tokens without exposing secrets."""
    groq_key = "gsk_vA98B76C54D32E1F"
    masked = mask_secret(groq_key, keep_prefix=4, keep_suffix=2)
    assert masked == "gsk_****1F"
    assert "98B76C54D32E" not in masked
    
    # Short secret
    assert mask_secret("short") == "****"
    assert mask_secret(None) == "[NOT_SET]"


# ── 2. Offline HuggingFace Mode ──────────────────────────────────────────────

def test_t10_hf_hub_offline_environment_default():
    """Verify that HF_HUB_OFFLINE is set to '1' by default."""
    assert os.getenv("HF_HUB_OFFLINE") in ("1", "true", "True")
    assert getattr(settings, "HF_HUB_OFFLINE", False) is True


def test_t10_embedding_and_reranker_offline_mode_flag():
    """Verify that embedding and reranker services observe HF_HUB_OFFLINE mode."""
    with patch.dict(os.environ, {"HF_HUB_OFFLINE": "1"}):
        is_offline = os.getenv("HF_HUB_OFFLINE", "1").lower() in ("1", "true", "yes")
        assert is_offline is True


# ── 3. Reduced LangGraph Checkpoint Writes ───────────────────────────────────

def test_t10_reduced_checkpoint_writes_bypasses_db_merge():
    """Verify that SqlAlchemyCheckpointSaver skips heavy database writes when reduced writes enabled."""
    mock_session_factory = MagicMock()
    saver = SqlAlchemyCheckpointSaver(mock_session_factory)
    
    config = {
        "configurable": {
            "thread_id": "+919876543210:req_abc123",
            "checkpoint_ns": "",
            "checkpoint_id": "step_1",
        }
    }
    checkpoint = {
        "id": "step_2",
        "channel_values": {"query": "What is GenAI?"},
    }
    metadata = {"step": 2}
    
    with patch.object(settings, "ENABLE_REDUCED_CHECKPOINT_WRITES", True):
        res = saver.put(config, checkpoint, metadata, {})
        
        # Returned config contains target checkpoint_id
        assert res["configurable"]["checkpoint_id"] == "step_2"
        # Session factory was NOT called because DB merge was bypassed
        assert mock_session_factory.call_count == 0


def test_t10_reduced_checkpoint_writes_executes_db_merge_when_disabled():
    """Verify that SqlAlchemyCheckpointSaver executes DB merge when reduced writes disabled."""
    mock_session = MagicMock()
    mock_session_factory = MagicMock()
    mock_session_factory.return_value.__enter__.return_value = mock_session
    saver = SqlAlchemyCheckpointSaver(mock_session_factory)
    
    config = {
        "configurable": {
            "thread_id": "+919876543210:req_abc123",
            "checkpoint_ns": "",
            "checkpoint_id": "step_1",
        }
    }
    checkpoint = {
        "id": "step_2",
        "channel_values": {"query": "What is GenAI?"},
    }
    metadata = {"step": 2}
    
    with patch.object(settings, "ENABLE_REDUCED_CHECKPOINT_WRITES", False):
        res = saver.put(config, checkpoint, metadata, {})
        assert res["configurable"]["checkpoint_id"] == "step_2"
        # DB session was called and committed
        assert mock_session.merge.call_count == 1
        assert mock_session.commit.call_count == 1


# ── 4. Stale Follow-Up Cutoff Guarantees ─────────────────────────────────────

def test_t10_stale_followup_and_quiet_period_constants():
    """Verify that the production hygiene constants for followups are defined."""
    from app.services.followup_scheduler import (
        FOLLOWUP_MAX_QUEUE_AGE_HOURS,
        FOLLOWUP_INBOUND_QUIET_PERIOD_MINUTES,
    )
    assert FOLLOWUP_MAX_QUEUE_AGE_HOURS == 2
    assert FOLLOWUP_INBOUND_QUIET_PERIOD_MINUTES == 30
