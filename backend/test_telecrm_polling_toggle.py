"""
Test Suite: TeleCRM Polling Safety Toggle (TELECRM_POLLING_ENABLED)
=====================================================================
Verifies:
1. Configuration defaults safely to False.
2. Scheduler start is blocked when polling is disabled.
3. _sync_loop and _sync_cycle are guarded and abort before fetching records.
4. Initial-sync path preserves existing sync state and does not trigger bulk import when disabled.
5. Initial-sync path and scheduler start operate normally when polling is enabled.
6. API status indicators (/telecrm/status and /health) report correct state.
7. Outbound automation and internal CRM notifications remain protected.
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch, MagicMock

# Ensure backend root is on sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx
from httpx import ASGITransport, AsyncClient
from app.config import Settings, settings
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.telecrm_service import NormalisedLead
from app.database import SessionLocal, Base, engine
from app import crud, models, schemas
from app.main import app


class TestTeleCRMPollingToggle(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.db = SessionLocal()

    def tearDown(self):
        self.db.close()

    def test_01_config_default_safety(self):
        """Verify TELECRM_POLLING_ENABLED defaults to False when env var is absent."""
        with patch.dict(os.environ, {}, clear=False):
            if "TELECRM_POLLING_ENABLED" in os.environ:
                del os.environ["TELECRM_POLLING_ENABLED"]
            s = Settings()
            self.assertFalse(
                s.TELECRM_POLLING_ENABLED,
                "TELECRM_POLLING_ENABLED must default safely to False"
            )

    def test_02_config_explicit_values(self):
        """Verify TELECRM_POLLING_ENABLED parses true and false correctly."""
        with patch.dict(os.environ, {"TELECRM_POLLING_ENABLED": "true"}):
            s = Settings()
            self.assertTrue(s.TELECRM_POLLING_ENABLED)

        with patch.dict(os.environ, {"TELECRM_POLLING_ENABLED": "false"}):
            s = Settings()
            self.assertFalse(s.TELECRM_POLLING_ENABLED)

        with patch.dict(os.environ, {"TELECRM_POLLING_ENABLED": "0"}):
            s = Settings()
            self.assertFalse(s.TELECRM_POLLING_ENABLED)

    async def test_03_scheduler_start_blocked_when_disabled(self):
        """Verify scheduler.start() does not launch a background task when polling is disabled."""
        scheduler = LeadSyncScheduler()
        with patch.object(settings, "TELECRM_POLLING_ENABLED", False):
            await scheduler.start()

            self.assertIsNone(scheduler._task)
            status = scheduler.get_sync_status()
            self.assertFalse(status["scheduler_running"])
            self.assertFalse(status["polling_enabled"])
            self.assertEqual(status["polling_status"], "DISABLED_BY_CONFIG")
            self.assertIn("TELECRM_POLLING_ENABLED=false", status["status_message"])

    async def test_04_sync_cycle_aborts_without_fetching_when_disabled(self):
        """Verify _sync_cycle() aborts immediately and does not call get_recent_leads when disabled."""
        scheduler = LeadSyncScheduler()
        mock_get_recent_leads = AsyncMock()
        scheduler._telecrm_service.get_recent_leads = mock_get_recent_leads

        from datetime import datetime, timezone
        since_time = datetime.now(tz=timezone.utc)

        with patch.object(settings, "TELECRM_POLLING_ENABLED", False):
            await scheduler._sync_cycle(since_time)

            # Verification: zero API calls made to fetch leads
            mock_get_recent_leads.assert_not_called()
            status = scheduler.get_sync_status()
            self.assertFalse(status["polling_enabled"])
            self.assertEqual(status["polling_status"], "DISABLED_BY_CONFIG")

    async def test_05_initial_sync_path_preserved_when_disabled(self):
        """Verify existing sync state (initial_sync_completed, hashes, checkpoints) is preserved when disabled."""
        sync_state = self.db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
        initial_flag_before = sync_state.initial_sync_completed if sync_state else None
        token_hash_before = sync_state.token_hash if sync_state else None
        enterprise_hash_before = sync_state.enterprise_hash if sync_state else None
        watermark_before = sync_state.initial_sync_completed_at if sync_state else None

        scheduler = LeadSyncScheduler()
        mock_get_recent_leads = AsyncMock()
        scheduler._telecrm_service.get_recent_leads = mock_get_recent_leads

        from datetime import datetime, timezone
        since_time = datetime.now(tz=timezone.utc)

        with patch.object(settings, "TELECRM_POLLING_ENABLED", False):
            await scheduler._sync_cycle(since_time)

            mock_get_recent_leads.assert_not_called()

            # Verify sync state in DB was untouched
            self.db.expire_all()
            sync_state_after = self.db.query(models.TeleCRMSyncState).filter(models.TeleCRMSyncState.id == 1).first()
            if sync_state:
                self.assertEqual(sync_state_after.initial_sync_completed, initial_flag_before)
                self.assertEqual(sync_state_after.token_hash, token_hash_before)
                self.assertEqual(sync_state_after.enterprise_hash, enterprise_hash_before)
                self.assertEqual(sync_state_after.initial_sync_completed_at, watermark_before)

    async def test_06_sync_cycle_fetches_records_when_enabled(self):
        """Verify _sync_cycle() executes and fetches leads when polling is enabled."""
        scheduler = LeadSyncScheduler()
        mock_leads = [
            NormalisedLead(
                lead_id="test_poll_001",
                name="Test Lead 1",
                phone="919888877771",
                email="test1@example.com",
                status="Fresh",
                source="unit_test",
            )
        ]
        mock_get_recent_leads = AsyncMock(return_value=mock_leads)
        scheduler._telecrm_service.get_recent_leads = mock_get_recent_leads

        # Mock _process_lead so we don't actually write test records to DB
        mock_process = AsyncMock(return_value=True)
        scheduler._process_lead = mock_process
        scheduler.audit_customer_intake = MagicMock()

        from datetime import datetime, timezone
        since_time = datetime.now(tz=timezone.utc)

        with patch.object(settings, "TELECRM_POLLING_ENABLED", True):
            await scheduler._sync_cycle(since_time)

            self.assertTrue(mock_get_recent_leads.called)
            self.assertTrue(mock_process.called)
            status = scheduler.get_sync_status()
            self.assertTrue(status["polling_enabled"])
            self.assertEqual(status["new_leads_found"], 1)

    async def test_07_scheduler_start_and_stop_lifecycle_when_enabled(self):
        """Verify scheduler.start() and stop() work as expected when polling is enabled."""
        scheduler = LeadSyncScheduler()
        # Mock _sync_loop to prevent actual network polling during lifecycle test
        with patch.object(settings, "TELECRM_POLLING_ENABLED", True):
            async def dummy_loop():
                while not scheduler._stop_event.is_set():
                    try:
                        await asyncio.wait_for(scheduler._stop_event.wait(), timeout=0.1)
                    except asyncio.TimeoutError:
                        pass

            scheduler._sync_loop = dummy_loop
            await scheduler.start()

            self.assertIsNotNone(scheduler._task)
            self.assertFalse(scheduler._task.done())
            status = scheduler.get_sync_status()
            self.assertTrue(status["scheduler_running"])
            self.assertTrue(status["polling_enabled"])
            self.assertEqual(status["polling_status"], "ENABLED")

            await scheduler.stop()
            self.assertTrue(scheduler._task.done())
            status_after = scheduler.get_sync_status()
            self.assertFalse(status_after["scheduler_running"])
            self.assertEqual(status_after["polling_status"], "STOPPED")

    async def test_08_api_telecrm_status_endpoint_when_disabled(self):
        """Verify GET /telecrm/status returns clear disabled status indicator."""
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(settings, "TELECRM_POLLING_ENABLED", False):
                response = await client.get("/telecrm/status")
                self.assertEqual(response.status_code, 200)
                data = response.json()

                self.assertFalse(data["scheduler_running"])
                self.assertFalse(data["polling_enabled"])
                self.assertEqual(data["polling_status"], "DISABLED_BY_CONFIG")
                self.assertIn("TELECRM_POLLING_ENABLED=false", data["status_message"])

    async def test_09_api_telecrm_status_endpoint_when_enabled(self):
        """Verify GET /telecrm/status returns polling_enabled=true when enabled."""
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(settings, "TELECRM_POLLING_ENABLED", True):
                response = await client.get("/telecrm/status")
                self.assertEqual(response.status_code, 200)
                data = response.json()

                self.assertTrue(data["polling_enabled"])
                # Scheduler is stopped in test process unless started
                self.assertIn(data["polling_status"], ["ENABLED", "STOPPED"])

    async def test_10_api_health_endpoint_telecrm_component(self):
        """Verify GET /health reports telecrm: 'disabled' when TELECRM_POLLING_ENABLED=False."""
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(settings, "TELECRM_POLLING_ENABLED", False):
                response = await client.get("/health")
                self.assertEqual(response.status_code, 200)
                data = response.json()

                self.assertIn("components", data)
                self.assertEqual(data["components"]["telecrm"], "disabled")
                self.assertFalse(data["telecrm_polling_enabled"])
                self.assertFalse(data["scheduler_running"])
                self.assertEqual(data["telecrm_status"], "DISABLED_BY_CONFIG")

    def test_11_outbound_automation_and_internal_alerts_unaffected(self):
        """Verify OUTBOUND_AUTOMATION_ENABLED remains False and internal CRM group configs remain intact."""
        self.assertFalse(settings.OUTBOUND_AUTOMATION_ENABLED)
        self.assertTrue(bool(settings.CRM_NEW_LEAD_GROUP))
        self.assertTrue(bool(settings.CRM_UPDATES_GROUP))
        self.assertTrue(bool(settings.WHATSAPP_BRIDGE_URL))


if __name__ == "__main__":
    unittest.main()
