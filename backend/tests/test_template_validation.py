import pytest
from app.services.whatsapp_templates import (
    PIPELINE_TEMPLATES,
    extract_template_params_for_lead,
    validate_template_contract
)
from app.services.whatsapp_client import META_TEMPLATE_PARAM_SPECS


class MockLead:
    def __init__(self, name="John Doe", phone="919876543210", lead_id=101):
        self.name = name
        self.phone = phone
        self.id = lead_id
        self.data = {}


def test_meta_template_param_count_integrity():
    lead = MockLead()

    for key, config in PIPELINE_TEMPLATES.items():
        meta_name = config["meta_template_name"]
        expected_vars = config.get("variables", [])
        extracted_params = extract_template_params_for_lead(key, lead)

        assert len(extracted_params) == len(expected_vars), (
            f"Param count mismatch for pipeline template '{key}': "
            f"expected {len(expected_vars)} ({expected_vars}), extracted {len(extracted_params)} ({extracted_params})"
        )

        if meta_name in META_TEMPLATE_PARAM_SPECS:
            meta_expected = META_TEMPLATE_PARAM_SPECS[meta_name]
            assert len(extracted_params) == meta_expected, (
                f"Meta specification mismatch for '{meta_name}': "
                f"Meta expects {meta_expected}, but extracted {len(extracted_params)}"
            )


def test_welcome_template_two_parameters():
    lead = MockLead(name="Deepak Raj", phone="917550279838", lead_id=42)
    params = extract_template_params_for_lead("fresh_lead_welcome", lead)

    assert len(params) == 2
    assert params[0] == "Deepak Raj"
    assert isinstance(params[1], str) and len(params[1]) > 0


def test_validate_template_contract():
    assert validate_template_contract("fresh_lead_day_2", "fresh_lead_day_4") is True
    assert validate_template_contract("fresh_lead_day_1", "won_onboarding") is False
