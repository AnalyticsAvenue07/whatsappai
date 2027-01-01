"""
Real PostgreSQL regression tests for:
  - Legacy VARCHAR(20) truncation reproduction (`HELD_FOR_QUALITY_ASSESSMENT`, 27 chars)
  - Idempotent migration widening communication_events + leads + workflow status columns to VARCHAR(64)
  - `verify_live_schema` failing before migration and passing after
  - Transaction rollback safety after Meta accepts a message and DB commit fails
    (no PendingRollbackError / InFailedSqlTransaction, NO duplicate Meta resend!)
  - Idempotent recovery of communication event 349 for lead 166 using existing WAMID
    (dry-run, apply, re-run idempotency, never resends to Meta)
  - Subsequent Meta delivery webhook reconciliation (`sent` -> `delivered` -> `read`,
    duplicate `delivered`, and `failed`) on real PostgreSQL
  - Recovery script monotonicity (never downgrades `DELIVERED` back to `HELD_FOR_QUALITY_ASSESSMENT`)

Runs inside an isolated temporary PostgreSQL schema (`test_pg_mig_<hex>`) and drops ONLY
that schema on teardown. Never resets PostgreSQL or touches existing `public` rows.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dotenv import load_dotenv
from psycopg2.errors import StringDataRightTruncation
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import DataError
from sqlalchemy.orm import sessionmaker

from app import models
from app.api.whatsapp_cloud import _dispatch_status_update
from app.config import settings
from app.database_migration import apply_migrations, verify_live_schema
from app.scripts.recover_event_349_lead_166 import recover_event, run_recovery_cli
from app.services.lead_communication_queue import LeadCommunicationQueueService
from app.services.whatsapp_client import WhatsAppClient

_WAMID_166 = "wamid.HBgMOTE5MDI1Mjc5NTQ3FQIAERgSRUZDRDVDMTRGMzhDNzBCMjFDAA=="


def _load_pg_url() -> str:
    env_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".env"))
    load_dotenv(env_path)
    url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL") or ""
    if not url.startswith("postgresql"):
        pytest.skip("PostgreSQL DATABASE_URL not configured; skipping real PostgreSQL test.")
    return url


def _create_legacy_schema_tables(engine) -> None:
    """Create minimal legacy PostgreSQL tables replicating production pre-fix VARCHAR widths."""
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE leads (
                id SERIAL PRIMARY KEY,
                lead_id VARCHAR UNIQUE,
                name VARCHAR,
                phone VARCHAR,
                email VARCHAR,
                status VARCHAR,
                source VARCHAR,
                source_normalized VARCHAR(32) DEFAULT 'UNKNOWN',
                fb_campaign_id VARCHAR(128),
                fb_ad_id VARCHAR(128),
                fb_form_id VARCHAR(128),
                source_timestamp TIMESTAMPTZ,
                permission_evidence JSON,
                data JSON,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ,
                first_seen_at TIMESTAMPTZ,
                last_seen_at TIMESTAMPTZ,
                email_status VARCHAR(50) NOT NULL DEFAULT 'NOT_CREATED',
                whatsapp_status VARCHAR(50) NOT NULL DEFAULT 'NOT_CREATED',
                welcome_email_sent BOOLEAN NOT NULL DEFAULT FALSE,
                welcome_whatsapp_sent BOOLEAN NOT NULL DEFAULT FALSE,
                welcome_sent_at TIMESTAMPTZ,
                notification_sent BOOLEAN NOT NULL DEFAULT FALSE,
                status_updated_at TIMESTAMPTZ,
                status_source VARCHAR(50) DEFAULT 'telecrm',
                last_synced_at TIMESTAMPTZ,
                status_version INTEGER NOT NULL DEFAULT 0,
                last_status_email_sent VARCHAR(100),
                last_status_email_sent_at TIMESTAMPTZ,
                telecrm_push_pending BOOLEAN NOT NULL DEFAULT FALSE,
                telecrm_push_error TEXT,
                scheduled_email_time TIMESTAMPTZ,
                email_attempts INTEGER NOT NULL DEFAULT 0,
                email_last_attempt TIMESTAMPTZ,
                email_worker_id VARCHAR(100),
                email_locked_until TIMESTAMPTZ,
                email_sent_at TIMESTAMPTZ,
                email_error TEXT,
                historical_import BOOLEAN NOT NULL DEFAULT FALSE,
                communication_pending BOOLEAN NOT NULL DEFAULT TRUE,
                last_customer_message_at TIMESTAMPTZ,
                migrated_to_meta_api BOOLEAN NOT NULL DEFAULT TRUE,
                opted_out BOOLEAN NOT NULL DEFAULT FALSE,
                opted_out_at TIMESTAMPTZ,
                email_opted_out BOOLEAN NOT NULL DEFAULT FALSE,
                email_opted_out_at TIMESTAMPTZ,
                whatsapp_opted_out BOOLEAN NOT NULL DEFAULT FALSE,
                whatsapp_opted_out_at TIMESTAMPTZ,
                awaiting_response BOOLEAN NOT NULL DEFAULT FALSE,
                conversation_state VARCHAR(50) NOT NULL DEFAULT 'NEW',
                funnel_stage VARCHAR(50) DEFAULT 'DISCOVERY',
                dialogue_phase VARCHAR(50),
                conversation_stage VARCHAR(100),
                last_message_time TIMESTAMPTZ,
                is_duplicate BOOLEAN NOT NULL DEFAULT FALSE,
                canonical_lead_id INTEGER,
                campaign_day_sent INTEGER NOT NULL DEFAULT 0,
                campaign_started_at TIMESTAMPTZ,
                handoff_at TIMESTAMPTZ,
                handoff_reason VARCHAR(255),
                handoff_active BOOLEAN NOT NULL DEFAULT FALSE,
                handoff_started_at TIMESTAMPTZ,
                consultation_requested BOOLEAN NOT NULL DEFAULT FALSE,
                conversation_started_notified_at TIMESTAMPTZ,
                memory_v2 JSON,
                greeting_sent_at TIMESTAMPTZ,
                followup_1_sent_at TIMESTAMPTZ,
                followup_2_sent_at TIMESTAMPTZ,
                followup_3_sent_at TIMESTAMPTZ,
                followup_4_sent_at TIMESTAMPTZ,
                initial_followup_sequence_stopped BOOLEAN NOT NULL DEFAULT FALSE,
                sequence_stop_reason VARCHAR(100),
                last_proactive_message_at TIMESTAMPTZ,
                memory_followup_sent_at TIMESTAMPTZ,
                memory_followup_count INTEGER NOT NULL DEFAULT 0,
                marketing_opted_out BOOLEAN NOT NULL DEFAULT FALSE,
                marketing_opted_out_at TIMESTAMPTZ,
                conversation_stopped_at TIMESTAMPTZ,
                conversation_version INTEGER NOT NULL DEFAULT 1,
                post_conversation_followup_stopped BOOLEAN NOT NULL DEFAULT FALSE,
                post_conv_followup_15m_sent_at TIMESTAMPTZ,
                post_conv_followup_1h_sent_at TIMESTAMPTZ,
                last_provider_failure_at TIMESTAMPTZ,
                next_retry_at TIMESTAMPTZ,
                provider_retry_blocked BOOLEAN NOT NULL DEFAULT FALSE,
                greeting_delivered_at TIMESTAMPTZ,
                workflow_stage VARCHAR(50) NOT NULL DEFAULT 'CRM_RECEIVED',
                workflow_stage_updated_at TIMESTAMPTZ,
                workflow_last_error TEXT,
                workflow_next_retry_at TIMESTAMPTZ,
                workflow_attempts INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE communication_events (
                id SERIAL PRIMARY KEY,
                lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                channel VARCHAR(50) NOT NULL,
                message_type VARCHAR(50) NOT NULL,
                recipient VARCHAR(255),
                subject VARCHAR(500),
                message TEXT,
                delivery_status VARCHAR(20) NOT NULL DEFAULT 'sent',
                email_status VARCHAR(50),
                whatsapp_status VARCHAR(50),
                template_name VARCHAR(100),
                message_version VARCHAR(20),
                queue_lane VARCHAR(50),
                priority INTEGER NOT NULL DEFAULT 3,
                retry_count INTEGER NOT NULL DEFAULT 0,
                suppression_reason TEXT,
                wamid VARCHAR(255),
                failure_reason TEXT,
                provider_status VARCHAR(50),
                provider_error_code INTEGER,
                provider_error_title VARCHAR(255),
                provider_error_message TEXT,
                provider_error_details TEXT,
                provider_error_raw_sanitized JSON,
                provider_recipient_id VARCHAR(50),
                provider_timestamp TIMESTAMPTZ,
                failure_timestamp TIMESTAMPTZ,
                delivered_at TIMESTAMPTZ,
                read_at TIMESTAMPTZ,
                template_params JSON,
                scheduled_at TIMESTAMPTZ,
                sent_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT uq_lead_channel_msg_ver UNIQUE (lead_id, channel, message_type, message_version)
            );

            CREATE TABLE conversations (
                id SERIAL PRIMARY KEY,
                lead_id INTEGER REFERENCES leads(id),
                message TEXT,
                response TEXT,
                direction VARCHAR,
                whatsapp_message_id VARCHAR(255) UNIQUE,
                prompt_version VARCHAR(50),
                request_id VARCHAR(64),
                quality_score DOUBLE PRECISION,
                hit_type VARCHAR(30),
                timestamp TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE lead_communication_queue (
                id SERIAL PRIMARY KEY,
                lead_id INTEGER NOT NULL UNIQUE REFERENCES leads(id) ON DELETE CASCADE,
                correlation_id VARCHAR(64) NOT NULL,
                status VARCHAR(30) NOT NULL DEFAULT 'PENDING',
                queue_position INTEGER NOT NULL DEFAULT 1,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                scheduled_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                next_eligible_send_at TIMESTAMPTZ,
                expires_at TIMESTAMPTZ,
                priority INTEGER NOT NULL DEFAULT 1,
                task_category VARCHAR(30) NOT NULL DEFAULT 'ONBOARDING',
                transport VARCHAR(20) NOT NULL DEFAULT 'cloud_api',
                greeting_state VARCHAR(30),
                started_at TIMESTAMPTZ,
                completed_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ
            );

            CREATE TABLE email_pacing_queue (
                id SERIAL PRIMARY KEY,
                lead_id INTEGER NOT NULL UNIQUE REFERENCES leads(id) ON DELETE CASCADE,
                correlation_id VARCHAR(64) NOT NULL,
                status VARCHAR(30) NOT NULL DEFAULT 'QUEUED',
                scheduled_send_at TIMESTAMPTZ NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                worker_id VARCHAR(100),
                locked_until TIMESTAMPTZ,
                sent_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ
            );

            CREATE TABLE lead_group_notification_queue (
                id SERIAL PRIMARY KEY,
                lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                crm_lead_id VARCHAR,
                correlation_id VARCHAR(64),
                fresh_lead_only BOOLEAN NOT NULL DEFAULT TRUE,
                transport VARCHAR(20) NOT NULL DEFAULT 'baileys',
                payload JSON,
                status VARCHAR(30) NOT NULL DEFAULT 'PENDING',
                attempts INTEGER NOT NULL DEFAULT 0,
                sent_at TIMESTAMPTZ,
                error TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ
            );

            CREATE TABLE lead_email_followups (
                id SERIAL PRIMARY KEY,
                lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                stage INTEGER NOT NULL,
                template_name VARCHAR(100) NOT NULL,
                scheduled_at TIMESTAMPTZ NOT NULL,
                sent_at TIMESTAMPTZ,
                replied BOOLEAN NOT NULL DEFAULT FALSE,
                replied_at TIMESTAMPTZ,
                status VARCHAR(30) NOT NULL DEFAULT 'pending',
                error_detail TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE job_locks (
                id SERIAL PRIMARY KEY,
                lock_key VARCHAR(255) UNIQUE NOT NULL,
                acquired_at TIMESTAMPTZ DEFAULT NOW(),
                expires_at TIMESTAMPTZ
            );

            CREATE TABLE telecrm_sync_state (
                id INTEGER PRIMARY KEY DEFAULT 1,
                last_synced_at TIMESTAMPTZ,
                last_successful_sync TIMESTAMPTZ,
                last_processed_lead_id VARCHAR(255),
                total_leads_fetched INTEGER NOT NULL DEFAULT 0,
                total_new_leads_found INTEGER NOT NULL DEFAULT 0,
                consecutive_errors INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                token_hash VARCHAR(64),
                enterprise_hash VARCHAR(64),
                initial_sync_completed BOOLEAN NOT NULL DEFAULT TRUE,
                initial_sync_completed_at TIMESTAMPTZ,
                bridge_recovery_epoch TIMESTAMPTZ,
                recovery_generation INTEGER NOT NULL DEFAULT 0,
                lock_state VARCHAR(50) NOT NULL DEFAULT 'LIVE_MODE',
                fresh_lead_reconcile_last_id INTEGER DEFAULT 0,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE message_lifecycles (
                id SERIAL PRIMARY KEY,
                message_id VARCHAR(255) UNIQUE NOT NULL,
                phone VARCHAR(50),
                request_id VARCHAR(64),
                status VARCHAR(50) NOT NULL
            );

            CREATE TABLE inbound_final_answer_events (
                id SERIAL PRIMARY KEY,
                conversation_id INTEGER,
                inbound_wamid VARCHAR(128) NOT NULL,
                answer_version INTEGER NOT NULL DEFAULT 1,
                answer_status VARCHAR(50) NOT NULL DEFAULT 'FINALIZED',
                outbound_event_id VARCHAR(128),
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE audit_logs (
                id SERIAL PRIMARY KEY,
                event_type VARCHAR(100) NOT NULL,
                lead_id INTEGER REFERENCES leads(id) ON DELETE SET NULL,
                phone VARCHAR(20),
                request_id VARCHAR(64),
                details JSON,
                severity VARCHAR(20) NOT NULL DEFAULT 'info',
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE lead_consent_records (
                id SERIAL PRIMARY KEY,
                lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                channel VARCHAR(30) NOT NULL,
                consent_granted BOOLEAN NOT NULL DEFAULT FALSE,
                consent_source VARCHAR(255) NOT NULL,
                consent_timestamp TIMESTAMPTZ NOT NULL,
                selection VARCHAR(128),
                permission_text TEXT,
                permission_scope VARCHAR(128),
                evidence_reference VARCHAR(500),
                recorded_by VARCHAR(128),
                revoked_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW(),
                CONSTRAINT uq_lead_consent_channel UNIQUE (lead_id, channel)
            );

            CREATE TABLE lead_followup_schedule (
                id SERIAL PRIMARY KEY,
                lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                followup_type VARCHAR(50) NOT NULL,
                scheduled_at TIMESTAMPTZ NOT NULL,
                status VARCHAR(30) NOT NULL DEFAULT 'PENDING',
                idempotency_key VARCHAR(255) UNIQUE NOT NULL,
                template_key VARCHAR(100),
                sent_at TIMESTAMPTZ,
                intended_at TIMESTAMPTZ,
                deferred_at TIMESTAMPTZ,
                next_eligible_check_at TIMESTAMPTZ,
                defer_reason TEXT,
                cycle INTEGER DEFAULT 1,
                cancel_reason TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                last_attempt_at TIMESTAMPTZ,
                locked_until TIMESTAMPTZ,
                worker_id VARCHAR(100),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ
            );

            CREATE TABLE historical_campaign_events (
                id SERIAL PRIMARY KEY,
                campaign_id VARCHAR(128) NOT NULL,
                lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                crm_lead_id VARCHAR(255),
                channel VARCHAR(30) NOT NULL,
                message_type VARCHAR(50) NOT NULL,
                template_name VARCHAR(100),
                message_version VARCHAR(64) NOT NULL,
                idempotency_key VARCHAR(255) UNIQUE NOT NULL,
                recipient_masked VARCHAR(255),
                recipient_hash VARCHAR(64),
                status VARCHAR(30) NOT NULL DEFAULT 'PENDING',
                attempt_number INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                provider_message_id VARCHAR(255),
                provider_response_status VARCHAR(100),
                error_reason TEXT,
                suppression_reason TEXT,
                consent_status VARCHAR(50),
                consent_evidence_ref VARCHAR(500),
                communication_event_id INTEGER REFERENCES communication_events(id) ON DELETE SET NULL,
                worker_id VARCHAR(100),
                locked_until TIMESTAMPTZ,
                next_retry_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                attempt_at TIMESTAMPTZ,
                sent_at TIMESTAMPTZ,
                delivered_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE sent_emails (
                id SERIAL PRIMARY KEY,
                lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                campaign_type VARCHAR(100) NOT NULL,
                template_version VARCHAR(20) NOT NULL,
                sent_at TIMESTAMPTZ DEFAULT NOW(),
                CONSTRAINT uq_sent_email_idx UNIQUE (lead_id, campaign_type, template_version)
            );

            CREATE TABLE historical_campaign_runs (
                id SERIAL PRIMARY KEY,
                campaign_id VARCHAR(128) UNIQUE NOT NULL,
                status VARCHAR(30) NOT NULL DEFAULT 'PAUSED',
                window_start_utc TIMESTAMPTZ NOT NULL,
                window_end_utc TIMESTAMPTZ NOT NULL,
                started_at TIMESTAMPTZ,
                paused_at TIMESTAMPTZ,
                resumed_at TIMESTAMPTZ,
                cancelled_at TIMESTAMPTZ,
                completed_at TIMESTAMPTZ,
                started_by VARCHAR(128),
                last_error TEXT,
                config_snapshot JSON,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );
        """))


@pytest.fixture
def pg_legacy_env():
    pg_url = _load_pg_url()
    schema_name = f"test_pg_mig_{uuid.uuid4().hex[:12]}"
    admin_engine = create_engine(pg_url, pool_pre_ping=True)
    try:
        with admin_engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))
    except Exception as exc:
        admin_engine.dispose()
        pytest.skip(f"Local PostgreSQL unavailable ({exc}); skipping real PostgreSQL test.")

    scoped_engine = create_engine(pg_url, pool_pre_ping=True)

    @event.listens_for(scoped_engine, "connect")
    def _set_search_path(dbapi_conn, _conn_record):
        with dbapi_conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema_name}"')
        dbapi_conn.commit()

    _create_legacy_schema_tables(scoped_engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=scoped_engine)

    try:
        yield scoped_engine, TestingSession, schema_name
    finally:
        scoped_engine.dispose()
        with admin_engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        admin_engine.dispose()


def _col_length(engine, table: str, col: str) -> int | None:
    with engine.connect() as conn:
        row = conn.execute(
            text("""
                SELECT character_maximum_length
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = :t AND column_name = :c
            """),
            {"t": table, "c": col},
        ).fetchone()
        return row[0] if row else None


def test_pg_legacy_varchar20_fails_then_idempotent_migration_widens_to_64(pg_legacy_env):
    engine, TestingSession, _ = pg_legacy_env

    # Pre-migration: verify legacy widths and verify_live_schema catches them
    assert _col_length(engine, "communication_events", "delivery_status") == 20
    assert _col_length(engine, "communication_events", "whatsapp_status") == 50
    assert _col_length(engine, "communication_events", "provider_status") == 50
    assert _col_length(engine, "communication_events", "message_version") == 20

    valid_before, details_before = verify_live_schema(engine)
    assert valid_before is False
    mismatch_cols = {m["column"] for m in details_before["mismatches"]}
    assert "communication_events.delivery_status" in mismatch_cols
    assert "communication_events.whatsapp_status" in mismatch_cols
    assert "communication_events.provider_status" in mismatch_cols
    assert "communication_events.message_version" in mismatch_cols

    # Reproduce exact production psycopg2 StringDataRightTruncation bug
    with engine.connect() as conn:
        lead_id = conn.execute(
            text("""
                INSERT INTO leads (lead_id, name, phone, email, status, source)
                VALUES ('tc_pg_166', 'Prod Test', '919025279547', 'prod166@example.com', 'Fresh Lead', 'Facebook')
                RETURNING id
            """)
        ).scalar_one()
        conn.commit()
        with pytest.raises(DataError) as exc_info:
            conn.execute(
                text("""
                    INSERT INTO communication_events (lead_id, channel, message_type, delivery_status)
                    VALUES (:lid, 'whatsapp', 'WELCOME_WHATSAPP', 'HELD_FOR_QUALITY_ASSESSMENT')
                """),
                {"lid": lead_id},
            )
            conn.commit()
        assert isinstance(exc_info.value.orig, StringDataRightTruncation)
        conn.rollback()

    # Run migration TWICE to confirm idempotency
    apply_migrations(engine)
    apply_migrations(engine)

    valid_after, details_after = verify_live_schema(engine)
    assert valid_after is True, f"Schema still invalid: {details_after}"

    for tbl, col, expected_min in [
        ("communication_events", "message_version", 255),
        ("communication_events", "delivery_status", 64),
        ("communication_events", "whatsapp_status", 64),
        ("communication_events", "provider_status", 64),
        ("communication_events", "email_status", 64),
        ("leads", "whatsapp_status", 64),
        ("leads", "email_status", 64),
        ("leads", "workflow_stage", 64),
        ("leads", "conversation_state", 64),
        ("leads", "funnel_stage", 64),
        ("leads", "dialogue_phase", 64),
        ("leads", "status_source", 64),
        ("lead_communication_queue", "status", 64),
        ("lead_communication_queue", "greeting_state", 64),
        ("email_pacing_queue", "status", 64),
        ("lead_group_notification_queue", "status", 64),
        ("lead_followup_schedule", "status", 64),
        ("lead_email_followups", "status", 64),
        ("historical_campaign_events", "status", 64),
        ("historical_campaign_runs", "status", 64),
        ("message_lifecycles", "status", 64),
        ("inbound_final_answer_events", "answer_status", 64),
        ("telecrm_sync_state", "lock_state", 64),
    ]:
        actual = _col_length(engine, tbl, col)
        assert actual is not None and actual >= expected_min, (
            f"{tbl}.{col} expected >= {expected_min}, got {actual}"
        )

    # Confirm HELD_FOR_QUALITY_ASSESSMENT (27 chars) persists cleanly in PostgreSQL
    db = TestingSession()
    try:
        ev = models.CommunicationEvent(
            lead_id=lead_id,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient="919025279547",
            delivery_status="HELD_FOR_QUALITY_ASSESSMENT",
            whatsapp_status="HELD_FOR_QUALITY_ASSESSMENT",
            provider_status="held_for_quality_assessment",
            template_name="aa_freshlead_welcome_v1",
            message_version="1.0",
            wamid=_WAMID_166,
        )
        db.add(ev)
        db.commit()
        db.refresh(ev)
        assert ev.delivery_status == "HELD_FOR_QUALITY_ASSESSMENT"
        assert ev.whatsapp_status == "HELD_FOR_QUALITY_ASSESSMENT"
        assert ev.provider_status == "held_for_quality_assessment"
        assert ev.wamid == _WAMID_166
    finally:
        db.close()


@pytest.mark.asyncio
async def test_pg_rollback_after_meta_accept_prevents_duplicate_resend(pg_legacy_env, monkeypatch):
    """
    Simulate the exact production failure sequence on real PostgreSQL:
    Meta accepts the template with held_for_quality_assessment + WAMID,
    then DB raises DataError on persist.
    Verify:
      - db.rollback() clears the aborted PostgreSQL transaction cleanly
      - No InFailedSqlTransaction / PendingRollbackError escapes
      - Queue item is finalized COMPLETED (never re-queued for resend!)
      - Meta API is called strictly once
    """
    engine, TestingSession, _ = pg_legacy_env
    # Keep communication_events.delivery_status at VARCHAR(20) to trigger real PG StringDataRightTruncation!
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE communication_events ALTER COLUMN message_version TYPE VARCHAR(255)"))

    monkeypatch.setattr(settings, "OUTBOUND_AUTOMATION_ENABLED", True)
    monkeypatch.setattr(settings, "COMMUNICATION_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "WHATSAPP_TRANSPORT", "cloud_api")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "123456789012345")
    monkeypatch.setattr(settings, "WHATSAPP_CLOUD_ACCESS_TOKEN", "mock-meta-token")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    monkeypatch.setattr(settings, "META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    monkeypatch.setattr(settings, "FOLLOWUP_ACTIVATION_CUTOFF", "2026-01-01T00:00:00+00:00")

    now_iso = datetime.now(tz=timezone.utc).isoformat()
    db = TestingSession()
    try:
        lead = models.Lead(
            id=166,
            lead_id="tc_live_166",
            name="Lead 166",
            phone="+919025279547",
            email="lead166@example.com",
            source="Facebook",
            status="Fresh Lead",
            data={
                "general_communication_consent": True,
                "consent_source": "facebook_lead_form:Test",
                "consent_timestamp": now_iso,
            },
        )
        db.add(lead)
        db.flush()
        ev = models.CommunicationEvent(
            id=349,
            lead_id=166,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            recipient="919025279547",
            delivery_status="QUEUED",
            template_name="aa_freshlead_welcome_v1",
            message_version="1.0",
        )
        q_item = models.LeadCommunicationQueue(
            lead_id=166,
            correlation_id="notif_greeting_166_pg",
            status="PENDING",
            queue_position=1,
            priority=1,
            task_category="ONBOARDING",
            transport="cloud_api",
        )
        db.add_all([ev, q_item])
        db.commit()
        db.refresh(q_item)
    finally:
        db.close()

    meta_calls = 0

    async def fake_meta_post(url, json=None, headers=None, **kwargs):
        nonlocal meta_calls
        meta_calls += 1
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "messages": [{"id": _WAMID_166, "message_status": "held_for_quality_assessment"}]
        }
        return resp

    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.services.lead_communication_queue.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.SessionLocal", TestingSession), \
         patch("app.services.whatsapp_client.httpx.AsyncClient") as mock_http_cls:
        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_meta_post
        mock_http_cls.return_value.__aenter__.return_value = mock_client
        wa_client = WhatsAppClient()
        with patch("app.services.lead_communication_queue.get_whatsapp_client", return_value=wa_client):
            svc = LeadCommunicationQueueService()
            res1 = await svc._process_queue_item(q_item)
            # Re-invoking worker MUST NOT call Meta a second time
            res2 = await svc._process_queue_item(q_item)

    assert res1 is True
    assert res2 is False
    assert meta_calls == 1

    db = TestingSession()
    try:
        q_after = db.query(models.LeadCommunicationQueue).filter_by(lead_id=166).one()
        assert q_after.status == "COMPLETED"
        assert "meta_accepted_db_persist_failed" in (q_after.last_error or "")
        assert _WAMID_166 in (q_after.last_error or "")
        # Job lock was cleanly released (no stuck lock after rollback!)
        assert db.query(models.JobLock).filter_by(lock_key="lead_comm_lock_166").first() is None
    finally:
        db.close()

    # Now run the recovery script (first dry-run fails schema check, then --apply widens + recovers!)
    with pytest.raises(RuntimeError, match="schema check failed"):
        run_recovery_cli(engine, lead_id=166, event_id=349, wamid=_WAMID_166, apply=False)

    rec = run_recovery_cli(engine, lead_id=166, event_id=349, wamid=_WAMID_166, apply=True)
    assert rec["meta_api_called"] is False
    assert rec["after"]["event"]["delivery_status"] == "HELD_FOR_QUALITY_ASSESSMENT"
    assert rec["after"]["event"]["whatsapp_status"] == "HELD_FOR_QUALITY_ASSESSMENT"
    assert rec["after"]["event"]["provider_status"] == "held_for_quality_assessment"
    assert rec["after"]["event"]["wamid"] == _WAMID_166
    assert rec["after"]["event"]["sent_at"] is None
    assert rec["after"]["lead"]["welcome_whatsapp_sent"] is True
    assert rec["after"]["lead"]["whatsapp_status"] == "HELD_FOR_QUALITY_ASSESSMENT"
    assert rec["after"]["queue_statuses"] == ["COMPLETED"]
    assert rec["after"]["conversation_exists"] is True

    # Recovery is strictly idempotent on re-run
    rec_again = run_recovery_cli(engine, lead_id=166, event_id=349, wamid=_WAMID_166, apply=True)
    assert rec_again["actions"] == []

    # Reconcile subsequent Meta webhooks (`sent` -> `delivered` -> duplicate `delivered` -> `read`)
    now_ts = int(datetime.now(tz=timezone.utc).timestamp())
    with patch("app.database.SessionLocal", TestingSession), \
         patch("app.services.followup_scheduler.FollowupScheduler.schedule_initial_followups", return_value=[]):
        _dispatch_status_update(
            {"id": _WAMID_166, "status": "sent", "timestamp": str(now_ts), "recipient_id": "919025279547"},
            "pg_wh_sent",
        )
        db = TestingSession()
        try:
            ev = db.query(models.CommunicationEvent).filter_by(id=349).one()
            lead = db.query(models.Lead).filter_by(id=166).one()
            assert ev.delivery_status == "SENT"
            assert ev.whatsapp_status == "SENT"
            assert ev.provider_status == "sent"
            assert ev.sent_at is not None
            assert lead.whatsapp_status == "SENT"
        finally:
            db.close()

        _dispatch_status_update(
            {"id": _WAMID_166, "status": "delivered", "timestamp": str(now_ts + 5), "recipient_id": "919025279547"},
            "pg_wh_delivered",
        )
        _dispatch_status_update(
            {"id": _WAMID_166, "status": "delivered", "timestamp": str(now_ts + 8), "recipient_id": "919025279547"},
            "pg_wh_delivered_dup",
        )
        db = TestingSession()
        try:
            ev = db.query(models.CommunicationEvent).filter_by(id=349).one()
            lead = db.query(models.Lead).filter_by(id=166).one()
            assert ev.delivery_status == "DELIVERED"
            assert ev.delivered_at is not None
            assert lead.whatsapp_status == "DELIVERED"
            assert lead.greeting_delivered_at is not None
        finally:
            db.close()

        # Re-running recovery AFTER DELIVERED MUST NEVER downgrade DELIVERED back to HELD
        rec_after_deliv = run_recovery_cli(engine, lead_id=166, event_id=349, wamid=_WAMID_166, apply=True)
        assert rec_after_deliv["skipped_reason"] == "preserving_advanced_status_DELIVERED"
        assert rec_after_deliv["after"]["event"]["delivery_status"] == "DELIVERED"
        assert rec_after_deliv["after"]["lead"]["whatsapp_status"] == "DELIVERED"

        _dispatch_status_update(
            {"id": _WAMID_166, "status": "read", "timestamp": str(now_ts + 20), "recipient_id": "919025279547"},
            "pg_wh_read",
        )
        db = TestingSession()
        try:
            ev = db.query(models.CommunicationEvent).filter_by(id=349).one()
            lead = db.query(models.Lead).filter_by(id=166).one()
            assert ev.delivery_status == "READ"
            assert ev.read_at is not None
            assert lead.whatsapp_status == "READ"
        finally:
            db.close()


def test_pg_recovery_respects_failed_webhook_after_hold(pg_legacy_env):
    engine, TestingSession, _ = pg_legacy_env
    apply_migrations(engine)

    db = TestingSession()
    try:
        db.add(models.Lead(
            id=166,
            lead_id="tc_fail_166",
            name="Lead 166 Fail",
            phone="919025279547",
            email="fail166@example.com",
            source="Facebook",
            status="Fresh Lead",
            whatsapp_status="HELD_FOR_QUALITY_ASSESSMENT",
            welcome_whatsapp_sent=True,
        ))
        db.flush()
        db.add(models.CommunicationEvent(
            id=349,
            lead_id=166,
            channel="whatsapp",
            message_type="WELCOME_WHATSAPP",
            delivery_status="HELD_FOR_QUALITY_ASSESSMENT",
            whatsapp_status="HELD_FOR_QUALITY_ASSESSMENT",
            provider_status="held_for_quality_assessment",
            wamid=_WAMID_166,
            template_name="aa_freshlead_welcome_v1",
            message_version="1.0",
        ))
        db.commit()
    finally:
        db.close()

    with patch("app.database.SessionLocal", TestingSession):
        _dispatch_status_update(
            {
                "id": _WAMID_166,
                "status": "failed",
                "timestamp": str(int(datetime.now(tz=timezone.utc).timestamp())),
                "errors": [{"code": 132015, "title": "Template paused", "message": "Quality hold failed"}],
            },
            "pg_wh_fail",
        )

    db = TestingSession()
    try:
        res = recover_event(db, lead_id=166, event_id=349, wamid=_WAMID_166, apply=True)
        assert res["skipped_reason"] == "preserving_meta_failure_webhook_code_132015"
        assert res["after"]["event"]["delivery_status"] == "FAILED"
        assert res["after"]["lead"]["welcome_whatsapp_sent"] is False
    finally:
        db.close()
