"""
Test Suite: Guaranteed Lead Onboarding Pipeline & Channel Decoupling
"""

import sys
import unittest
import asyncio
from datetime import datetime, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app import models, crud, schemas
from app.services.outbound_queue import OutboundQueue, QueuePriority
from app.services.lead_processor import process_new_lead
from app.services.telecrm_service import NormalisedLead


class TestGuaranteedOnboardingPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)

    def setUp(self):
        self.db = self.Session()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_01_db_first_initial_communication_events(self):
        """Verify lead creation atomically creates initial timeline events for welcome email, whatsapp, and crm notif."""
        lead_data = schemas.LeadCreate(
            lead_id="test_lead_001",
            name="Alice Test",
            phone="919876543210",
            email="alice@example.com",
            status="Fresh Lead",
            source="manual",
        )
        lead = crud.create_lead(self.db, lead_data)
        self.assertIsNotNone(lead.id)
        self.assertEqual(lead.email_status, "QUEUED")
        self.assertEqual(lead.whatsapp_status, "QUEUED")

        events = crud.get_communication_events_by_lead(self.db, lead.id)
        self.assertGreaterEqual(len(events), 3)

        channels = [e.channel for e in events]
        self.assertIn("email", channels)
        self.assertIn("whatsapp", channels)
        self.assertIn("crm_group", channels)

        email_event = next(e for e in events if e.channel == "email")
        self.assertEqual(email_event.priority, QueuePriority.WELCOME_EMAIL)

    def test_02_composite_idempotency_constraint(self):
        """Verify composite idempotency prevents duplicate event creation."""
        lead_data = schemas.LeadCreate(
            lead_id="test_lead_002",
            name="Bob Test",
            phone="919876543211",
            email="bob@example.com",
            status="Fresh Lead",
        )
        lead = crud.create_lead(self.db, lead_data)

        event1 = crud.create_initial_communication_event(
            self.db,
            lead_id=lead.id,
            channel="email",
            message_type="WELCOME_EMAIL",
            recipient=lead.email,
            template_name="welcome_v2",
            message_version="2.0",
        )
        event2 = crud.create_initial_communication_event(
            self.db,
            lead_id=lead.id,
            channel="email",
            message_type="WELCOME_EMAIL",
            recipient=lead.email,
            template_name="welcome_v2",
            message_version="2.0",
        )

        self.assertEqual(event1.id, event2.id)

    def test_03_historical_lead_skips_communication(self):
        """Verify historical imported leads bypass automated greeting event creation."""
        lead_data = schemas.LeadCreate(
            lead_id="hist_lead_001",
            name="Charlie Historical",
            phone="919876543212",
            email="charlie@example.com",
            status="Fresh Lead",
        )
        hist_lead = crud.create_historical_lead(self.db, lead_data)
        self.assertTrue(hist_lead.historical_import)

        events = crud.get_communication_events_by_lead(self.db, hist_lead.id)
        self.assertEqual(len(events), 0)


if __name__ == "__main__":
    unittest.main()
