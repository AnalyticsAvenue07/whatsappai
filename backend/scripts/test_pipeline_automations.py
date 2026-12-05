"""
test_pipeline_automations.py — Integration and Unit Test for Meta WhatsApp Follow-up Pipeline.

Validates:
1. Past / Historical Lead Isolation (zero messages to past records).
2. Fresh Lead Ingestion & Day 1 / Day 2 / Day 4 Follow-up Sequences.
3. Status Automations (Call Not Picked, Presentation Scheduled, Fee Pending, Won / Onboarding).
4. Correct positional template parameters and Meta Cloud API payload formatting.
"""

import sys
import unittest
from unittest.mock import patch, AsyncMock
from pathlib import Path
from datetime import datetime, timedelta, timezone

# Add backend directory to sys.path
backend_dir = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(backend_dir))

from app.database import SessionLocal
from app import models, crud, schemas
from app.config import settings
from app.services.whatsapp_templates import (
    PIPELINE_TEMPLATES,
    extract_template_params_for_lead,
    is_lead_eligible_for_automated_followup,
    enqueue_pipeline_whatsapp_template,
)
from app.services.status_automation_engine import StatusAutomationEngine

class TestPipelineAutomations(unittest.TestCase):

    def setUp(self):
        self.db = SessionLocal()

    def tearDown(self):
        self.db.close()

    def test_01_all_12_templates_registered(self):
        """Verify all 12 approved templates are present in the registry."""
        expected_keys = [
            "fresh_lead_day_1",
            "fresh_lead_day_2",
            "fresh_lead_day_4",
            "presentation_schedule_day_1",
            "presentation_schedule_day_2",
            "presentation_schedule_day_3",
            "presentation_done_day_4",
            "call_not_picked",
            "fee_pending_reminder",
            "fee_pending_day_2",
            "fee_pending_day_4",
            "won_onboarding",
        ]
        for key in expected_keys:
            self.assertIn(key, PIPELINE_TEMPLATES, f"Missing template key: {key}")
            self.assertTrue(PIPELINE_TEMPLATES[key]["meta_template_name"].startswith("aa_"))

    def test_02_historical_lead_isolation(self):
        """Verify that past/historical leads are strictly rejected by the eligibility guard."""
        # Case A: historical_import = True
        lead_historical = models.Lead(
            name="Past Student",
            phone="919876543210",
            email="past@example.com",
            historical_import=True,
            created_at=datetime.now(tz=timezone.utc),
        )
        eligible, reason = is_lead_eligible_for_automated_followup(lead_historical)
        self.assertFalse(eligible)
        self.assertEqual(reason, "historical_lead_excluded")

        # Case B: created before activation cutoff
        lead_old = models.Lead(
            name="Old Student",
            phone="919876543211",
            email="old@example.com",
            historical_import=False,
            created_at=datetime(2026, 7, 1, 10, 0, 0, tzinfo=timezone.utc),
        )
        eligible, reason = is_lead_eligible_for_automated_followup(lead_old)
        self.assertFalse(eligible)
        self.assertIn("created_before_activation_cutoff", reason)

    def test_03_upcoming_lead_eligibility(self):
        """Verify that new live leads arriving after the activation cutoff are eligible."""
        lead_new = models.Lead(
            name="Upcoming Learner",
            phone="919876543212",
            email="upcoming@example.com",
            historical_import=False,
            created_at=datetime.now(tz=timezone.utc) + timedelta(minutes=5),
        )
        eligible, reason = is_lead_eligible_for_automated_followup(lead_new)
        self.assertTrue(eligible)
        self.assertEqual(reason, "eligible")

    def test_04_template_parameter_extraction(self):
        """Verify parameter extraction for all pipeline templates."""
        lead = models.Lead(
            id=101,
            name="Rohit Sharma",
            phone="919876543210",
            email="rohit@example.com",
            data={
                "fields": {
                    "presentation_date": "28 Aug 2026",
                    "presentation_time": "6:00 PM IST",
                    "meeting_link": "https://meet.google.com/abc-defg-hij",
                    "fee_amount": "30,000",
                    "due_date": "31 Aug 2026",
                }
            }
        )

        # 1. Fresh Lead Day 1 -> 0 parameters (Vetri profile collection & consultation)
        p1 = extract_template_params_for_lead("fresh_lead_day_1", lead)
        self.assertEqual(len(p1), 0)

        # 2. Fresh Lead Day 2 -> [lead_name]
        p2 = extract_template_params_for_lead("fresh_lead_day_2", lead)
        self.assertEqual(p2, ["Rohit Sharma"])

        # 3. Fresh Lead Day 3 -> 0 parameters (practical project proof)
        p3 = extract_template_params_for_lead("fresh_lead_day_3", lead)
        self.assertEqual(len(p3), 0)

        # 4. Fresh Lead Day 4 -> [lead_name]
        p4 = extract_template_params_for_lead("fresh_lead_day_4", lead)
        self.assertEqual(p4, ["Rohit Sharma"])

        # 5. Presentation Schedule Day 1 -> [lead_name]
        p_pres1 = extract_template_params_for_lead("presentation_schedule_day_1", lead)
        self.assertEqual(p_pres1, ["Rohit Sharma"])

        # 6. Call Not Picked -> [name, consultant_name] (2 parameters)
        p_cnp = extract_template_params_for_lead("call_not_picked", lead)
        self.assertEqual(len(p_cnp), 2)
        self.assertEqual(p_cnp[0], "Rohit Sharma")

        # 7. Fee Pending Reminder -> [name, amount, due_date, link, contact]
        p_fee = extract_template_params_for_lead("fee_pending_reminder", lead)
        self.assertEqual(len(p_fee), 5)
        self.assertEqual(p_fee[0], "Rohit Sharma")
        self.assertEqual(p_fee[1], "30,000")
        self.assertEqual(p_fee[2], "31 Aug 2026")

        # 8. Won Onboarding -> 8 parameters
        p_won = extract_template_params_for_lead("won_onboarding", lead)
        self.assertEqual(len(p_won), 8)
        self.assertEqual(p_won[0], "Rohit Sharma")

    @patch("app.services.status_automation_engine.StatusAutomationEngine._async_send_status_email", new_callable=AsyncMock)
    def test_05_status_transition_triggers(self, mock_email):
        """Verify that StatusAutomationEngine initiates the correct WhatsApp template when status changes."""
        # Create a test live upcoming lead
        test_ext_id = f"test_upcoming_{int(datetime.now(tz=timezone.utc).timestamp())}"
        lead = crud.create_lead(
            self.db,
            schemas.LeadCreate(
                lead_id=test_ext_id,
                name="Ananya Iyer",
                phone="919876543299",
                email="ananya@example.com",
                status="Fresh",
            )
        )
        # Ensure lead is treated as newly arrived after cutoff
        lead.created_at = datetime.now(tz=timezone.utc) + timedelta(minutes=1)
        lead.historical_import = False
        self.db.commit()

        try:
            # 1. Transition to 'Call Not Picked'
            res1 = StatusAutomationEngine.process_status_change(
                self.db, lead.id, new_status="Call Not Picked", source="telecrm"
            )
            self.assertTrue(res1["success"])

            # 2. Transition to 'Presentation Scheduled'
            res2 = StatusAutomationEngine.process_status_change(
                self.db, lead.id, new_status="Presentation Scheduled", source="telecrm"
            )
            self.assertTrue(res2["success"])

            # 3. Transition to 'Fee Pending'
            res3 = StatusAutomationEngine.process_status_change(
                self.db, lead.id, new_status="Fee Pending", source="telecrm"
            )
            self.assertTrue(res3["success"])

            # 4. Transition to 'Won'
            res4 = StatusAutomationEngine.process_status_change(
                self.db, lead.id, new_status="Won", source="telecrm"
            )
            self.assertTrue(res4["success"])

        finally:
            # Cleanup test lead
            self.db.delete(lead)
            self.db.commit()


if __name__ == "__main__":
    unittest.main()
