import pytest
from app.services.token_budget import TPMTracker
from app.config import settings

def test_tpm_tracker_selects_primary_when_empty():
    tracker = TPMTracker(limit=8000)
    key_info = tracker.get_available_key(estimated_tokens=500)
    assert key_info is not None
    alias, key = key_info
    assert alias == 'primary'
    assert key == settings.GROQ_API_KEY

def test_tpm_tracker_fails_over_to_fallback_when_primary_near_limit():
    tracker = TPMTracker(limit=8000)
    tracker.record_usage(7300, key_alias='primary')
    
    key_info = tracker.get_available_key(estimated_tokens=500)
    if getattr(settings, 'GROQ_API_KEY_FALLBACK', ''):
        assert key_info is not None
        alias, key = key_info
        assert alias == 'fallback'
        assert key == settings.GROQ_API_KEY_FALLBACK

def test_tpm_tracker_blocks_when_both_keys_full():
    tracker = TPMTracker(limit=8000)
    tracker.record_usage(7300, key_alias='primary')
    tracker.record_usage(7300, key_alias='fallback')
    
    key_info = tracker.get_available_key(estimated_tokens=500)
    assert key_info is None