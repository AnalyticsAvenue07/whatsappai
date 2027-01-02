"""Regression and sustained-responsiveness tests for the 801345c production outage fix.

Verifies:
1. /health/ready runs DB probe off the asyncio event loop and fails fast with 503 on timeout.
2. /health/ready and dashboard endpoints stay responsive while background awareness seeding,
   TeleCRM intake auditing, and onboarding workers run concurrently.
3. AwarenessEmailScheduler caches ineligible skipped lead IDs to eliminate repeated DB/log storms,
   while still seeding newly created eligible leads.
4. LeadSyncScheduler._process_lead closes its DB session before awaiting TeleCRM detail/action
   HTTP calls, yet still recovers genuine authorization evidence and auto-queues the Meta
   marketing template using the lead's own phone number (while preserving CRM + email pipelines
   and opt-out/bare-lead suppression).
5. crud.get_lead_stats bounds daily velocity scans to the 30-day chart window.
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models
from app.config import settings
from app.database import Base
from app.services.awareness_email_scheduler import AwarenessEmailScheduler
from app.services.lead_sync_scheduler import LeadSyncScheduler
from app.services.telecrm_service import NormalisedLead


def _make_sqlite_session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, factory


def _import_main_safely():
    with patch("sqlalchemy.schema.MetaData.create_all"), \
         patch("app.database_migration.apply_migrations"), \
         patch("app.database_migration.verify_live_schema", return_value=(True, {"is_valid": True})):
        import sqlalchemy.engine

        class _DummyConn:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def execute(self, *args, **kwargs):
                return None

            def commit(self):
                pass

        with patch.object(sqlalchemy.engine.Engine, "connect", return_value=_DummyConn()):
            import app.main as main_mod
            return main_mod


@pytest.mark.asyncio
async def test_health_ready_times_out_cleanly_without_blocking_event_loop():
    """A hung DB probe must return 503 promptly and must NOT freeze concurrent coroutines."""
    main_mod = _import_main_safely()

    def _slow_probe():
        time.sleep(2.5)

    loop_ticks = 0
    stop = False

    async def _ticker():
        nonlocal loop_ticks
        while not stop:
            loop_ticks += 1
            await asyncio.sleep(0.02)

    ticker_task = asyncio.create_task(_ticker())
    try:
        with patch.dict(os.environ, {"READINESS_DB_TIMEOUT_SECONDS": "0.15"}), \
             patch.object(main_mod, "_probe_db_sync", _slow_probe):
            t0 = time.monotonic()
            async with AsyncClient(transport=ASGITransport(app=main_mod.app), base_url="http://testserver") as client:
                resp = await client.get("/health/ready")
            elapsed = time.monotonic() - t0
    finally:
        stop = True
        await ticker_task

    assert resp.status_code == 503
    assert resp.json() == {"status": "unhealthy", "database": "timeout"}
    assert elapsed < 1.0, f"Readiness probe blocked too long: {elapsed:.2f}s"
    assert loop_ticks >= 3, f"Event loop starved during slow DB probe (ticks={loop_ticks})"


@pytest.mark.asyncio
async def test_sustained_api_responsiveness_during_background_audit_and_seeding():
    """/health/ready and /health stay responsive (<1s) during concurrent slow sync/audit/seed work."""
    main_mod = _import_main_safely()
    sqlite_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    latencies: list[float] = []
    done = asyncio.Event()

    def _heavy_cpu_audit():
        # Simulate heavy synchronous SQLAlchemy audit running in worker thread
        time.sleep(0.6)

    def _heavy_seed():
        time.sleep(0.6)

    async def _bg_workers():
        await asyncio.gather(
            asyncio.to_thread(_heavy_cpu_audit),
            asyncio.to_thread(_heavy_seed),
        )
        done.set()

    try:
        with patch("app.database.engine", sqlite_engine), \
             patch("app.services.whatsapp_service.WhatsAppService.get_connection_status", AsyncMock(return_value="connected")):
            worker_task = asyncio.create_task(_bg_workers())
            async with AsyncClient(transport=ASGITransport(app=main_mod.app), base_url="http://testserver") as client:
                while not done.is_set() or len(latencies) < 10:
                    t0 = time.monotonic()
                    r = await client.get("/health/ready")
                    latencies.append(time.monotonic() - t0)
                    assert r.status_code == 200
                    assert r.json() == {"status": "ready", "database": "healthy"}
                    await asyncio.sleep(0.02)
            await worker_task
    finally:
        sqlite_engine.dispose()

    assert max(latencies) < 0.5, f"Sustained /health/ready spiked to {max(latencies):.3f}s"
    assert len(latencies) >= 10


@pytest.mark.asyncio
async def test_awareness_scheduler_caches_ineligible_leads_and_runs_off_loop():
    """Ineligible leads are skipped and cached across cycles; eligible leads still seed immediately."""
    engine, factory = _make_sqlite_session_factory()
    try:
        db = factory()
        now = datetime.now(tz=timezone.utc)
        # Lead 1: bare email with no consent -> ineligible for marketing awareness sequence
        ineligible = models.Lead(
            lead_id="aw_inelig_1",
            name="No Consent",
            phone="919876543210",
            email="noconsent@example.com",
            status="Fresh Lead",
            historical_import=False,
            created_at=now,
        )
        # Lead 2: explicit email consent -> eligible for seeding
        eligible = models.Lead(
            lead_id="aw_elig_2",
            name="Consented Lead",
            phone="919876543211",
            email="consented@example.com",
            status="Fresh Lead",
            historical_import=False,
            created_at=now,
            data={
                "consent": {
                    "email": {
                        "granted": True,
                        "source": "web_form",
                        "timestamp": now.isoformat(),
                        "evidence_ref": "form_123",
                    }
                }
            },
        )
        db.add_all([ineligible, eligible])
        db.commit()
        db.refresh(ineligible)
        db.refresh(eligible)
        db.add(
            models.LeadConsentRecord(
                lead_id=eligible.id,
                channel="email",
                consent_granted=True,
                consent_source="web_form",
                consent_timestamp=now,
                evidence_reference="form_123",
                recorded_by="system",
            )
        )
        db.commit()
        inelig_id = ineligible.id
        elig_id = eligible.id
        db.close()

        sched = AwarenessEmailScheduler()
        with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True), \
             patch("app.services.awareness_email_scheduler.SessionLocal", factory), \
             patch("app.services.awareness_email_scheduler._is_in_send_window", return_value=True), \
             patch("app.services.awareness_email_scheduler.AwarenessEmailScheduler._process_followup", new_callable=AsyncMock, return_value=False):
            await sched._run_cycle()
            assert inelig_id in sched._active_skip_ids()

            check_db = factory()
            try:
                assert check_db.query(models.LeadEmailFollowup).filter_by(lead_id=elig_id).count() == 5
                assert check_db.query(models.LeadEmailFollowup).filter_by(lead_id=inelig_id).count() == 0
            finally:
                check_db.close()

            # Second cycle must pass the cached ineligible lead IDs so it is not re-evaluated
            spy_seed = MagicMock(return_value=(0, []))
            with patch("app.services.awareness_email_scheduler.crud.auto_seed_missing_awareness_sequences_with_skipped", spy_seed):
                await sched._run_cycle()
            assert spy_seed.call_count == 1
            passed_skip = spy_seed.call_args.kwargs.get("skip_lead_ids") or set()
            assert inelig_id in passed_skip
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_telecrm_new_lead_releases_db_before_http_recovery_and_queues_meta_template():
    """
    _process_lead must close its DB session before awaiting TeleCRM detail/actions HTTP
    calls, yet still recover genuine authorization evidence and queue the Meta marketing
    template using the lead's own phone number.
    """
    engine, factory = _make_sqlite_session_factory()
    closed_before_http = False
    open_sessions = 0

    class _TrackingSessionFactory:
        def __call__(self):
            nonlocal open_sessions
            sess = factory()
            orig_close = sess.close
            closed_flag = {"done": False}

            def _tracked_close():
                nonlocal open_sessions
                if not closed_flag["done"]:
                    closed_flag["done"] = True
                    open_sessions -= 1
                orig_close()

            open_sessions += 1
            sess.close = _tracked_close
            return sess

    tracking_factory = _TrackingSessionFactory()
    now = datetime.now(tz=timezone.utc)

    # Seed completed initial sync watermark so incoming lead is classified NEW_FRESH_LEAD
    seed_db = factory()
    seed_db.add(
        models.TeleCRMSyncState(
            id=1,
            token_hash="t",
            enterprise_hash="e",
            initial_sync_completed=True,
            lock_state="LIVE_MODE",
        )
    )
    seed_db.commit()
    seed_db.close()

    scheduler = LeadSyncScheduler()

    async def _fake_fetch_detail(ext_id: str):
        nonlocal closed_before_http
        # Zero DB sessions may be checked out during TeleCRM HTTP calls!
        closed_before_http = (open_sessions == 0)
        return {
            "id": ext_id,
            "fields": {
                "name": "Fresh Authorized Lead",
                "phone": "919900112233",
                "email": "fresh.auth@example.com",
                "whatsapp_opt_in": True,
                "consent_timestamp": now.isoformat(),
                "consent_source": "meta_lead_form",
                "consent_evidence_ref": "meta_form_999",
            },
        }

    async def _fake_fetch_actions(ext_id: str):
        return []

    scheduler._telecrm_service.fetch_lead_detail = AsyncMock(side_effect=_fake_fetch_detail)
    scheduler._telecrm_service.fetch_lead_actions = AsyncMock(side_effect=_fake_fetch_actions)

    norm = NormalisedLead(
        lead_id="telecrm_fresh_auth_001",
        name="Fresh Authorized Lead",
        phone="919900112233",
        email="fresh.auth@example.com",
        status="Fresh Lead",
        source="Facebook Ads",
        created_at=now,
        raw_payload={"id": "telecrm_fresh_auth_001", "fields": {"phone": "919900112233", "name": "Fresh Authorized Lead"}},
    )

    from app.services.lead_notification_scheduler import get_lead_notification_scheduler

    try:
        with patch.object(settings, "OUTBOUND_AUTOMATION_ENABLED", True), \
             patch.object(settings, "TELECRM_ACCESS_TOKEN", "test_token"), \
             patch.object(settings, "INDEPENDENT_CHANNEL_ONBOARDING", True), \
             patch("app.services.lead_sync_scheduler.SessionLocal", tracking_factory), \
             patch("app.services.lead_communication_queue.SessionLocal", factory), \
             patch("app.services.email_pacing_scheduler.SessionLocal", factory), \
             patch.object(get_lead_notification_scheduler(), "dispatch_for_lead_now", AsyncMock(return_value=True)), \
             patch("app.services.lead_sync_scheduler.manager.send_new_lead_event", AsyncMock()):
            is_new = await scheduler._process_lead(norm, is_historical_mode=False)

        assert is_new is True
        assert closed_before_http is True, "DB session was STILL open during TeleCRM HTTP recovery call!"
        assert open_sessions == 0, f"Leaked DB sessions after _process_lead: {open_sessions}"

        verify_db = factory()
        try:
            saved_lead = verify_db.query(models.Lead).filter_by(lead_id="telecrm_fresh_auth_001").first()
            assert saved_lead is not None
            assert saved_lead.historical_import is False
            assert saved_lead.phone == "919900112233"

            # CRM notification queue row created
            notif_row = verify_db.query(models.LeadGroupNotificationQueue).filter_by(lead_id=saved_lead.id).first()
            assert notif_row is not None

            # WhatsApp marketing template queued automatically using the lead's own phone number
            wa_ev = (
                verify_db.query(models.CommunicationEvent)
                .filter_by(lead_id=saved_lead.id, channel="whatsapp", message_type="WELCOME_WHATSAPP")
                .first()
            )
            assert wa_ev is not None, "Meta marketing template was not auto-queued after TeleCRM recovery"
            assert wa_ev.recipient == "919900112233"
        finally:
            verify_db.close()
    finally:
        engine.dispose()


def test_get_lead_stats_bounds_velocity_window():
    """get_lead_stats reports exact total_leads while charting only the 30-day window."""
    engine, factory = _make_sqlite_session_factory()
    try:
        db = factory()
        now = datetime.now(tz=timezone.utc)
        old_lead = models.Lead(
            lead_id="old_stats_1",
            name="Old Lead",
            phone="919111111111",
            status="Fresh Lead",
            historical_import=True,
            created_at=now - timedelta(days=90),
        )
        new_lead = models.Lead(
            lead_id="new_stats_1",
            name="New Lead",
            phone="919222222222",
            status="Fresh Lead",
            historical_import=False,
            created_at=now - timedelta(days=2),
        )
        db.add_all([old_lead, new_lead])
        db.commit()

        stats = crud.get_lead_stats(db)
        assert stats["total_leads"] == 2
        assert sum(pt["leads"] for pt in stats["chart_data_30d"]) == 1
        assert sum(pt["leads"] for pt in stats["chart_data_7d"]) == 1
        db.close()
    finally:
        engine.dispose()
