"""
CRM WhatsApp Integration — FastAPI application entry point.

Architecture
------------
Lead data flows into this service exclusively via webhook push from TeleCRM.
There is NO polling loop and NO outbound calls to TeleCRM's Sync /lead/search
endpoint.  The background scheduler and pull_telecrm_leads() function have
been removed.

Incoming flow:
  TeleCRM (Async event) → POST /webhooks/telecrm
      → authenticate → normalise → DB upsert → WhatsApp notify → WS broadcast

Outbound WhatsApp flow:
  POST /webhooks/whatsapp/incoming → AI response → WhatsApp bridge
"""

from __future__ import annotations

import asyncio
import logging
import logging.config
import os
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import crud
from app.api import conversations, leads, webhooks, whatsapp, diagnostic, telecrm_sync, rag_evaluation, catchup, historical_telecrm_campaign, consent
from app.api import whatsapp_failures as whatsapp_failures_router
from app.api import awareness as awareness_router_module
from app.api import whatsapp_cloud
from app.config import settings
from app.database import Base, engine, SessionLocal
from app.websocket_manager import manager
from app.services.lead_sync_scheduler import get_scheduler
from app.services.campaign_scheduler import get_campaign_scheduler
from app.services.telecrm_service import TeleCRMSyncService
from app.services.awareness_email_scheduler import get_awareness_scheduler

# ---------------------------------------------------------------------------
# Logging configuration
# ---------------------------------------------------------------------------
LOG_CONFIG: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "default": {
            "format": "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "default",
            "stream": "ext://sys.stdout",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": settings.LOG_LEVEL,
    },
}
logging.config.dictConfig(LOG_CONFIG)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Database — ensure tables exist and apply deterministic migrations on startup
# ---------------------------------------------------------------------------
from app import models
from app.database_migration import apply_migrations, verify_live_schema
Base.metadata.create_all(bind=engine)

# Run deterministic, idempotent schema migration
try:
    apply_migrations(engine)
    is_valid, schema_details = verify_live_schema(engine)
    if not is_valid:
        logger.critical(
            f"CRITICAL_SCHEMA_MISMATCH | details={schema_details}"
        )
        raise RuntimeError(
            f"Database schema mismatch detected during startup verification: {schema_details}"
        )
    logger.info(
        "LIVE_DATABASE_SCHEMA_VERIFIED | "
        "communication_events.message_version>=255 and status columns>=64 compliant"
    )
except Exception as e:
    logger.critical(f"FATAL_DATABASE_INITIALIZATION_ERROR | error={e}", exc_info=True)
    raise

# Additional table migrations
try:
    from sqlalchemy import text
    with engine.connect() as conn:

        # ── Email Conversation AI tables ──────────────────────────────────────
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS email_threads (
                id               SERIAL PRIMARY KEY,
                lead_id          INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                thread_id        VARCHAR(64) UNIQUE NOT NULL,
                subject          VARCHAR(500),
                subject_norm     VARCHAR(500),
                first_message_id VARCHAR(500),
                last_message_id  VARCHAR(500),
                references_chain TEXT,
                email_address    VARCHAR(255),
                turn_count       INTEGER DEFAULT 0 NOT NULL,
                created_at       TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                updated_at       TIMESTAMP WITH TIME ZONE
            );
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_email_threads_lead_id ON email_threads(lead_id);"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_email_threads_thread_id ON email_threads(thread_id);"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_email_threads_subject_norm ON email_threads(subject_norm);"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_email_threads_email_address ON email_threads(email_address);"))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS inbound_email_log (
                id           SERIAL PRIMARY KEY,
                message_id   VARCHAR(500) UNIQUE NOT NULL,
                email_hash   VARCHAR(64),
                lead_id      INTEGER,
                thread_id    VARCHAR(64),
                status       VARCHAR(30) DEFAULT 'processed' NOT NULL,
                error        TEXT,
                processed_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            );
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inbound_email_log_message_id ON inbound_email_log(message_id);"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inbound_email_log_email_hash ON inbound_email_log(email_hash);"))

        # ── Awareness Email Follow-up Sequence table ───────────────────────────
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS lead_email_followups (
                id            SERIAL PRIMARY KEY,
                lead_id       INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                stage         INTEGER NOT NULL,
                template_name VARCHAR(100) NOT NULL,
                scheduled_at  TIMESTAMPTZ NOT NULL,
                sent_at       TIMESTAMPTZ,
                replied       BOOLEAN NOT NULL DEFAULT false,
                replied_at    TIMESTAMPTZ,
                status        VARCHAR(30) NOT NULL DEFAULT 'pending',
                created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """))
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_lead_followup_stage ON lead_email_followups (lead_id, stage);"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_followup_scheduled_at ON lead_email_followups (scheduled_at);"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_followup_status ON lead_email_followups (status);"))

        # ── Lead Communication Queue table ────────────────────────────
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS lead_communication_queue (
                id             SERIAL PRIMARY KEY,
                lead_id        INTEGER NOT NULL UNIQUE REFERENCES leads(id) ON DELETE CASCADE,
                correlation_id VARCHAR(64) NOT NULL,
                status         VARCHAR(30) NOT NULL DEFAULT 'PENDING',
                queue_position INTEGER NOT NULL DEFAULT 1,
                attempts       INTEGER NOT NULL DEFAULT 0,
                last_error     TEXT,
                scheduled_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                started_at     TIMESTAMPTZ,
                completed_at   TIMESTAMPTZ,
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at     TIMESTAMPTZ
            );
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_comm_queue_lead_id ON lead_communication_queue(lead_id);"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_comm_queue_status ON lead_communication_queue(status);"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_comm_queue_scheduled_at ON lead_communication_queue(scheduled_at);"))
        # SCHED-1: Persistent time-gate column — replaces in-memory asyncio.sleep() delay
        conn.execute(text("ALTER TABLE lead_communication_queue ADD COLUMN IF NOT EXISTS next_eligible_send_at TIMESTAMPTZ;"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_comm_queue_next_eligible ON lead_communication_queue(next_eligible_send_at);"))
        # TTL-1: Queue Expiry Column (24h TTL)
        conn.execute(text("ALTER TABLE lead_communication_queue ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_comm_queue_expires_at ON lead_communication_queue(expires_at);"))
        # PRIORITY-1: Isolated Priority Queue Column (1 = Fresh Lead, 2 = Recovery Task)
        conn.execute(text("ALTER TABLE lead_communication_queue ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 1;"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_comm_queue_priority ON lead_communication_queue(priority);"))
        conn.execute(text("ALTER TABLE lead_communication_queue ADD COLUMN IF NOT EXISTS task_category VARCHAR(30) DEFAULT 'ONBOARDING';"))
        conn.execute(text("ALTER TABLE lead_communication_queue ADD COLUMN IF NOT EXISTS transport VARCHAR(20) DEFAULT 'cloud_api';"))
        conn.execute(text("ALTER TABLE lead_communication_queue ADD COLUMN IF NOT EXISTS greeting_state VARCHAR(30);"))

        # Lead Group Notification Queue extensions
        conn.execute(text("ALTER TABLE lead_group_notification_queue ADD COLUMN IF NOT EXISTS fresh_lead_only BOOLEAN DEFAULT TRUE;"))
        conn.execute(text("ALTER TABLE lead_group_notification_queue ADD COLUMN IF NOT EXISTS correlation_id VARCHAR(64);"))
        conn.execute(text("ALTER TABLE lead_group_notification_queue ADD COLUMN IF NOT EXISTS transport VARCHAR(20) DEFAULT 'baileys';"))

        # ── Dedicated Email-Only Pacing Queue table ────────────────────
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS email_pacing_queue (
                id                SERIAL PRIMARY KEY,
                lead_id           INTEGER NOT NULL UNIQUE REFERENCES leads(id) ON DELETE CASCADE,
                correlation_id    VARCHAR(64) NOT NULL,
                status            VARCHAR(30) NOT NULL DEFAULT 'QUEUED',
                scheduled_send_at TIMESTAMPTZ NOT NULL,
                attempts          INTEGER NOT NULL DEFAULT 0,
                last_error        TEXT,
                worker_id         VARCHAR(100),
                locked_until      TIMESTAMPTZ,
                sent_at           TIMESTAMPTZ,
                created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at        TIMESTAMPTZ
            );
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_email_pacing_lead_id ON email_pacing_queue(lead_id);"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_email_pacing_status ON email_pacing_queue(status);"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_email_pacing_scheduled_at ON email_pacing_queue(scheduled_send_at);"))

        # ── Dedicated WhatsApp Pacing State table ──────────────────
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS whatsapp_pacing_state (
                id                INTEGER PRIMARY KEY DEFAULT 1,
                last_send_at      TIMESTAMPTZ,
                last_relink_at    TIMESTAMPTZ,
                hourly_send_count INTEGER NOT NULL DEFAULT 0,
                hour_window_start TIMESTAMPTZ,
                updated_at        TIMESTAMPTZ DEFAULT NOW()
            );
        """))

        # Lead table column extensions
        conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS scheduled_email_time TIMESTAMPTZ;"))
        conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS email_attempts INTEGER DEFAULT 0;"))
        conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS email_last_attempt TIMESTAMPTZ;"))
        conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS email_worker_id VARCHAR(100);"))
        conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS email_locked_until TIMESTAMPTZ;"))
        conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS email_sent_at TIMESTAMPTZ;"))
        conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS email_error TEXT;"))

        # Outbound events and awareness followups extensions
        conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS suppression_reason TEXT;"))
        conn.execute(text("ALTER TABLE lead_email_followups ADD COLUMN IF NOT EXISTS error_detail TEXT;"))

        # LangGraph State & Metrics tables
        # Automatically created by metadata.create_all(bind=engine), we just commit.
        conn.commit()
    logger.info("Schema migration successful (conversation_state, memory_v2, handoff, tracing, quality, priority, email_threads, inbound_email_log, lead_email_followups, lead_communication_queue, email_pacing_queue, whatsapp_pacing_state, and langgraph tables verified/added)")
except Exception as e:
    logger.error(f"Schema migration error: {e}")



# ---------------------------------------------------------------------------
# Application lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Startup / shutdown lifecycle manager.

    Startup tasks:
      - Log configuration summary
      - Validate critical environment variables
      - Verify TeleCRM token
      - Start polling scheduler (if enabled)

    Shutdown tasks:
      - Stop scheduler gracefully
    """
    logger.info("=" * 60)
    logger.info("CRM WhatsApp Integration starting up")
    logger.info(f"  Architecture          : Polling / Sync API")
    logger.info(f"  TeleCRM enabled       : {settings.TELECRM_ENABLED}")
    logger.info(f"  TeleCRM polling enab. : {settings.TELECRM_POLLING_ENABLED}")
    logger.info(f"  TeleCRM Sync API URL  : {settings.telecrm_sync_url}")
    logger.info(f"  Access token set      : {bool(settings.TELECRM_ACCESS_TOKEN)}")
    logger.info(f"  Poll interval         : {settings.TELECRM_PULL_INTERVAL_SECONDS}s")
    logger.info(f"  WhatsApp bridge URL   : {settings.WHATSAPP_BRIDGE_URL}")
    logger.info(f"  CRM group (protected) : {settings.CRM_UPDATES_GROUP_NAME}")
    _wvt = settings.WHATSAPP_VERIFY_TOKEN
    logger.info(f"  WHATSAPP_VERIFY_TOKEN : {'SET' if _wvt else 'NOT SET ⚠️'}")
    logger.info("=" * 60)

    logger.info("DATABASE_READY | Database connection and table schema verified")
    logger.info("CONFIG_READY | Configuration and environment parameters loaded")

    # ── Initialize RetrievalRouter Singleton & RAG ──────────────────────────
    logger.info("RAG_INITIALIZATION | Initializing RetrievalRouter and preloading models...")
    from app.knowledge.router import get_retrieval_router
    from app.services.ai_gateway import AIGateway
    router_instance = get_retrieval_router()
    AIGateway.set_router(router_instance)

    # ── Log Version & Build Diagnostics (Section 20 & 49) ───────────────────
    app_ver = os.getenv("APP_VERSION", "7.3.0-followup-reactivation")
    git_sha = os.getenv("GIT_COMMIT_SHA", "dev-local")
    docker_sha = os.getenv("DOCKER_IMAGE_SHA", "dev-local")
    kb_ver = os.getenv("KB_VERSION", "7.3.0-followup-reactivation")
    rag_ver = os.getenv("RAG_VERSION", "7.3.0-followup-reactivation")
    build_ts = os.getenv("BUILD_TIMESTAMP", datetime.now(timezone.utc).isoformat())
    from app.services.semantic_cache import get_semantic_cache
    sem_cache = get_semantic_cache()
    sem_cache_ver = sem_cache.kb_version
    logger.info(
        f"STARTUP_DIAGNOSTICS | APP_VERSION={app_ver} | GIT_COMMIT_SHA={git_sha} | "
        f"DOCKER_IMAGE_SHA={docker_sha} | KB_VERSION={kb_ver} | RAG_VERSION={rag_ver} | "
        f"SEMANTIC_CACHE_VERSION={sem_cache_ver} | BUILD_TIMESTAMP={build_ts}"
    )

    # Startup Version Agreement Validation (Section T)
    allow_skew = os.getenv("ALLOW_VERSION_SKEW", "false").lower() == "true"
    if not allow_skew:
        if not (app_ver == kb_ver == rag_ver == sem_cache_ver):
            skew_msg = (
                f"VERSION_SKEW_DETECTED | APP_VERSION={app_ver} | KB_VERSION={kb_ver} | "
                f"RAG_VERSION={rag_ver} | SEMANTIC_CACHE_VERSION={sem_cache_ver}"
            )
            logger.error(skew_msg)
            raise RuntimeError(f"Startup halted: version skew detected. {skew_msg}")
    logger.info(
        f"VERSION_VALIDATION_PASSED | app_version={app_ver} | rag_version={rag_ver} | "
        f"kb_version={kb_ver} | semantic_cache_version={sem_cache_ver}"
    )

    try:
        from app.knowledge.embedding_service import get_embedding_service
        from app.knowledge.reranker import get_reranker
        from app.services.ai_service import _get_async_groq_client
        from app.knowledge.knowledge_service import get_knowledge_service
        embed_service = get_embedding_service()
        reranker = get_reranker()
        _get_async_groq_client()
        kp = get_knowledge_service()
        if hasattr(kp, "initialize") and not getattr(kp, "initialized", False):
            kp.initialize()
        ready_colls = getattr(kp, "_ready_collections", [])

        # 11-Query RAG Readiness Smoke Test Gate (Section 20 & 49)
        logger.info("RAG_SMOKE_TEST_GATE | Executing 11-query readiness verification...")
        probe_emb = embed_service.embed_query("Data Analytics course curriculum")
        assert probe_emb is not None and len(probe_emb) == 1024, "Embedding probe failed: dim != 1024"

        faq_retriever = kp.retrievers.get("faq")
        assert faq_retriever and faq_retriever.bm25 is not None, "FAQ BM25 probe failed"

        faq_store = kp.vector_stores.get("faq")
        assert faq_store and faq_store.index is not None and faq_store.index.ntotal > 0, "FAQ FAISS probe failed"

        probe_rerank = reranker.rerank("fee", [({"text": "The fee is 45k", "metadata": {"chunk_id": "c1"}}, 0.5)], top_n=1)
        assert probe_rerank is not None, "Reranker probe failed"

        from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine
        c_match = CanonicalFactResolutionEngine.match_canonical_faq("what is the fee?")
        assert c_match is not None, "Canonical FAQ probe failed"

        smoke_queries = [
            ("curriculum", "Data Analytics curriculum"),
            ("mode", "What is the learning mode?"),
            ("fees", "What is the fee?"),
            ("process", "How to join the program?"),
            ("organization", "Tell me about Analytics Avenue"),
            ("transition", "Can I switch from non-tech domain?"),
        ]
        for label, q_text in smoke_queries:
            s_res = await kp.retrieve_context_async(q_text, source="conversational", request_id=f"startup_smoke_{label}")
            assert s_res and len(s_res.get("final_chunks", [])) > 0, f"Smoke test query failed for {label}"

        app.state.RAG_READY = True
        app.state.RAG_DEGRADED = False
        logger.info(
            f"RAG_READY=true | 11_smoke_tests=PASSED | embedding_service=ACTIVE | dim={len(probe_emb)} | "
            f"reranker=ACTIVE | knowledge_service=ACTIVE | collections_ready={list(ready_colls)}"
        )
    except Exception as _rag_init_err:
        app.state.RAG_READY = False
        app.state.RAG_DEGRADED = True
        logger.critical(
            f"RAG_DEGRADED=true | RAG_NOT_READY | embedding/reranker/smoke initialization failed | "
            f"error={_rag_init_err}",
            exc_info=True
        )

    # ── Outbound safety switch validation ────────────────────────────────
    settings.validate_outbound_safety()

    # ── CRM group protection validation ──────────────────────────────────
    settings.validate_crm_group()

    # ── SMTP / email service validation ──────────────────────────────────
    settings.validate_smtp()

    # ── TeleCRM Sync API validation ──────────────────────────────────────
    settings.validate_telecrm_sync()

    # ── TeleCRM token verification (non-blocking so slow APIs never delay HTTP readiness) ─
    _telecrm_verify_task: asyncio.Task | None = None
    if settings.TELECRM_ENABLED and settings.TELECRM_ACCESS_TOKEN:
        async def _verify_telecrm_startup() -> None:
            logger.info("Verifying TeleCRM access token...")
            telecrm_service = TeleCRMSyncService()
            try:
                token_valid = await asyncio.wait_for(telecrm_service.verify_token(), timeout=15.0)
                if token_valid:
                    logger.info("TELECRM_READY | Access token verified")
                else:
                    logger.warning(
                        "TELECRM_WARN | TeleCRM token verification returned false. Check TELECRM_ACCESS_TOKEN in .env"
                    )
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                logger.warning("TELECRM_WARN | TeleCRM token verification timed out during startup; polling will retry")
            except Exception as e:
                logger.warning(f"TELECRM_WARN | TeleCRM token verification error: {e}")

        _telecrm_verify_task = asyncio.create_task(_verify_telecrm_startup())
    else:
        logger.info("TELECRM_READY | TeleCRM sync disabled or token empty")

    # ── Start Schedulers ──────────────────────────────────────────────────
    if settings.TELECRM_ENABLED and settings.RUN_TELECRM_SCHEDULER:
        if not getattr(settings, "TELECRM_POLLING_ENABLED", False):
            logger.warning(
                "TELECRM_POLL_PAUSED | TeleCRM polling is disabled by configuration (TELECRM_POLLING_ENABLED=false). "
                "Scheduler will NOT be started."
            )
        else:
            logger.info("Starting TeleCRM polling scheduler...")
            scheduler = get_scheduler()
            await scheduler.start()

    if settings.RUN_CAMPAIGN_SCHEDULER:
        logger.info("Starting Avy campaign drip scheduler...")
        campaign_scheduler = get_campaign_scheduler()
        await campaign_scheduler.start()

    # ── Initialize User Inbound Queue Workers at Startup ────────────────
    from app.api.webhooks import initialize_user_queue_manager
    initialize_user_queue_manager()

    # Start Bridge Readiness Watcher for legacy CRM group notifications
    from app.services.bridge_readiness import get_bridge_readiness_watcher
    watcher = get_bridge_readiness_watcher()
    await watcher.start()

    if settings.RUN_OUTBOUND_QUEUE:
        from app.services.outbound_queue import get_outbound_queue
        await get_outbound_queue().start()
        logger.info("OUTBOUND_WORKERS_READY | Outbound queue workers started successfully")

    if settings.RUN_EMAIL_POLLER:
        from app.services.email_poller import EmailPollingScheduler
        EmailPollingScheduler.start()

    if settings.RUN_AWARENESS_SCHEDULER:
        await get_awareness_scheduler().start()

    # Dedicated Pacing & Notification Schedulers
    from app.services.email_pacing_scheduler import get_email_pacing_scheduler
    await get_email_pacing_scheduler().start()

    from app.services.whatsapp_pacing_scheduler import get_whatsapp_pacing_scheduler
    await get_whatsapp_pacing_scheduler().start()

    from app.services.lead_notification_scheduler import get_lead_notification_scheduler
    await get_lead_notification_scheduler().start()

    logger.info("SCHEDULERS_STARTED | All background schedulers initialized")

    # ── Start Queue Workers & Lifecycle Scanners ─────────────────────────
    if settings.COMMUNICATION_QUEUE_ENABLED:
        from app.services.lead_communication_queue import get_lead_comm_queue_service
        await get_lead_comm_queue_service().start()

    # Apply Startup Watermark Skip to Prevent Stale Group Replays
    db_stale = SessionLocal()
    try:
        skipped_stale = crud.mark_stale_group_notifications_skipped(db_stale)
        if skipped_stale > 0:
            logger.info(f"STARTUP_WATERMARK_APPLIED | skipped_stale_group_notifications={skipped_stale}")
    except Exception as _stale_err:
        logger.warning(f"Error applying startup watermark on group notification queue: {_stale_err}")
    finally:
        db_stale.close()

    # Auto-seed missing awareness follow-up sequences asynchronously so startup
    # never blocks HTTP readiness or starves the asyncio event loop.
    _awareness_seed_task: asyncio.Task | None = None
    if settings.OUTBOUND_AUTOMATION_ENABLED:
        def _seed_awareness_sync() -> int:
            db_seed = SessionLocal()
            try:
                return crud.auto_seed_missing_awareness_sequences(
                    db_seed,
                    window_start_hour=settings.AWARENESS_SEND_WINDOW_START_HOUR,
                    window_end_hour=settings.AWARENESS_SEND_WINDOW_END_HOUR,
                )
            finally:
                db_seed.close()

        async def _seed_awareness_bg() -> None:
            try:
                await asyncio.sleep(float(os.getenv("AWARENESS_STARTUP_SEED_DELAY_SECONDS", "15")))
                seeded_count = await asyncio.to_thread(_seed_awareness_sync)
                if seeded_count > 0:
                    logger.info(f"STARTUP_AWARENESS_SEEDED | seeded_leads={seeded_count}")
            except asyncio.CancelledError:
                raise
            except Exception as _seed_err:
                logger.warning(f"Error auto-seeding awareness sequences on startup: {_seed_err}")

        _awareness_seed_task = asyncio.create_task(_seed_awareness_bg())
    else:
        logger.info("STARTUP_AWARENESS_SEEDING_SKIPPED | OUTBOUND_AUTOMATION_ENABLED is False")

    from app.services.idle_detector import start_idle_detector_task
    start_idle_detector_task()

    from app.services.handoff_lifecycle import HandoffExpiryScanner
    HandoffExpiryScanner.start()

    # ── Start Smart Follow-Up Scheduler ──────────────────────────────────
    if getattr(settings, "RUN_FOLLOWUP_SCHEDULER", False):
        from app.services.followup_scheduler import get_followup_scheduler
        await get_followup_scheduler().start()
        logger.info("FOLLOWUP_SCHEDULER_INITIALIZED | Smart lead follow-up scheduler started")

    # ── Start Historical TeleCRM Campaign Worker (idles while PAUSED/disabled) ─
    from app.services.historical_telecrm_campaign_service import get_historical_telecrm_campaign_service
    await get_historical_telecrm_campaign_service().start_worker()

    logger.info("WORKERS_STARTED | Background workers and lifecycle tasks running")
    logger.info("APPLICATION_READY | Backend initialization sequence finished cleanly")
    logger.info("BACKEND_READY | All critical components healthy and ready for traffic")

    yield

    if _awareness_seed_task is not None and not _awareness_seed_task.done():
        _awareness_seed_task.cancel()
        try:
            await _awareness_seed_task
        except asyncio.CancelledError:
            pass

    if _telecrm_verify_task is not None and not _telecrm_verify_task.done():
        _telecrm_verify_task.cancel()
        try:
            await _telecrm_verify_task
        except asyncio.CancelledError:
            pass

    # ── Shutdown: Stop Historical TeleCRM Campaign Worker ───────────────
    try:
        from app.services.historical_telecrm_campaign_service import get_historical_telecrm_campaign_service
        await get_historical_telecrm_campaign_service().stop_worker()
    except Exception as _hist_stop_err:
        logger.warning(f"Error stopping Historical TeleCRM Campaign worker: {_hist_stop_err}")

    # ── Shutdown: Stop Smart Follow-Up Scheduler ─────────────────────────
    if getattr(settings, "RUN_FOLLOWUP_SCHEDULER", False):
        try:
            logger.info("Stopping smart lead follow-up scheduler...")
            from app.services.followup_scheduler import get_followup_scheduler
            await get_followup_scheduler().stop()
        except Exception as _fu_stop_err:
            logger.warning(f"Error stopping follow-up scheduler: {_fu_stop_err}")

    # ── Shutdown: Stop Lead Group Notification Scheduler ─────────────────
    try:
        logger.info("Stopping Lead Group Notification scheduler...")
        from app.services.lead_notification_scheduler import get_lead_notification_scheduler
        await get_lead_notification_scheduler().stop()
    except Exception as _ln_stop_err:
        logger.warning(f"Error stopping Lead Group Notification scheduler: {_ln_stop_err}")

    # ── Shutdown: Stop Dedicated WhatsApp Pacing Scheduler ────────────────
    try:
        logger.info("Stopping WhatsApp pacing scheduler...")
        from app.services.whatsapp_pacing_scheduler import get_whatsapp_pacing_scheduler
        await get_whatsapp_pacing_scheduler().stop()
    except Exception as _wa_stop_err:
        logger.warning(f"Error stopping WhatsApp pacing scheduler: {_wa_stop_err}")

    # ── Shutdown: Stop Dedicated Email Pacing Scheduler ────────────────────
    try:
        logger.info("Stopping email pacing scheduler...")
        from app.services.email_pacing_scheduler import get_email_pacing_scheduler
        await get_email_pacing_scheduler().stop()
    except Exception as _em_stop_err:
        logger.warning(f"Error stopping email pacing scheduler: {_em_stop_err}")

    # ── Shutdown: Stop Lead Communication Queue Worker ────────────────────
    if settings.COMMUNICATION_QUEUE_ENABLED:
        logger.info("Stopping lead communication queue worker...")
        from app.services.lead_communication_queue import get_lead_comm_queue_service
        await get_lead_comm_queue_service().stop()

    # ── Shutdown: Stop KMS Watcher ───────────────────────────────────────

    try:
        from app.services.knowledge_base import get_knowledge_provider
        from app.knowledge.knowledge_service import EnterpriseKnowledgeService
        kp = get_knowledge_provider()
        if isinstance(kp, EnterpriseKnowledgeService) and kp.watcher:
            logger.info("Stopping KMS directory watcher...")
            await kp.watcher.stop()
    except Exception as e:
        logger.error(f"Failed to stop KMS watcher: {e}")

    # ── Shutdown: Stop Email poller ───────────────────────────────────────
    if settings.RUN_EMAIL_POLLER:
        logger.info("Stopping email IMAP poller...")
        from app.services.email_poller import EmailPollingScheduler
        EmailPollingScheduler.stop()

    # ── Shutdown: Stop Awareness Scheduler ───────────────────────────────
    if settings.RUN_AWARENESS_SCHEDULER:
        logger.info("Stopping awareness email scheduler...")
        await get_awareness_scheduler().stop()

    # ── Shutdown: Stop Outbound message queue ────────────────────────────
    if settings.RUN_OUTBOUND_QUEUE:
        logger.info("Stopping outbound message queue...")
        from app.services.outbound_queue import get_outbound_queue
        await get_outbound_queue().stop()

    # Stop Bridge Readiness Watcher
    from app.services.bridge_readiness import get_bridge_readiness_watcher
    await get_bridge_readiness_watcher().stop()
    logger.info("Bridge readiness watcher stopped")

    # ── Shutdown: Stop campaign scheduler ────────────────────────────────
    if settings.RUN_CAMPAIGN_SCHEDULER:
        logger.info("Stopping Avy campaign drip scheduler...")
        await get_campaign_scheduler().stop()

    # ── Shutdown: Stop TeleCRM scheduler ─────────────────────────────────
    if settings.TELECRM_ENABLED and settings.RUN_TELECRM_SCHEDULER:
        logger.info("Stopping TeleCRM polling scheduler...")
        scheduler = get_scheduler()
        await scheduler.stop()

    # ── Shutdown: Stop Handoff Expiry Scanner ──────────────────────────────
    from app.services.handoff_lifecycle import HandoffExpiryScanner
    HandoffExpiryScanner.stop()

    # ── Shutdown: Stop User Queue Manager ──────────────────────────────────
    try:
        from app.api.webhooks import get_user_queue_manager
        get_user_queue_manager().stop()
    except Exception:
        pass

    logger.info("CRM WhatsApp Integration shutting down.")



# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

app = FastAPI(
    title="CRM WhatsApp Integration API",
    description=(
        "Polling-based integration between TeleCRM (Sync API) and WhatsApp "
        "with AI assistant.  Leads are fetched via background scheduler polling "
        "TeleCRM Sync API every 30 seconds."
    ),
    version="3.0.0",
    lifespan=lifespan,
)

# ---------------------------------------------------------------------------
# CORS middleware
# ---------------------------------------------------------------------------

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Routers
# ---------------------------------------------------------------------------

# Production routing (Nginx strips /api prefix before forwarding)
app.include_router(webhooks.router)
app.include_router(whatsapp.router)
app.include_router(leads.router)
app.include_router(conversations.router)
app.include_router(diagnostic.router)
app.include_router(telecrm_sync.router)
app.include_router(awareness_router_module.router)
# WhatsApp Cloud API webhook — /webhook/whatsapp (no /api prefix — Meta calls this directly)
app.include_router(whatsapp_cloud.router)
# Enterprise RAG Evaluation & Dashboard router
app.include_router(rag_evaluation.router)
app.include_router(rag_evaluation.router, prefix="/api/v1")
# Catch-up campaign operator endpoints
app.include_router(catchup.router)
# Historical TeleCRM campaign admin endpoints
app.include_router(historical_telecrm_campaign.router)
# Standalone consent capture & revocation portal
app.include_router(consent.router)
# WhatsApp Message Failures analytics endpoints
app.include_router(whatsapp_failures_router.router)

# Development routing fallback (direct uvicorn access / Vite proxy without rewrite)
app.include_router(webhooks.router, prefix="/api")
app.include_router(whatsapp.router, prefix="/api")
app.include_router(leads.router, prefix="/api")
app.include_router(conversations.router, prefix="/api")
app.include_router(diagnostic.router, prefix="/api")
app.include_router(telecrm_sync.router, prefix="/api")
app.include_router(awareness_router_module.router, prefix="/api")
app.include_router(rag_evaluation.router, prefix="/api")
# Also available under /api/webhook/whatsapp for local dev / testing
app.include_router(whatsapp_cloud.router, prefix="/api")
app.include_router(catchup.router, prefix="/api")
app.include_router(historical_telecrm_campaign.router, prefix="/api")
# Standalone consent capture & revocation portal (dev/nginx /api proxy prefix)
app.include_router(consent.router, prefix="/api")
# WhatsApp Failures analytics (dev proxy prefix)
app.include_router(whatsapp_failures_router.router, prefix="/api")



# ---------------------------------------------------------------------------
# Core endpoints
# ---------------------------------------------------------------------------

@app.get("/", tags=["health"])
async def root() -> dict[str, str]:
    return {
        "message": "CRM WhatsApp Integration API",
        "version": "3.0.0",
        "architecture": "polling (TeleCRM Sync API)",
        "status": "running",
    }


def _get_queue_depth_safe(queue: Any) -> int:
    """
    Resolve the outbound queue depth without assuming a specific internal
    implementation. Tries, in order:
      1. queue.get_queue_depth()  (preferred explicit API)
      2. queue.qsize()            (queue object itself is a Queue-like)
      3. queue.queue.qsize()      (legacy: wraps an asyncio.Queue as .queue)
    Never raises — falls back to -1 and logs on any failure so that
    /health can never 500 because of this metric.
    """
    if not queue:
        return 0
    try:
        if hasattr(queue, "get_queue_depth"):
            return queue.get_queue_depth()
        if hasattr(queue, "qsize"):
            return queue.qsize()
        if hasattr(queue, "queue") and hasattr(queue.queue, "qsize"):
            return queue.queue.qsize()
        logger.warning(
            "OutboundQueue has no known depth accessor "
            "(get_queue_depth/qsize/.queue.qsize); reporting -1"
        )
        return -1
    except Exception:
        logger.exception("Unable to determine outbound queue depth")
        return -1


def _get_pending_dedup_count_safe(queue: Any) -> int:
    """Resolve pending dedup task count defensively, mirroring the same
    fallback philosophy as _get_queue_depth_safe."""
    if not queue:
        return 0
    try:
        pending = getattr(queue, "_pending_tasks", None)
        if pending is None:
            return 0
        return len(pending)
    except Exception:
        logger.exception("Unable to determine pending dedup task count")
        return -1


def _probe_db_sync() -> None:
    """Execute a lightweight local DB connectivity probe in a worker thread."""
    from app.database import engine
    from sqlalchemy import text
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))


@app.get("/health/ready", tags=["health"])
async def readiness_check() -> JSONResponse:
    """
    Lightweight startup/container readiness probe.

    Checks ONLY local database connectivity off the asyncio event loop — never
    calls external services (WhatsApp bridge, TeleCRM, Meta, SMTP, or Groq)
    so Docker health checks cannot deadlock or block the event loop.
    """
    probe_timeout = float(os.getenv("READINESS_DB_TIMEOUT_SECONDS", "3.0"))
    try:
        await asyncio.wait_for(asyncio.to_thread(_probe_db_sync), timeout=probe_timeout)
    except asyncio.TimeoutError:
        logger.error(f"READINESS_DB_CHECK_TIMEOUT | timeout={probe_timeout}s")
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "database": "timeout"},
        )
    except Exception as e:
        logger.error(f"READINESS_DB_CHECK_FAILED | error={e}")
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "database": "unhealthy"},
        )
    return JSONResponse(
        status_code=200,
        content={"status": "ready", "database": "healthy"},
    )


@app.get("/health", tags=["health"])
async def health_check() -> JSONResponse:
    # 1. Scheduler Status
    scheduler = get_scheduler()
    status = scheduler.get_sync_status()

    # 2. DB Status (executed off the event loop with bounded timeout)
    db_status = "healthy"
    probe_timeout = float(os.getenv("READINESS_DB_TIMEOUT_SECONDS", "3.0"))
    try:
        await asyncio.wait_for(asyncio.to_thread(_probe_db_sync), timeout=probe_timeout)
    except asyncio.TimeoutError:
        db_status = f"unhealthy: db probe timed out after {probe_timeout}s"
    except Exception as e:
        db_status = f"unhealthy: {e}"

    # 3. WhatsApp Status
    from app.services.whatsapp_service import WhatsAppService
    ws = WhatsAppService()
    wa_status = await ws.get_connection_status()

    # 4. KMS Status
    kms_health = {"status": "unknown"}
    kms_status = "unknown"
    kms_init_error = None
    try:
        from app.services.knowledge_base import get_knowledge_provider
        from app.knowledge.knowledge_service import EnterpriseKnowledgeService
        kp = get_knowledge_provider()
        if isinstance(kp, EnterpriseKnowledgeService):
            diag = kp.get_diagnostics()
            kms_health = diag.get("health", {"status": "healthy"})
            if getattr(kp, "initialized", False):
                kms_status = "ready"
            elif getattr(kp, "init_error", None):
                kms_status = "error"
                kms_init_error = str(kp.init_error)
            else:
                kms_status = "initializing"
    except Exception:
        pass

    # 5. Outbound Queue Status
    from app.services.outbound_queue import get_outbound_queue
    queue = get_outbound_queue()
    queue_depth = _get_queue_depth_safe(queue)
    pending_tasks_count = _get_pending_dedup_count_safe(queue)

    # 6. Circuit Breakers
    cb_status = {}
    try:
        from app.services.circuit_breaker import get_circuit_breakers
        cb_status = get_circuit_breakers().get_all_status()
    except Exception:
        pass

    # 7. Memory
    rss_mb = 0
    try:
        import psutil
        import os as _os
        proc = psutil.Process(_os.getpid())
        rss_mb = round(proc.memory_info().rss / 1024 / 1024, 1)
    except Exception:
        pass

    # 8. Semantic Cache
    cache_metrics = {}
    try:
        from app.services.semantic_cache import get_semantic_cache
        cache_metrics = get_semantic_cache().get_metrics()
    except Exception:
        pass

    # Component level checks with strict error isolation
    components = {
        "database": db_status,
        "telecrm": "running" if status.get("scheduler_running") else ("disabled" if not getattr(settings, "TELECRM_POLLING_ENABLED", False) else "stopped"),
        "email_service": "healthy" if settings.SMTP_HOST else "not_configured",
        "email_circuit_breaker": cb_status.get("smtp_gmail", "CLOSED"),
        "baileys_group_bridge": "connected" if wa_status in ("connected", "ready") else wa_status,
        "meta_cloud_api": "configured" if settings.WHATSAPP_CLOUD_ACCESS_TOKEN and settings.WHATSAPP_PHONE_NUMBER_ID else "missing_credentials",
        "groq_gpt_oss_120b": cb_status.get("groq_api", "CLOSED"),
        "rag": kms_status,
        "langgraph": "ready" if getattr(settings, "GROQ_API_KEY", "") else "missing_groq_key",
        "outbound_queue": "healthy" if queue_depth >= 0 else "degraded",
    }

    overall_status = "healthy"
    if "unhealthy" in db_status or kms_health.get("status") == "unhealthy" or kms_status == "error":
        overall_status = "unhealthy"
    elif wa_status == "disconnected" or kms_status != "ready" or cb_status.get("groq_api") == "OPEN":
        overall_status = "degraded"

    # 9. Retrieval Metrics (isolated so /health can never 500)
    retrieval_metrics_recent: dict[str, Any] = {}
    try:
        from app.knowledge.retrieval_metrics import get_retrieval_metrics
        rm = get_retrieval_metrics()
        if hasattr(rm, "get_rolling_summary"):
            retrieval_metrics_recent = rm.get_rolling_summary(n=100)
    except Exception:
        pass

    return JSONResponse(
        status_code=200,
        content={
            "status": overall_status,
            "service": "crm-whatsapp-integration",
            "telecrm_mode": "polling",
            "telecrm_polling_enabled": getattr(settings, "TELECRM_POLLING_ENABLED", False),
            "telecrm_status": status.get("polling_status", "DISABLED_BY_CONFIG" if not getattr(settings, "TELECRM_POLLING_ENABLED", False) else "RUNNING"),
            "outbound_automation_enabled": settings.OUTBOUND_AUTOMATION_ENABLED,
            "components": components,
            "db_status": db_status,
            "whatsapp_bridge_status": wa_status,
            "scheduler_running": status.get("scheduler_running", False),
            "last_sync": status.get("last_successful_sync"),
            "kms_status": kms_status,
            "kms_init_error": kms_init_error,
            "kms_health": kms_health,
            "meta_greeting_template": {
                "name": getattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1"),
                "language": getattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US"),
            },
            "timeouts": {
                "watchdog_timeout_seconds": getattr(settings, "WATCHDOG_TIMEOUT_SECONDS", 15.0),
                "groq_timeout_seconds": getattr(settings, "GROQ_TIMEOUT_SECONDS", 15.0),
                "rag_rerank_timeout_ms": getattr(settings, "RAG_RERANK_TIMEOUT_MS", 1500),
                "retriever_node_timeout_seconds": float(getattr(settings, "RAG_RERANK_TIMEOUT_MS", 1500)) / 1000.0 + 1.0,
                "llm_node_timeout_seconds": getattr(settings, "LLM_NODE_TIMEOUT_SECONDS", 12.0),
                "qa_validation_timeout_seconds": getattr(settings, "QA_VALIDATION_TIMEOUT_SECONDS", 2.0),
            },
            "outbound_queue": {
                "depth": queue_depth,
                "pending_dedup_keys": pending_tasks_count
            },
            "circuit_breakers": cb_status,
            "system_memory_mb": rss_mb,
            "semantic_cache": cache_metrics,
            "retrieval_metrics_recent": retrieval_metrics_recent,
        },
    )


@app.get("/knowledge/diagnostics", tags=["knowledge"])
async def get_kms_diagnostics() -> JSONResponse:
    """
    KMS diagnostics endpoint. Exposes health, versions, and analytics stats.
    """
    try:
        from app.services.knowledge_base import get_knowledge_provider
        from app.knowledge.knowledge_service import EnterpriseKnowledgeService
        kp = get_knowledge_provider()
        if isinstance(kp, EnterpriseKnowledgeService):
            return JSONResponse(status_code=200, content=kp.get_diagnostics())
        return JSONResponse(status_code=400, content={"error": "Enterprise KMS is not running"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/knowledge/stats", tags=["knowledge"])
async def get_kms_stats() -> JSONResponse:
    """
    KMS index statistics endpoint.
    """
    try:
        from app.services.knowledge_base import get_knowledge_provider
        from app.knowledge.knowledge_service import EnterpriseKnowledgeService
        kp = get_knowledge_provider()
        if isinstance(kp, EnterpriseKnowledgeService):
            diag = kp.get_diagnostics()
            return JSONResponse(status_code=200, content={"index_stats": diag.get("index_stats", [])})
        return JSONResponse(status_code=400, content={"error": "Enterprise KMS is not running"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@app.get("/knowledge/version", tags=["knowledge"])
async def get_kms_versions() -> JSONResponse:
    """
    Exposes version, hashes, last_updated, chunk count, and embedding models of all collections.
    """
    try:
        from app.services.knowledge_base import get_knowledge_provider
        from app.knowledge.knowledge_service import EnterpriseKnowledgeService
        kp = get_knowledge_provider()
        if not isinstance(kp, EnterpriseKnowledgeService):
            return JSONResponse(status_code=400, content={"error": "Enterprise KMS is not running"})

        versions = {}
        for name, store in kp.vector_stores.items():
            versions[name] = {
                "version": store.version,
                "last_updated": store.last_updated,
                "file_hashes": store.file_hashes,
                "chunk_count": len(store.chunks),
                "embedding_model": "BAAI/bge-m3",
                "chunking_strategy": "semantic",
                "source_files": list(store.file_hashes.keys()) if store.file_hashes else []
            }
        return JSONResponse(status_code=200, content={"collections": versions})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/knowledge/metrics", tags=["knowledge"])
async def get_system_metrics() -> JSONResponse:
    """
    Expose real-time metrics including token counts, cache hits, quality scoring failures,
    circuit breaker status, and semantic cache stats.
    """
    try:
        from app.services.metrics import get_metrics_registry
        from app.services.semantic_cache import get_semantic_cache
        from app.services.circuit_breaker import get_circuit_breakers

        registry = get_metrics_registry()
        metrics = registry.get_metrics().model_dump()

        # Add semantic cache metrics
        cache = get_semantic_cache()
        metrics["semantic_cache"] = cache.get_metrics()

        # Add circuit breaker statuses
        breakers = get_circuit_breakers()
        metrics["circuit_breakers"] = breakers.get_all_status()

        return JSONResponse(status_code=200, content=metrics)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})



# ---------------------------------------------------------------------------
# WebSocket
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    await manager.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            await manager.broadcast({"received": data})
    except WebSocketDisconnect:
        manager.disconnect(websocket)
        logger.info("WebSocket client disconnected")