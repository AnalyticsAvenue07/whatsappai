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


def apply_migrations(engine: Engine) -> None:
    """
    Executes idempotent schema migrations against the live database.
    Safe to run repeatedly on every application startup.
    """
    logger.info("Starting database schema migration check...")
    try:
        with engine.connect() as conn:
            # 1. Ensure communication_events.message_version is VARCHAR(255)
            # Check current column definition
            check_res = conn.execute(text("""
                SELECT data_type, character_maximum_length 
                FROM information_schema.columns 
                WHERE table_name = 'communication_events' 
                  AND column_name = 'message_version';
            """)).fetchone()

            if check_res is not None:
                data_type, char_len = check_res[0], check_res[1]
                if data_type == 'character varying' and (char_len is not None and char_len < 255):
                    logger.warning(
                        f"MIGRATION_REQUIRED | table=communication_events | column=message_version | "
                        f"current_length={char_len} -> target=VARCHAR(255)"
                    )
                    conn.execute(text("""
                        ALTER TABLE communication_events 
                        ALTER COLUMN message_version TYPE VARCHAR(255);
                    """))
                    conn.commit()
                    logger.info("MIGRATION_SUCCESS | table=communication_events | column=message_version altered to VARCHAR(255)")
            else:
                # Table might exist without the column or table created by create_all
                conn.execute(text("""
                    ALTER TABLE communication_events 
                    ADD COLUMN IF NOT EXISTS message_version VARCHAR(255);
                """))
                conn.commit()

            # 2. Other required columns
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS priority INTEGER DEFAULT 3;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS template_params JSON;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS scheduled_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS email_status VARCHAR(50);"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS whatsapp_status VARCHAR(50);"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS retry_count INTEGER DEFAULT 0;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS suppression_reason TEXT;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS wamid VARCHAR(255);"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS failure_reason TEXT;"))
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS sent_at TIMESTAMPTZ;"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_communication_events_wamid ON communication_events(wamid);"))
            # Provider delivery state and error capture columns
            conn.execute(text("ALTER TABLE communication_events ADD COLUMN IF NOT EXISTS provider_status VARCHAR(50);"))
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
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS conversation_state VARCHAR(50) DEFAULT 'NEW';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS funnel_stage VARCHAR(50) DEFAULT 'DISCOVERY';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS dialogue_phase VARCHAR(50);"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS is_duplicate BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS canonical_lead_id INTEGER;"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_leads_canonical_lead_id ON leads(canonical_lead_id);"))
            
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
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS email_status VARCHAR(50) DEFAULT 'NOT_CREATED';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS whatsapp_status VARCHAR(50) DEFAULT 'NOT_CREATED';"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS status_updated_at TIMESTAMPTZ;"))
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS status_source VARCHAR(50) DEFAULT 'telecrm';"))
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
            conn.execute(text("ALTER TABLE leads ADD COLUMN IF NOT EXISTS workflow_stage VARCHAR(50) DEFAULT 'CRM_RECEIVED';"))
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
                    status          VARCHAR(30) NOT NULL DEFAULT 'PENDING',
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
            conn.execute(text(
                "ALTER TABLE telecrm_sync_state "
                "ADD COLUMN IF NOT EXISTS fresh_lead_reconcile_last_id INTEGER DEFAULT 0;"
            ))

            # Job locks table expiry column
            conn.execute(text("ALTER TABLE job_locks ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;"))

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

            # Composite durable queue indexes for fast priority-ordered fresh-lead pickup (non-destructive)
            try:
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_comm_queue_status_priority_eligible "
                    "ON lead_communication_queue(status, priority, next_eligible_send_at);"
                ))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_email_pacing_status_scheduled "
                    "ON email_pacing_queue(status, scheduled_send_at);"
                ))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_group_notif_status_created "
                    "ON lead_group_notification_queue(status, created_at);"
                ))
            except Exception as idx_err:
                logger.warning(f"Optional durable queue composite index creation skipped: {idx_err}")

            conn.commit()
            logger.info("Database schema migrations completed successfully.")
    except Exception as e:
        logger.error(f"SCHEMA_MIGRATION_FAILED | error={e}", exc_info=True)
        raise


def verify_live_schema(engine: Engine) -> Tuple[bool, Dict[str, Any]]:
    """
    Validates that the live PostgreSQL schema satisfies all minimum production constraints.
    Specifically verifies that communication_events.message_version >= 255.
    Returns: (is_valid: bool, details: dict)
    """
    details: Dict[str, Any] = {
        "table": "communication_events",
        "column": "message_version",
        "expected_min_length": 255,
        "actual_length": None,
        "data_type": None,
        "is_valid": False,
    }
    try:
        with engine.connect() as conn:
            row = conn.execute(text("""
                SELECT data_type, character_maximum_length 
                FROM information_schema.columns 
                WHERE table_name = 'communication_events' 
                  AND column_name = 'message_version';
            """)).fetchone()

            if not row:
                details["error"] = "Column message_version not found on table communication_events"
                logger.error(
                    f"SCHEMA_MISMATCH | component=communication_events | "
                    f"column=message_version | error=column_not_found"
                )
                return False, details

            data_type, char_len = row[0], row[1]
            details["data_type"] = data_type
            details["actual_length"] = char_len

            if data_type == 'text':
                details["is_valid"] = True
                return True, details

            if data_type == 'character varying' and (char_len is not None and char_len >= 255):
                details["is_valid"] = True
                return True, details

            logger.error(
                f"SCHEMA_MISMATCH | component=communication_events | column=message_version | "
                f"expected_min_length=255 | actual_length={char_len} | data_type={data_type}"
            )
            return False, details
    except Exception as e:
        details["error"] = str(e)
        logger.error(f"SCHEMA_VERIFICATION_ERROR | error={e}")
        return False, details
