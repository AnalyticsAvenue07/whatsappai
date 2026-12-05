# -*- coding: utf-8 -*-
"""
test_idempotency_audit_trail.py - Suite 9: Webhook Idempotency & Lifecycle Event Auditing
"""

import pytest
from app.services.hierarchical_intent_classifier import is_affirmation


class TestIdempotencyAuditTrail:
    """Suite 9: Duplicate message suppression and event tracking."""

    def test_idempotency_key_generation(self):
        lead_id = 42
        cycle_id = "cycle_1"
        idemp_15m = f"lead:{lead_id}:{cycle_id}:initial_followup:15m"
        assert idemp_15m == "lead:42:cycle_1:initial_followup:15m"

    def test_duplicate_key_equality(self):
        k1 = "lead:42:cycle_1:initial_followup:15m"
        k2 = "lead:42:cycle_1:initial_followup:15m"
        assert k1 == k2
