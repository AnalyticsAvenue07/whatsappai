"""Tests verifying /health/ready stays decoupled from external services."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool


def _import_main_without_startup_ddl():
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
async def test_health_ready_checks_only_local_db_and_returns_200():
    main_mod = _import_main_without_startup_ddl()
    sqlite_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    wa_probe = AsyncMock(return_value="disconnected")
    try:
        with patch("app.database.engine", sqlite_engine), \
             patch("app.services.whatsapp_service.WhatsAppService.get_connection_status", wa_probe):
            async with AsyncClient(transport=ASGITransport(app=main_mod.app), base_url="http://testserver") as client:
                resp = await client.get("/health/ready")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ready", "database": "healthy"}
        # Readiness probe MUST NOT call external WhatsApp bridge status endpoint
        wa_probe.assert_not_awaited()
    finally:
        sqlite_engine.dispose()


@pytest.mark.asyncio
async def test_health_ready_returns_503_when_db_unreachable():
    main_mod = _import_main_without_startup_ddl()

    class _BrokenEngine:
        def connect(self):
            raise RuntimeError("db down")

    with patch("app.database.engine", _BrokenEngine()):
        async with AsyncClient(transport=ASGITransport(app=main_mod.app), base_url="http://testserver") as client:
            resp = await client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json()["status"] == "unhealthy"
    assert resp.json()["database"] == "unhealthy"


@pytest.mark.asyncio
async def test_health_survives_retrieval_metrics_failure_and_reports_degraded():
    main_mod = _import_main_without_startup_ddl()
    sqlite_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    try:
        with patch("app.database.engine", sqlite_engine), \
             patch("app.services.whatsapp_service.WhatsAppService.get_connection_status", AsyncMock(return_value="disconnected")), \
             patch("app.knowledge.retrieval_metrics.get_retrieval_metrics", side_effect=RuntimeError("metrics boom")):
            async with AsyncClient(transport=ASGITransport(app=main_mod.app), base_url="http://testserver") as client:
                resp = await client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["db_status"] == "healthy"
        assert body["whatsapp_bridge_status"] == "disconnected"
        assert body["retrieval_metrics_recent"] == {}
    finally:
        sqlite_engine.dispose()
