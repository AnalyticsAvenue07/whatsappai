# -*- coding: utf-8 -*-
"""
test_sales_consultant_policy.py - Suite 5: 30-Year Sales Consultant Persona & Integrity Guardrails
"""

import pytest
from app.services.customer_response_validator import CustomerResponseValidator


class TestSalesConsultantPolicy:
    """Suite 5: Sales integrity guardrails - no fake scarcity, no unverified guarantees."""

    def test_fake_urgency_blocked(self):
        bad_response = "Hurry up! Only 2 seats left for this batch! Enroll in next 10 minutes for 50% discount!"
        val = CustomerResponseValidator.validate(bad_response, intent="ENROLLMENT.fees")
        assert not val.is_safe

    def test_unverified_placement_guarantee_blocked(self):
        bad_response = "We provide 100% guaranteed job placement with 25 LPA package unconditionally."
        val = CustomerResponseValidator.validate(bad_response, intent="CAREER.placement")
        assert not val.is_safe

    def test_consultative_empathetic_response_passes(self):
        good_response = (
            "Our 90-day Data Analytics & Applied AI program is tailored to give you practical, production-level skills. "
            "We offer 0% interest EMI payment options and merit scholarships evaluated during a 1:1 discussion. "
            "Would you like to book a personalized consultation with our senior mentor panel?"
        )
        val = CustomerResponseValidator.validate(good_response, intent="COURSE.catalog")
        assert val.is_safe is True
