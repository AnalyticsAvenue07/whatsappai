"""
database_migration.py — Deterministic, Idempotent Database Schema Migration & Verification

Ensures that live PostgreSQL schema matches production requirements, including:
- communication_events.message_version VARCHAR(255) to store full Meta WhatsApp WAMIDs
- Live schema verification on startup before declaring APPLICATION_READY
"""

import logging
from typing import Tuple, Dict, Any, Optional
from sqlalchemy import text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)


# Minimum VARCHAR widths for critical columns across production PostgreSQL schemas.
# (table_name, column_name, min_length, required_for_readiness)
VARCHAR_MIN_LENGTH_REQUIREMENTS = [
    # Communication events (including Meta status values such as HELD_FOR_QUALITY_ASSESSMENT = 27 chars)
    ("communication_events", "message_version", 255, True),
    ("communication_events", "delivery_status", 64, True),
    ("communication_events", "whatsapp_status", 64, True),
    ("communication_events", "provider_status", 64, True),
    ("communication_events", "email_status", 64, True),
    # Leads status & workflow columns
    ("leads", "whatsapp_status", 64, True),
    ("leads", "email_status", 64, True),
    ("leads", "workflow_stage", 64, True),
    ("leads", "conversation_state", 64, False),
    ("leads", "funnel_stage", 64, False),
    ("leads", "dialogue_phase", 64, False),
    ("leads", "status_source", 64, False),
    # Related workflow, queue, and campaign status columns
    ("lead_communication_queue", "status", 64, False),
    ("lead_communication_queue", "greeting_state", 64, False),
    ("email_pacing_queue", "status", 64, False),
    ("lead_group_notification_queue", "status", 64, False),
    ("lead_followup_schedule", "status", 64, False),
    ("lead_email_followups", "status", 64, False),
    ("historical_campaign_events", "status", 64, False),
    ("historical_campaign_events", "consent_status", 64, False),
    ("historical_campaign_runs", "status", 64, False),
    ("message_lifecycles", "status", 64, False),
    ("inbound_final_answer_events", "answer_status", 64, False),
    ("telecrm_sync_state", "lock_state", 64, False),
]


def _get_column_info(conn, table_name: str, column_name: str):
    """Fetch (data_type, character_maximum_length) from the active PostgreSQL schema."""
    return conn.execute(
        text("""
            SELECT data_type, character_maximum_length
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = :table_name
              AND column_name = :column_name;
        """),
        {"table_name": table_name, "column_name": column_name},
    ).fetchone()


def _table_exists(conn, table_name: str) -> bool:
    """Return True if the table exists in the active PostgreSQL schema."""
    row = conn.execute(
        text("""
            SELECT 1
            FROM information_schema.tables
            WHERE table_schema = current_schema()
              AND table_name = :table_name;
        """),
        {"table_name": table_name},
    ).fetchone()
    return row is not None


def _ensure_varchar_min_length(
    conn,
    table_name: str,
    column_name: str,
    min_length: int,
) -> bool:
    """
    Idempotently widen a VARCHAR column to at least `min_length` in PostgreSQL.
    Never shrinks existing columns and never raises if an optional table doesn't exist yet.
    Returns True if an ALTER TABLE was executed.
    """
    if not _table_exists(conn, table_name):
        return False

    row = _get_column_info(conn, table_name, column_name)
    if row is None:
        return False

    data_type, char_len = row[0], row[1]
    if data_type == "character varying" and char_len is not None and char_len < min_length:
        logger.warning(
            f"MIGRATION_REQUIRED | table={table_name} | column={column_name} | "
            f"current_length={char_len} -> target=VARCHAR({min_length})"
        )
        conn.execute(
            text(
                f'ALTER TABLE "{table_name}" '
                f'ALTER COLUMN "{column_name}" TYPE VARCHAR({int(min_length)});'
            )
        )
        conn.commit()
        logger.info(
            f"MIGRATION_SUCCESS | table={table_name} | column={column_name} "
            f"altered to VARCHAR({min_length})"
        )
        return True
    return False


def apply_migrations(engine: Engine) -> None:
    """
    Executes idempotent schema migrations against the live database.
    Safe to run repeatedly on every application startup.
    """
    if engine.dialect.name != "postgresql":
        logger.info(f"Skipping PostgreSQL schema migration for dialect={engine.dialect.name}")
        return

    logger.info("Starting database schema migration check...")
    try:
        with engine.connect() as conn:
            # 1. Ensure communication_events.message_version exists and is VARCHAR(255)
            check_res = _get_column_info(conn, "communication_events", "message_version")

            if check_res is not None:
                _ensure_varchar_min_length(conn, "communication_events", "message_version", 255)
            elif _table_exists(conn, "communication_events"):
                conn.execute(text("""
                    ALTER TABLE communication_events 
                    ADD COLUMN IF NOT EXISTS message_version VARCHAR(255);
                """))
                conn.commit()

            # 2. Other required columns
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS priority INTEGER DEFAULT 3;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS template_params JSON;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS scheduled_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS email_status VARCHAR(64);"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS whatsapp_status VARCHAR(64);"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS retry_count INTEGER DEFAULT 0;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS suppression_reason TEXT;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS wamid VARCHAR(255);"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS failure_reason TEXT;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS sent_at TIMESTAMPTZ;"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_communication_events_wamid ON communication_events(wamid);"))
            # Provider delivery state and error capture columns
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS provider_status VARCHAR(64);"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS provider_error_code INTEGER;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS provider_error_title VARCHAR(255);"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS provider_error_message TEXT;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS provider_error_details TEXT;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS provider_error_raw_sanitized JSON;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS provider_recipient_id VARCHAR(50);"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS provider_timestamp TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS failure_timestamp TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS delivered_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS read_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS queue_lane VARCHAR(50);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_communication_events_provider_status ON communication_events(provider_status);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_communication_events_provider_error_code ON communication_events(provider_error_code);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_communication_events_queue_lane ON communication_events(queue_lane);"))
            
            # Leads table columns
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS conversation_state VARCHAR(64) DEFAULT 'NEW';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS funnel_stage VARCHAR(64) DEFAULT 'DISCOVERY';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS dialogue_phase VARCHAR(64);"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS is_duplicate BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS canonical_lead_id INTEGER;"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_leads_canonical_lead_id ON leads(canonical_lead_id);"))
            conn.commit()
            
            # Backfill historical leads with dialogue_phase from legacy conversation_state
            try:
                conn.execute(text("""
                    UPDATE leads 
                    SET dialogue_phase = conversation_state, 
                        funnel_stage = 'INTEREST' 
                    WHERE (conversation_state LIKE 'CURRICULUM_PHASE_%' OR conversation_state = 'PROGRAM_SYNTHESIS')
                      AND dialogue_phase IS NULL;
                """))
                conn.commit()
            except Exception as bf_err:
                conn.rollback()
                logger.warning(f"Backfill legacy dialogue_phase skipped or already applied: {bf_err}")

            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS handoff_active BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS handoff_reason VARCHAR(255);"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS handoff_at TIMESTAMP;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS handoff_started_at TIMESTAMP;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS memory_v2 JSON;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS consultation_requested BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS conversation_started_notified_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS historical_import BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS communication_pending BOOLEAN DEFAULT TRUE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS email_status VARCHAR(64) DEFAULT 'NOT_CREATED';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS whatsapp_status VARCHAR(64) DEFAULT 'NOT_CREATED';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS status_updated_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS status_source VARCHAR(64) DEFAULT 'telecrm';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS last_synced_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS status_version INTEGER DEFAULT 0;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS last_status_email_sent VARCHAR(100);"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS last_status_email_sent_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS telecrm_push_pending BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS telecrm_push_error TEXT;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS last_customer_message_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS migrated_to_meta_api BOOLEAN DEFAULT TRUE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS opted_out BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS opted_out_at TIMESTAMPTZ;"))
            # Source-aware ingestion & independent channel opt-out columns (non-destructive, additive)
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS source_normalized VARCHAR(32) DEFAULT 'UNKNOWN';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS fb_campaign_id VARCHAR(128);"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS fb_ad_id VARCHAR(128);"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS fb_form_id VARCHAR(128);"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS source_timestamp TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS permission_evidence JSON;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS email_opted_out BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS email_opted_out_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS whatsapp_opted_out BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS whatsapp_opted_out_at TIMESTAMPTZ;"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_leads_source_normalized ON leads(source_normalized);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_leads_fb_campaign_id ON leads(fb_campaign_id);"))

            # Smart Follow-Up & Proactive Engagement columns
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS greeting_sent_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS followup_1_sent_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS followup_2_sent_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS followup_3_sent_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS followup_4_sent_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS initial_followup_sequence_stopped BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS sequence_stop_reason VARCHAR(100);"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS last_proactive_message_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS memory_followup_sent_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS memory_followup_count INTEGER DEFAULT 0;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS marketing_opted_out BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS marketing_opted_out_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS conversation_stopped_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS conversation_version INTEGER DEFAULT 1;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS post_conversation_followup_stopped BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS post_conv_followup_15m_sent_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS post_conv_followup_1h_sent_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS last_provider_failure_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS provider_retry_blocked BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS greeting_delivered_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS workflow_stage VARCHAR(64) DEFAULT 'CRM_RECEIVED';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS workflow_stage_updated_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS workflow_last_error TEXT;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS workflow_next_retry_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS workflow_attempts INTEGER DEFAULT 0;"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_leads_workflow_stage ON leads(workflow_stage);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_leads_first_seen_at ON leads(first_seen_at);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_leads_last_seen_at ON leads(last_seen_at);"))

            # Lead Followup Schedule Table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS lead_followup_schedule (
                    id              SERIAL PRIMARY KEY,
                    lead_id         INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                    followup_type   VARCHAR(50) NOT NULL,
                    scheduled_at    TIMESTAMPTZ NOT NULL,
                    status          VARCHAR(64) NOT NULL DEFAULT 'PENDING',
                    idempotency_key VARCHAR(255) UNIQUE NOT NULL,
                    template_key    VARCHAR(100),
                    sent_at         TIMESTAMPTZ,
                    cancel_reason   TEXT,
                    attempt_count   INTEGER NOT NULL DEFAULT 0,
                    last_error      TEXT,
                    last_attempt_at TIMESTAMPTZ,
                    locked_until    TIMESTAMPTZ,
                    worker_id       VARCHAR(100),
                    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at      TIMESTAMPTZ
                );
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_lead_followup_schedule_lead_id ON lead_followup_schedule(lead_id);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_lead_followup_schedule_status ON lead_followup_schedule(status);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_lead_followup_schedule_scheduled_at ON lead_followup_schedule(scheduled_at);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_lead_followup_schedule_type ON lead_followup_schedule(followup_type);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_lead_followup_schedule_idemp ON lead_followup_schedule(idempotency_key);"))

            # Ensure new persistence & deferred recovery columns exist on lead_followup_schedule
            conn.execute(text("ALTER TABLE lead_followup_schedule ADD COLUMN IF NOT EXISTS intended_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE lead_followup_schedule ADD COLUMN IF NOT EXISTS deferred_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE lead_followup_schedule ADD COLUMN IF NOT EXISTS next_eligible_check_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE lead_followup_schedule ADD COLUMN IF NOT EXISTS defer_reason TEXT;"))
            conn.execute(text("ALTER TABLE lead_followup_schedule ADD COLUMN IF NOT EXISTS cycle INTEGER DEFAULT 1;"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_lead_followup_schedule_next_check ON lead_followup_schedule(next_eligible_check_at);"))
            # Ensure whatsapp_pacing_state table and rows for Customer Meta (id=1) and CRM Baileys (id=2)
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
            conn.execute(text("INSERT INTO whatsapp_pacing_state (id) VALUES (1) ON CONFLICT (id) DO NOTHING;"))
            conn.execute(text("INSERT INTO whatsapp_pacing_state (id) VALUES (2) ON CONFLICT (id) DO NOTHING;"))

            # Fresh-lead reconciliation keyset pagination cursor
            # Stores the last Lead.id processed; 0 = start from beginning.
            conn.commit()
            try:
                if _table_exists(conn, "telecrm_sync_state"):
                    conn.execute(text(
                        "ALTER TABLE telecrm_sync_state "
                        "ADD COLUMN IF NOT EXISTS fresh_lead_reconcile_last_id INTEGER DEFAULT 0;"
                    ))
                    conn.commit()
            except Exception as sync_col_err:
                conn.rollback()
                logger.warning(f"telecrm_sync_state column migration skipped: {sync_col_err}")

            # Job locks table expiry column
            try:
                if _table_exists(conn, "job_locks"):
                    conn.execute(text("ALTER TABLE job_locks ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;"))
                    conn.commit()
            except Exception as jl_col_err:
                conn.rollback()
                logger.warning(f"job_locks column migration skipped: {jl_col_err}")

            # Historical TeleCRM Outreach Campaign tables
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS lead_consent_records (
                    id SERIAL PRIMARY KEY,
                    lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                    channel VARCHAR(30) NOT NULL,
                    consent_granted BOOLEAN NOT NULL DEFAULT FALSE,
                    consent_source VARCHAR(255) NOT NULL,
                    consent_timestamp TIMESTAMPTZ NOT NULL,
                    evidence_reference VARCHAR(500),
                    recorded_by VARCHAR(128),
                    revoked_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    CONSTRAINT uq_lead_consent_channel UNIQUE (lead_id, channel)
                );
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_lead_consent_records_lead_id ON lead_consent_records(lead_id);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_lead_consent_records_channel ON lead_consent_records(channel);"))
            conn.execute(text("ALTER TABLE lead_consent_records ADD COLUMN IF NOT EXISTS selection VARCHAR(128);"))
            conn.execute(text("ALTER TABLE lead_consent_records ADD COLUMN IF NOT EXISTS permission_text TEXT;"))
            conn.execute(text("ALTER TABLE lead_consent_records ADD COLUMN IF NOT EXISTS permission_scope VARCHAR(128);"))

            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS consent_capture_tokens (
                    id SERIAL PRIMARY KEY,
                    lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                    token_hash VARCHAR(64) UNIQUE NOT NULL,
                    revocation_token_hash VARCHAR(64) UNIQUE,
                    purpose_version VARCHAR(64) NOT NULL DEFAULT 'aa_comm_consent_v1',
                    expires_at TIMESTAMPTZ NOT NULL,
                    consumed_at TIMESTAMPTZ,
                    revoked_at TIMESTAMPTZ,
                    submission_id VARCHAR(64),
                    submitted_email_consent BOOLEAN,
                    submitted_whatsapp_consent BOOLEAN,
                    submitted_ip_hash VARCHAR(64),
                    user_agent VARCHAR(255),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_consent_capture_tokens_lead_id ON consent_capture_tokens(lead_id);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_consent_capture_tokens_token_hash ON consent_capture_tokens(token_hash);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_consent_capture_tokens_rev_hash ON consent_capture_tokens(revocation_token_hash);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_consent_capture_tokens_expires_at ON consent_capture_tokens(expires_at);"))

            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS historical_campaign_runs (
                    id SERIAL PRIMARY KEY,
                    campaign_id VARCHAR(128) UNIQUE NOT NULL,
                    status VARCHAR(64) NOT NULL DEFAULT 'PAUSED',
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
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_historical_campaign_runs_campaign_id ON historical_campaign_runs(campaign_id);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_historical_campaign_runs_status ON historical_campaign_runs(status);"))

            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS historical_campaign_channel_pacing (
                    id SERIAL PRIMARY KEY,
                    campaign_id VARCHAR(128) NOT NULL,
                    channel VARCHAR(30) NOT NULL,
                    last_success_sent_at TIMESTAMPTZ,
                    next_eligible_send_at TIMESTAMPTZ,
                    total_sent INTEGER NOT NULL DEFAULT 0,
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    CONSTRAINT uq_hist_campaign_pacing_channel UNIQUE (campaign_id, channel)
                );
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hist_campaign_pacing_campaign_id ON historical_campaign_channel_pacing(campaign_id);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hist_campaign_pacing_next_send ON historical_campaign_channel_pacing(next_eligible_send_at);"))

            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS historical_campaign_events (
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
                    status VARCHAR(64) NOT NULL DEFAULT 'PENDING',
                    attempt_number INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    provider_message_id VARCHAR(255),
                    provider_response_status VARCHAR(100),
                    error_reason TEXT,
                    suppression_reason TEXT,
                    consent_status VARCHAR(64),
                    consent_evidence_ref VARCHAR(500),
                    communication_event_id INTEGER REFERENCES communication_events(id) ON DELETE SET NULL,
                    worker_id VARCHAR(100),
                    locked_until TIMESTAMPTZ,
                    next_retry_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    attempt_at TIMESTAMPTZ,
                    sent_at TIMESTAMPTZ,
                    delivered_at TIMESTAMPTZ,
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    CONSTRAINT uq_hist_campaign_lead_channel_ver UNIQUE (campaign_id, lead_id, channel, message_version)
                );
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hist_campaign_events_campaign_id ON historical_campaign_events(campaign_id);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hist_campaign_events_lead_id ON historical_campaign_events(lead_id);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hist_campaign_events_crm_lead_id ON historical_campaign_events(crm_lead_id);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hist_campaign_events_channel ON historical_campaign_events(channel);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hist_campaign_events_status ON historical_campaign_events(status);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hist_campaign_events_provider_msg_id ON historical_campaign_events(provider_message_id);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hist_campaign_events_locked_until ON historical_campaign_events(locked_until);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hist_campaign_events_next_retry_at ON historical_campaign_events(next_retry_at);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hist_campaign_events_sent_at ON historical_campaign_events(sent_at);"))

            conn.commit()

            # 3. Idempotently widen all insufficient status/workflow/version VARCHAR columns
            widened = []
            for tbl, col, min_len, _required in VARCHAR_MIN_LENGTH_REQUIREMENTS:
                if _ensure_varchar_min_length(conn, tbl, col, min_len):
                    widened.append(f"{tbl}.{col}->VARCHAR({min_len})")
            if widened:
                logger.info(f"STATUS_COLUMNS_WIDENED | count={len(widened)} | columns={widened}")

            # Composite durable queue indexes for fast priority-ordered fresh-lead pickup (non-destructive)
            try:
                if _table_exists(conn, "lead_communication_queue"):
                    conn.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_comm_queue_status_priority_eligible "
                        "ON lead_communication_queue(status, priority, next_eligible_send_at);"
                    ))
                if _table_exists(conn, "email_pacing_queue"):
                    conn.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_email_pacing_status_scheduled "
                        "ON email_pacing_queue(status, scheduled_send_at);"
                    ))
                if _table_exists(conn, "lead_group_notification_queue"):
                    conn.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_group_notif_status_created "
                        "ON lead_group_notification_queue(status, created_at);"
                    ))
                conn.commit()
            except Exception as idx_err:
                conn.rollback()
                logger.warning(f"Optional durable queue composite index creation skipped: {idx_err}")

            conn.commit()
            logger.info("Database schema migrations completed successfully.")
    except Exception as e:
        logger.error(f"SCHEMA_MIGRATION_FAILED | error={e}", exc_info=True)
        raise


def verify_live_schema(engine: Engine) -> Tuple[bool, Dict[str, Any]]:
    """
    Validates that the live PostgreSQL schema satisfies all minimum production constraints:
    - communication_events.message_version >= 255
    - communication_events.delivery_status / whatsapp_status / provider_status / email_status >= 64
    - leads.whatsapp_status / email_status / workflow_stage >= 64
    Returns: (is_valid: bool, details: dict)
    """
    details: Dict[str, Any] = {
        "table": "communication_events",
        "column": "message_version",
        "expected_min_length": 255,
        "actual_length": None,
        "data_type": None,
        "is_valid": False,
        "checked_columns": {},
        "mismatches": [],
    }
    if engine.dialect.name != "postgresql":
        details["is_valid"] = True
        details["skipped"] = f"dialect={engine.dialect.name}"
        return True, details

    try:
        with engine.connect() as conn:
            for tbl, col, min_len, required in VARCHAR_MIN_LENGTH_REQUIREMENTS:
                key = f"{tbl}.{col}"
                if not required and not _table_exists(conn, tbl):
                    continue
                row = _get_column_info(conn, tbl, col)
                if not row:
                    if required:
                        err = f"Column {col} not found on table {tbl}"
                        details["checked_columns"][key] = {
                            "expected_min_length": min_len,
                            "actual_length": None,
                            "data_type": None,
                            "is_valid": False,
                            "error": err,
                        }
                        details["mismatches"].append(details["checked_columns"][key] | {"column": key})
                        logger.error(
                            f"SCHEMA_MISMATCH | component={tbl} | column={col} | error=column_not_found"
                        )
                    continue

                data_type, char_len = row[0], row[1]
                col_valid = (
                    data_type == "text"
                    or (data_type == "character varying" and char_len is not None and char_len >= min_len)
                )
                entry = {
                    "expected_min_length": min_len,
                    "actual_length": char_len,
                    "data_type": data_type,
                    "is_valid": col_valid,
                }
                details["checked_columns"][key] = entry
                if tbl == "communication_events" and col == "message_version":
                    details["data_type"] = data_type
                    details["actual_length"] = char_len

                if not col_valid:
                    details["mismatches"].append({"column": key, **entry})
                    logger.error(
                        f"SCHEMA_MISMATCH | component={tbl} | column={col} | "
                        f"expected_min_length={min_len} | actual_length={char_len} | data_type={data_type}"
                    )

            details["is_valid"] = len(details["mismatches"]) == 0
            return details["is_valid"], details
    except Exception as e:
        details["error"] = str(e)
        logger.error(f"SCHEMA_VERIFICATION_ERROR | error={e}")
        return False, details
