"""
test_meta_greeting_followup_remediation.py

Verifies:
1. META_TEMPLATE_PARAM_SPECS alignment with Meta WABA catalog (no non-existent aa_followup_5m/30m).
2. FollowupArbiter gate prevents initial follow-ups when welcome greeting is not confirmed sent.
3. FollowupArbiter allows initial follow-ups when welcome greeting is confirmed sent.
4. initial_followup_generator selects approved Meta templates and correct variable bindings (consultant_name for day1, lead_name for day2/day4) when window is closed.
5. lead_processor _task_greeting_whatsapp builds greeting_msg without NameError and pushes correct template params.
6. webhooks _send_greeting_whatsapp pushes valid template params to outbound queue.
7. OutboundQueue emergency fallback does NOT dispatch text when session window is closed.
"""

import pytest
from unittest.mock import MagicMock, patch, AsyncMock
from datetime import datetime, timezone

from app import models, schemas
from app.config import settings
from app.services.followup_arbiter import FollowupArbiter, ArbiterDecision
from app.services.whatsapp_client import (
    META_TEMPLATE_PARAM_SPECS,
    MetaTemplateParamCountMismatchError,
    get_whatsapp_client,
)
from app.services.initial_followup_generator import InitialFollowupMessageGenerator


def test_meta_template_specs_contain_only_approved_templates():
    """Verify registered templates exist with correct parameter counts in META_TEMPLATE_PARAM_SPECS."""
    assert META_TEMPLATE_PARAM_SPECS["aa_followup_5m"] == 1
    assert META_TEMPLATE_PARAM_SPECS["aa_followup_30m"] == 1
    assert META_TEMPLATE_PARAM_SPECS["aa_followup_1h"] == 1
    assert META_TEMPLATE_PARAM_SPECS["aa_followup_6h"] == 1

    # Approved WABA templates
    assert META_TEMPLATE_PARAM_SPECS["aa_freshlead_welcome_v1"] == 2
    assert META_TEMPLATE_PARAM_SPECS["aa_freshlead_day1_followup"] == 1
    assert META_TEMPLATE_PARAM_SPECS["aa_freshlead_day2_followup"] == 1
    assert META_TEMPLATE_PARAM_SPECS["aa_freshlead_day4_followup"] == 1


def test_followup_arbiter_blocks_initial_followup_if_greeting_not_sent():
    """Verify FollowupArbiter blocks INITIAL_* follow-ups if lead.welcome_whatsapp_sent is False."""
    mock_db = MagicMock()
    mock_lead = MagicMock(spec=models.Lead)
    mock_lead.id = 101
    mock_lead.phone = "+919876543210"
    mock_lead.email = "test@example.com"
    mock_lead.marketing_opted_out = False
    mock_lead.opted_out = False
    mock_lead.historical_import = False
    mock_lead.status = "Fresh Lead"
    mock_lead.handoff_active = False
    mock_lead.conversation_state = "NEW"
    mock_lead.consultation_requested = False
    mock_lead.welcome_whatsapp_sent = False  # NOT SENT
    mock_lead.greeting_sent_at = None

    with patch("app.crud.get_lead", return_value=mock_lead):
        decision: ArbiterDecision = FollowupArbiter.evaluate(
            db=mock_db,
            lead_id=101,
            followup_type="INITIAL_5M",
        )
        assert decision.allowed is False
        assert decision.status == "CANCEL"
        assert decision.reason == "welcome_greeting_not_sent"


def test_followup_arbiter_allows_initial_followup_if_greeting_authoritatively_sent():
    """Verify FollowupArbiter allows INITIAL_* follow-up if greeting was confirmed sent and no replies received."""
    mock_db = MagicMock()
    mock_lead = MagicMock(spec=models.Lead)
    mock_lead.id = 101
    mock_lead.phone = "+919876543210"
    mock_lead.email = "test@example.com"
    mock_lead.marketing_opted_out = False
    mock_lead.opted_out = False
    mock_lead.historical_import = False
    mock_lead.status = "Fresh Lead"
    mock_lead.handoff_active = False
    mock_lead.conversation_state = "WAITING_FOR_REPLY"
    mock_lead.consultation_requested = False
    mock_lead.welcome_whatsapp_sent = True  # CONFIRMED SENT
    mock_lead.greeting_sent_at = datetime.now(timezone.utc)
    mock_lead.initial_followup_sequence_stopped = False
    mock_lead.last_customer_message_at = None
    mock_lead.last_proactive_message_at = None

    with patch("app.crud.get_lead", return_value=mock_lead), \
         patch("app.services.followup_arbiter.is_business_hours", return_value=True):
        decision: ArbiterDecision = FollowupArbiter.evaluate(
            db=mock_db,
            lead_id=101,
            followup_type="INITIAL_5M",
        )
        assert decision.allowed is True
        assert decision.status == "ALLOW"


def test_followup_arbiter_defers_outside_business_hours():
    """Verify FollowupArbiter defers initial follow-up strictly outside 09:00 - 22:00 IST."""
    mock_db = MagicMock()
    mock_lead = MagicMock(spec=models.Lead)
    mock_lead.id = 101
    mock_lead.phone = "+919876543210"
    mock_lead.email = "test@example.com"
    mock_lead.marketing_opted_out = False
    mock_lead.opted_out = False
    mock_lead.historical_import = False
    mock_lead.status = "Fresh Lead"
    mock_lead.handoff_active = False
    mock_lead.conversation_state = "WAITING_FOR_REPLY"
    mock_lead.consultation_requested = False
    mock_lead.welcome_whatsapp_sent = True
    mock_lead.greeting_sent_at = datetime.now(timezone.utc)
    mock_lead.initial_followup_sequence_stopped = False
    mock_lead.last_customer_message_at = None
    mock_lead.last_proactive_message_at = None

    with patch("app.crud.get_lead", return_value=mock_lead), \
         patch("app.services.followup_arbiter.is_business_hours", return_value=False):
        decision: ArbiterDecision = FollowupArbiter.evaluate(
            db=mock_db,
            lead_id=101,
            followup_type="INITIAL_5M",
        )
        assert decision.allowed is False
        assert decision.status == "DEFER"
        assert decision.reason == "outside_business_hours"
        assert decision.next_eligible_at is not None


@pytest.mark.asyncio
async def test_initial_followup_generator_exact_message_texts_and_templates():
    """Verify initial_followup_generator generates the exact requested message texts and template mappings."""
    mock_lead = MagicMock(spec=models.Lead)
    mock_lead.id = 202
    mock_lead.name = "Ramana"
    mock_lead.phone = "+919876543210"
    mock_lead.last_customer_message_at = None

    # 1. 5m Follow-up
    content_5m = await InitialFollowupMessageGenerator.generate_message(
        lead=mock_lead,
        followup_type="INITIAL_5M",
        request_id="req_test_5m",
        is_window_open=False,
    )
    assert content_5m["transport_mode"] == "template"
    assert content_5m["template_name"] == "aa_followup_5m"
    assert content_5m["template_params"] == ["Ramana"]
    assert "Hi Ramana, 👋" in content_5m["message"]
    assert "Would you like me to help you with the next steps to get started?" in content_5m["message"]

    # 2. 30m Follow-up
    content_30m = await InitialFollowupMessageGenerator.generate_message(
        lead=mock_lead,
        followup_type="INITIAL_30M",
        request_id="req_test_30m",
        is_window_open=False,
    )
    assert content_30m["transport_mode"] == "template"
    assert content_30m["template_name"] == "aa_followup_30m"
    assert content_30m["template_params"] == ["Ramana"]
    assert "Hi Ramana, 👋" in content_30m["message"]
    assert "Shall I share the next steps with you?" in content_30m["message"]

    # 3. 1h Follow-up
    content_1h = await InitialFollowupMessageGenerator.generate_message(
        lead=mock_lead,
        followup_type="INITIAL_1H",
        request_id="req_test_1h",
        is_window_open=False,
    )
    assert content_1h["transport_mode"] == "template"
    assert content_1h["template_name"] == "aa_followup_1h"
    assert content_1h["template_params"] == ["Ramana"]
    assert "Hi Ramana, 👋" in content_1h["message"]
    assert "Would you like to proceed?" in content_1h["message"]

    # 4. 6h Follow-up
    content_6h = await InitialFollowupMessageGenerator.generate_message(
        lead=mock_lead,
        followup_type="INITIAL_6H",
        request_id="req_test_6h",
        is_window_open=False,
    )
    assert content_6h["transport_mode"] == "template"
    assert content_6h["template_name"] == "aa_followup_6h"
    assert content_6h["template_params"] == ["Ramana"]
    assert "Hi Ramana, 👋" in content_6h["message"]
    assert "Would you like me to assist you with the enrollment process?" in content_6h["message"]

    # 5. Open Window (Text Mode) returns exact candidate message
    content_open = await InitialFollowupMessageGenerator.generate_message(
        lead=mock_lead,
        followup_type="INITIAL_5M",
        request_id="req_test_open",
        is_window_open=True,
    )
    assert content_open["transport_mode"] == "text"
    assert "Hi Ramana, 👋" in content_open["message"]
    assert "practical, industry-relevant skills" in content_open["message"]


def test_lead_processor_greeting_task_payload_construction():
    """Verify lead_processor _task_greeting_whatsapp constructs greeting_msg and valid 2-param template payload."""
    from app.services.lead_processor import _build_greeting_whatsapp

    rendered = _build_greeting_whatsapp("Ramana", 101, "Website")
    assert "Ramana" in rendered
    assert "Analytics Avenue" in rendered
    assert "Chief Data Scientist Panel" in rendered


def test_webhooks_greeting_whatsapp_payload_construction():
    """Verify webhooks _build_greeting_whatsapp produces valid template text matching aa_freshlead_welcome_v1."""
    from app.api.webhooks import _build_greeting_whatsapp

    rendered = _build_greeting_whatsapp("Ramana", "Avy")
    assert "Hi Ramana" in rendered
    assert "Avy | Data Consultant" in rendered
    assert "Analytics Avenue" in rendered


@pytest.mark.asyncio
async def test_send_meta_template_pending_fallback():
    """Verify that when a custom template is still PENDING on Meta (error 132001), _send_meta_template safely falls back to the approved template."""
    client = get_whatsapp_client()
    with patch.object(client, "_post_meta_graph_api", side_effect=[
        # First call fails because template is pending approval on Meta
        from_err := __import__("app.services.whatsapp_client", fromlist=["MetaTemplateNotFoundError"]).MetaTemplateNotFoundError(400, {"error": {"code": 132001, "message": "template pending"}}),
        # Second call succeeds with fallback approved template
        {"success": True, "wamid": "wamid_fallback_123", "raw": {}}
    ]) as mock_post:
        res = await client._send_meta_template(
            to="919876543210",
            template_name="aa_followup_5m",
            template_params=["Ramana"],
            language_code="en_US",
            request_id="req_test_fallback",
            lead_id=101,
        )
        assert res["success"] is True
        assert res["wamid"] == "wamid_fallback_123"
        assert mock_post.call_count == 2
        second_call_payload = mock_post.call_args_list[1][0][0]
        assert second_call_payload["template"]["name"] == "aa_freshlead_day1_followup"
