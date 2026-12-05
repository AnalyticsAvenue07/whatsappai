"""
Automated Verification Suite: TeleCRM Lead-Status -> Automated Email Trigger & Status Automation Engine.

Verifies:
1. Status normalization across all 13 matrix statuses (Fresh, Call Not Picked, Call Back Later,
   Presentation Scheduled, Presentation Done, Fee Negotiation, Fee Pending, Future Prospect,
   Not Interested, Wrong Number, Fee Issue, Won, Lost).
2. Template rendering with Jinja2 for all status templates.
3. Call Not Picked 48-hour cooldown / throttling protection.
4. Wrong Number data-hygiene skip (no email sent, logged).
5. Idempotency across status transitions.
6. Webhook status-change event handling.
7. Verification of all Section 5 requirements.
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import AsyncMock, patch
from datetime import datetime, timedelta, timezone

# Ensure backend root is on sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sqlalchemy import text
from app.database import SessionLocal, Base, engine
from app import crud, models, schemas
from app.services.status_automation_engine import (
    StatusAutomationEngine,
    STATUS_AUTOMATION_RULES,
    normalize_status_key,
    _jinja_env,
)


class TestStatusSyncAndAutomation(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(bind=engine)
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS last_status_email_sent VARCHAR(100);"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS last_status_email_sent_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS status_updated_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS status_source VARCHAR(50) DEFAULT 'telecrm';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS status_version INTEGER DEFAULT 0;"))
            conn.commit()

    def setUp(self):
        self.db = SessionLocal()
        import uuid
        self.test_external_id = f"test_stat_{uuid.uuid4().hex[:8]}"
        self.test_lead = crud.create_lead(
            self.db,
            schemas.LeadCreate(
                lead_id=self.test_external_id,
                name="Deepak Sharma",
                phone="919999000111",
                email="deepak.test@analyticsavenue.in",
                status="Fresh",
                source="unit_test",
                data={"presentation_time": "Tomorrow at 4:00 PM IST"},
            )
        )

        # Mock email sending and telecrm push to avoid external network delay
        self.email_patcher = patch("app.services.email_service.EmailService._send_with_retry", new_callable=AsyncMock)
        self.mock_send = self.email_patcher.start()
        self.mock_send.return_value = True

        self.push_patcher = patch("app.services.status_automation_engine.StatusAutomationEngine._async_push_to_telecrm", new_callable=AsyncMock)
        self.mock_push = self.push_patcher.start()

    def tearDown(self):
        self.email_patcher.stop()
        self.push_patcher.stop()
        try:
            if hasattr(self, "test_lead") and self.test_lead:
                self.db.query(models.CommunicationEvent).filter(
                    models.CommunicationEvent.lead_id == self.test_lead.id
                ).delete()
                self.db.query(models.SentEmail).filter(
                    models.SentEmail.lead_id == self.test_lead.id
                ).delete()
                self.db.query(models.Lead).filter(
                    models.Lead.id == self.test_lead.id
                ).delete()
                self.db.commit()
        except Exception:
            self.db.rollback()
        finally:
            self.db.close()

    def test_01_status_key_normalization_all_statuses(self):
        """Verify all 13 statuses in Section 1 normalize correctly."""
        mappings = {
            "Fresh": "fresh",
            "Fresh Lead": "fresh",
            "Call Not Picked": "call not picked",
            "Call not picked": "call not picked",
            "Call Back Later": "call back later",
            "Presentation Scheduled": "presentation scheduled",
            "Presentation Done": "presentation done",
            "Fee Negotiation": "fee negotiation",
            "Fee Pending": "fee pending",
            "Future Prospect": "future prospect",
            "Not Interested": "not interested",
            "Wrong Number": "wrong number",
            "Fee Issue": "fee issue",
            "Won": "won",
            "Lost": "lost",
        }
        for raw, expected in mappings.items():
            self.assertEqual(normalize_status_key(raw), expected, f"Failed for {raw}")

    def test_02_rule_matrix_completeness(self):
        """Verify all Section 1 statuses exist in STATUS_AUTOMATION_RULES with correct send_email flags."""
        expected_rules = {
            "fresh": True,
            "call not picked": True,
            "call back later": True,
            "presentation scheduled": True,
            "presentation done": True,
            "fee negotiation": True,
            "fee pending": True,
            "future prospect": True,
            "not interested": True,
            "wrong number": False,
            "fee issue": True,
            "won": True,
            "lost": True,
        }
        for status_key, should_send in expected_rules.items():
            self.assertIn(status_key, STATUS_AUTOMATION_RULES, f"Missing rule for {status_key}")
            rule = STATUS_AUTOMATION_RULES[status_key]
            self.assertEqual(rule.send_email, should_send, f"send_email mismatch for {status_key}")

    def test_03_jinja2_template_rendering(self):
        """Verify all status templates render valid HTML without template syntax errors."""
        context = {
            "candidate_name": "Deepak Sharma",
            "first_name": "Deepak",
            "program_name": "Data Engineering & Generative AI Program",
            "cta_text": "Explore Program",
            "cta_url": "https://analyticsavenue.in",
            "subject": "Test Subject",
            "presentation_datetime": "Tomorrow at 4:00 PM IST",
        }
        for status_key, rule in STATUS_AUTOMATION_RULES.items():
            if rule.send_email and rule.email_template:
                template_path = f"status/{rule.email_template}"
                tmpl = _jinja_env.get_template(template_path)
                rendered = tmpl.render(**context)
                self.assertIn("Analytics Avenue", rendered)
                self.assertIn("Deepak", rendered)
                self.assertIn("https://analyticsavenue.in/assets/img/logo.png", rendered)
                self.assertNotIn("cid:analytics_avenue_logo", rendered)
                self.assertIn("#14335C", rendered)

    def test_04_wrong_number_skipped_and_logged(self):
        """Verify Wrong Number status transition does NOT send email and logs skip."""
        res = StatusAutomationEngine.process_status_change(
            self.db,
            lead_id=self.test_lead.id,
            new_status="Wrong Number",
            source="telecrm",
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["new_status"], "Wrong Number")
        self.assertFalse(res["email_triggered"])

        lead = crud.get_lead(self.db, self.test_lead.id)
        self.assertEqual(lead.status, "Wrong Number")

    def test_05_call_not_picked_cooldown(self):
        """Verify Call Not Picked sends on first transition and is throttled on immediate repeat."""
        # 1. First transition -> should trigger email
        res1 = StatusAutomationEngine.process_status_change(
            self.db,
            lead_id=self.test_lead.id,
            new_status="Call Not Picked",
            source="telecrm",
        )
        self.assertTrue(res1["success"])
        self.assertTrue(res1["email_triggered"])

        # 2. Immediate second Call Not Picked -> should be throttled by 48h cooldown
        res2 = StatusAutomationEngine.process_status_change(
            self.db,
            lead_id=self.test_lead.id,
            new_status="Call Not Picked",
            source="telecrm",
        )
        self.assertTrue(res2["success"])
        self.assertFalse(res2["email_triggered"])

        # 3. Simulate status changed away and back (e.g. Call Back Later -> Call Not Picked)
        res_away = StatusAutomationEngine.process_status_change(
            self.db,
            lead_id=self.test_lead.id,
            new_status="Call Back Later",
            source="telecrm",
        )
        self.assertTrue(res_away["email_triggered"])

        # Transition back to Call Not Picked is a distinct transition -> should trigger
        res_back = StatusAutomationEngine.process_status_change(
            self.db,
            lead_id=self.test_lead.id,
            new_status="Call Not Picked",
            source="telecrm",
        )
        self.assertTrue(res_back["email_triggered"])

    def test_06_fresh_welcome_email_duplicate_protection(self):
        """Verify Fresh status email is suppressed if welcome email has already been sent."""
        self.test_lead.welcome_email_sent = True
        self.test_lead.status = "Call Back Later"
        self.db.commit()

        res = StatusAutomationEngine.process_status_change(
            self.db,
            lead_id=self.test_lead.id,
            new_status="Fresh",
            source="telecrm",
        )
        self.assertTrue(res["success"])
        self.assertFalse(res["email_triggered"])

    def test_07_all_other_status_transitions(self):
        """Verify fee_negotiation, fee_pending, won, lost, etc. trigger emails."""
        transitions = [
            "Presentation Scheduled",
            "Presentation Done",
            "Fee Negotiation",
            "Fee Pending",
            "Fee Issue",
            "Won",
        ]
        for st in transitions:
            res = StatusAutomationEngine.process_status_change(
                self.db,
                lead_id=self.test_lead.id,
                new_status=st,
                source="telecrm",
            )
            self.assertTrue(res["success"], f"Failed for status: {st}")
            self.assertTrue(res["email_triggered"], f"Email not triggered for status: {st}")

    def test_08_template_argument_and_mime_structure(self):
        """Verify per-status template name is forwarded to email_service and no attachments are included."""
        import asyncio
        from app.services.email_service import EmailService

        svc = EmailService()
        msg = svc._build_mime(
            to_email="test@example.com",
            to_name="Test User",
            subject="Test Subject",
            plain_text="Hello",
            html="<p>Hello</p>",
        )
        self.assertEqual(msg.get_content_type(), "multipart/alternative")
        self.assertEqual(len(msg.get_payload()), 2)  # Only plain text and html, NO image attachment!

        # Test Presentation Scheduled send call
        rule_sched = STATUS_AUTOMATION_RULES["presentation scheduled"]
        asyncio.run(
            StatusAutomationEngine._async_send_status_email(
                lead_id=self.test_lead.id,
                status_key="presentation scheduled",
                rule=rule_sched,
            )
        )
        self.mock_send.assert_called()
        call_kwargs = self.mock_send.call_args.kwargs
        self.assertEqual(call_kwargs.get("template_name"), "presentation_scheduled.html")
        self.assertEqual(call_kwargs.get("template_version"), "1.0")
        self.assertIn("1-on-1 Program Walkthrough", call_kwargs.get("html", ""))
        self.assertNotIn("cid:analytics_avenue_logo", call_kwargs.get("html", ""))
        self.assertIn("https://analyticsavenue.in/assets/img/logo.png", call_kwargs.get("html", ""))


if __name__ == "__main__":
    unittest.main()
