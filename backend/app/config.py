"""
Application settings loaded from environment variables.

Polling/Sync Architecture:
  - TELECRM_ACCESS_TOKEN is used to CALL TeleCRM's Sync API (outbound).
  - The scheduler polls every TELECRM_PULL_INTERVAL_SECONDS seconds.
  - No inbound webhooks from TeleCRM are required.
"""

import os
from dotenv import load_dotenv
from typing import List

load_dotenv(override=True)
if os.getenv("HF_HUB_OFFLINE") is None:
    os.environ["HF_HUB_OFFLINE"] = "1"


def _parse_list(raw: str) -> List[str]:
    """Parse a JSON-style list string from environment."""
    import json
    try:
        result = json.loads(raw)
        if isinstance(result, list):
            return result
    except (json.JSONDecodeError, TypeError):
        pass
    return [item.strip() for item in raw.split(",") if item.strip()]


class Settings:
    # ------------------------------------------------------------------ #
    #  Database                                                            #
    # ------------------------------------------------------------------ #
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        "postgresql://crm_user:crm_password@localhost:5432/crm_whatsapp_db",
    )

    # ------------------------------------------------------------------ #
    #  TeleCRM — Sync API (polling architecture)                          #
    # ------------------------------------------------------------------ #
    TELECRM_ENTERPRISE_ID: str = os.getenv("TELECRM_ENTERPRISE_ID", "")

    # Sync Access Token — used to call TeleCRM's Sync /lead/search endpoint.
    TELECRM_ACCESS_TOKEN: str = os.getenv("TELECRM_ACCESS_TOKEN", "")

    # Full URL to TeleCRM Sync lead search endpoint
    TELECRM_SYNC_API_URL: str = os.getenv(
        "TELECRM_SYNC_API_URL",
        "https://app.telecrm.in/api/b1/enterprise/{enterprise_id}/lead/search",
    )

    # How often (seconds) the scheduler polls TeleCRM (15s default for 60s dispatch target)
    TELECRM_PULL_INTERVAL_SECONDS: int = int(
        os.getenv("TELECRM_PULL_INTERVAL_SECONDS", "15")
    )

    # Number of leads to fetch per API page (confirmed TeleCRM Sync API max is 10)
    TELECRM_SYNC_PAGE_SIZE: int = int(os.getenv("TELECRM_SYNC_PAGE_SIZE", "10"))

    # Maximum pages fetched per polling cycle during newest-first discovery
    TELECRM_SYNC_MAX_PAGES: int = int(os.getenv("TELECRM_SYNC_MAX_PAGES", "10"))

    # Safe overlap window (minutes) subtracted from the sync checkpoint
    TELECRM_SYNC_OVERLAP_MINUTES: int = int(
        os.getenv("TELECRM_SYNC_OVERLAP_MINUTES", "5")
    )

    # On first boot, look back this many minutes to catch any missed leads
    TELECRM_SYNC_LOOKBACK_MINUTES: int = int(
        os.getenv("TELECRM_SYNC_LOOKBACK_MINUTES", "1440")
    )

    # Enable / disable the TeleCRM sync scheduler globally
    TELECRM_ENABLED: bool = os.getenv("TELECRM_ENABLED", "true").lower() == "true"

    # Emergency pause flag for TeleCRM lead polling (defaults safely to false)
    TELECRM_POLLING_ENABLED: bool = (
        os.getenv("TELECRM_POLLING_ENABLED", "false").lower() == "true"
    )

    # ── Legacy webhook config kept for inbound WhatsApp webhook validation ──
    TELECRM_WEBHOOK_SECRET: str = os.getenv("TELECRM_WEBHOOK_SECRET", "")
    TELECRM_AUTH_HEADER_NAME: str = os.getenv(
        "TELECRM_AUTH_HEADER_NAME", "x-telecrm-token"
    )

    # Legacy compatibility
    TELECRM_API_URL: str = os.getenv("TELECRM_API_URL", "")
    TELECRM_API_KEY: str = os.getenv("TELECRM_API_KEY", "")

    # ------------------------------------------------------------------ #
    #  Groq AI                                                             #
    # ------------------------------------------------------------------ #
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "")
    GROQ_API_KEY_FALLBACK: str = os.getenv("GROQ_API_KEY_FALLBACK", "")
    GROQ_MODEL: str = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")

    # ------------------------------------------------------------------ #
    #  WhatsApp Bridge                                                     #
    # ------------------------------------------------------------------ #
    ADMIN_WHATSAPP_NUMBER: str = os.getenv("ADMIN_WHATSAPP_NUMBER", "")
    ADMIN_NOTIFICATION_EMAIL: str = os.getenv("ADMIN_NOTIFICATION_EMAIL", "")
    ADMIN_NOTIFICATION_TEMPLATE_NAME: str = os.getenv("ADMIN_NOTIFICATION_TEMPLATE_NAME", "aa_crm_alert_v1")
    WHATSAPP_BRIDGE_URL: str = os.getenv(
        "WHATSAPP_BRIDGE_URL", "http://localhost:3001"
    )

    # ── WhatsApp Group Routing Configuration ──────────────────────────
    CRM_NEW_LEAD_GROUP: str = os.getenv("CRM_NEW_LEAD_GROUP", "Crm Testing")
    CRM_UPDATES_GROUP: str = os.getenv("CRM_UPDATES_GROUP", "Crm Updates")

    # Backward compatibility aliases
    WHATSAPP_GROUP_NAME: str = os.getenv("WHATSAPP_GROUP_NAME", CRM_NEW_LEAD_GROUP)
    CRM_TESTING_GROUP_NAME: str = os.getenv("CRM_TESTING_GROUP_NAME", CRM_NEW_LEAD_GROUP)
    CRM_UPDATES_GROUP_NAME: str = os.getenv("CRM_UPDATES_GROUP_NAME", CRM_UPDATES_GROUP)
    CRM_TESTING_GROUP_JID: str = os.getenv("CRM_TESTING_GROUP_JID", "")
    CRM_UPDATES_GROUP_JID: str = os.getenv("CRM_UPDATES_GROUP_JID", "")

    # ── Outbound Automation Safety Switch (Redeployment Safety) ───────
    # Master safety switch for candidate-facing outreach (WhatsApp & Email).
    # When false (default), candidate greetings, drip campaigns, follow-ups,
    # welcome/awareness emails and status outreach are strictly disabled.
    # Internal CRM alerts (Baileys group alerts to staff) remain operational.
    # Must be explicitly set to "true" in production once DB and state are validated.
    OUTBOUND_AUTOMATION_ENABLED: bool = os.getenv("OUTBOUND_AUTOMATION_ENABLED", "false").lower() == "true"
    WELCOME_ONLY_AUTOMATION_ENABLED: bool = os.getenv("WELCOME_ONLY_AUTOMATION_ENABLED", "false").lower() == "true"
    CATCHUP_CAMPAIGN_ENABLED: bool = os.getenv("CATCHUP_CAMPAIGN_ENABLED", "false").lower() == "true"

    # ── Dedicated Historical TeleCRM Outreach Campaign (Isolated) ────
    HISTORICAL_TELECRM_CAMPAIGN_ENABLED: bool = os.getenv("HISTORICAL_TELECRM_CAMPAIGN_ENABLED", "false").lower() == "true"
    HISTORICAL_TELECRM_CAMPAIGN_ID: str = os.getenv("HISTORICAL_TELECRM_CAMPAIGN_ID", "telecrm_historical_20261106_20261128")
    HISTORICAL_TELECRM_GROUP_INTERVAL_SECONDS: int = int(os.getenv("HISTORICAL_TELECRM_GROUP_INTERVAL_SECONDS", "300"))
    HISTORICAL_TELECRM_CUSTOMER_INTERVAL_SECONDS: int = int(os.getenv("HISTORICAL_TELECRM_CUSTOMER_INTERVAL_SECONDS", "180"))
    HISTORICAL_TELECRM_MAX_RETRIES: int = int(os.getenv("HISTORICAL_TELECRM_MAX_RETRIES", "3"))
    HISTORICAL_TELECRM_GROUP_NAME: str = os.getenv("HISTORICAL_TELECRM_GROUP_NAME", CRM_NEW_LEAD_GROUP)
    HISTORICAL_TELECRM_GROUP_JID: str = os.getenv("HISTORICAL_TELECRM_GROUP_JID", "120363426881135941@g.us")
    HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_NAME: str = os.getenv("HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_LANGUAGE: str = os.getenv("HISTORICAL_TELECRM_WHATSAPP_TEMPLATE_LANGUAGE", "en_US")

    # ── Outbound Policy and Backpressure config ───────────────────────
    ALLOW_EMAIL_LEAD_WHATSAPP: bool = os.getenv("ALLOW_EMAIL_LEAD_WHATSAPP", "false").lower() == "true"
    OUTBOUND_RATE_LIMIT_MAX: int = int(os.getenv("OUTBOUND_RATE_LIMIT_MAX", "5"))
    OUTBOUND_RATE_LIMIT_WINDOW: int = int(os.getenv("OUTBOUND_RATE_LIMIT_WINDOW", "60"))
    BACKPRESSURE_QUEUE_THRESHOLD: int = int(os.getenv("BACKPRESSURE_QUEUE_THRESHOLD", "10"))

    # ── Lead Communication Queue Config ──────────────────────────────
    INITIAL_SYNC_SKIP_COMMUNICATION: bool = os.getenv("INITIAL_SYNC_SKIP_COMMUNICATION", "true").lower() == "true"
    COMMUNICATION_QUEUE_ENABLED: bool = os.getenv("COMMUNICATION_QUEUE_ENABLED", "true").lower() == "true"
    EMAIL_DISPATCH_INTERVAL_SECONDS: int = int(os.getenv("EMAIL_DISPATCH_INTERVAL_SECONDS", "0"))
    COMMUNICATION_INTERVAL_MINUTES: int = int(os.getenv("COMMUNICATION_INTERVAL_MINUTES", "5"))
    COMMUNICATION_DELAY_MIN: int = int(os.getenv("COMMUNICATION_DELAY_MIN", "300"))
    COMMUNICATION_DELAY_MAX: int = int(os.getenv("COMMUNICATION_DELAY_MAX", "420"))
    MAX_PARALLEL_COMMUNICATIONS: int = int(os.getenv("MAX_PARALLEL_COMMUNICATIONS", "1"))

    # ── Account Protection & Warm-up Config ──────────────────────────
    WARMUP_MODE_ENABLED: bool = os.getenv("WARMUP_MODE_ENABLED", "true").lower() == "true"
    WHATSAPP_BRIDGE_STABILIZATION_SECONDS: int = int(os.getenv("WHATSAPP_BRIDGE_STABILIZATION_SECONDS", "300"))
    MAX_MESSAGES_PER_HOUR: int = int(os.getenv("MAX_MESSAGES_PER_HOUR", "20"))
    MAX_MESSAGES_PER_DAY: int = int(os.getenv("MAX_MESSAGES_PER_DAY", "100"))
    MAX_NEW_CONTACTS_PER_DAY: int = int(os.getenv("MAX_NEW_CONTACTS_PER_DAY", "30"))

    # ── WhatsApp Dedicated Pacing Worker Config ──────────────────────
    WHATSAPP_SEND_INTERVAL_SECONDS: int = int(os.getenv("WHATSAPP_SEND_INTERVAL_SECONDS", "300"))
    WHATSAPP_POST_RELINK_INTERVAL_SECONDS: int = int(os.getenv("WHATSAPP_POST_RELINK_INTERVAL_SECONDS", "600"))
    WHATSAPP_MAX_SENDS_PER_HOUR: int = int(os.getenv("WHATSAPP_MAX_SENDS_PER_HOUR", "8"))
    WHATSAPP_WARMUP_MAX_SENDS_PER_HOUR: int = int(os.getenv("WHATSAPP_WARMUP_MAX_SENDS_PER_HOUR", "4"))
    RECOVERY_THROTTLE_SECONDS: int = int(os.getenv("RECOVERY_THROTTLE_SECONDS", "300"))
    WHATSAPP_SUPPRESSION_BACKOFF_SECONDS: int = int(os.getenv("WHATSAPP_SUPPRESSION_BACKOFF_SECONDS", "60"))

    # ------------------------------------------------------------------ #
    #  WhatsApp Cloud API (Meta Business Platform)                         #
    # ------------------------------------------------------------------ #
    # Token checked against hub.verify_token in Meta's GET verification handshake.
    # Set this to a long random string and enter the same value in the Meta
    # Business dashboard under Webhooks > Edit > Verify Token.
    WHATSAPP_VERIFY_TOKEN: str = os.getenv("WHATSAPP_VERIFY_TOKEN", "")

    # Meta App Secret used to verify X-Hub-Signature-256 on inbound POST payloads.
    # Found in Meta App Dashboard > App Settings > Basic > App Secret.
    WHATSAPP_APP_SECRET: str = os.getenv("WHATSAPP_APP_SECRET", "")

    # Permanent access token for outbound Cloud API sends (System User token).
    # Found in Meta Business Suite > System Users > Generate Token.
    WHATSAPP_CLOUD_ACCESS_TOKEN: str = os.getenv("WHATSAPP_CLOUD_ACCESS_TOKEN", "")

    # WhatsApp Phone Number ID from Meta Business dashboard (needed for outbound sends).
    WHATSAPP_PHONE_NUMBER_ID: str = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")

    # Meta WhatsApp Business Account (WABA) ID for template verification
    META_WABA_ID: str = os.getenv("META_WABA_ID", "")
    META_VERIFY_TEMPLATE_APPROVAL_LIVE: bool = os.getenv("META_VERIFY_TEMPLATE_APPROVAL_LIVE", "true").lower() == "true"

    # Standalone Consent Capture Portal Settings (TeleCRM-independent)
    CONSENT_LINK_TTL_HOURS: int = int(os.getenv("CONSENT_LINK_TTL_HOURS", "72"))
    CONSENT_PORTAL_BASE_URL: str = os.getenv(
        "CONSENT_PORTAL_BASE_URL", "https://184-193-154-249.sslip.io"
    )

    # Independent Email & WhatsApp onboarding (default True: email failure never blocks WA and vice versa)
    INDEPENDENT_CHANNEL_ONBOARDING: bool = os.getenv("INDEPENDENT_CHANNEL_ONBOARDING", "true").lower() == "true"

    # Requested educational enquiry-response email (one-time WELCOME_EMAIL only).
    # Recurring promotional / awareness sequences and non-enquiry Meta MARKETING follow-ups
    # require explicit general or channel-specific marketing permission evidence.
    ENQUIRY_RESPONSE_EMAIL_ENABLED: bool = os.getenv("ENQUIRY_RESPONSE_EMAIL_ENABLED", "true").lower() == "true"

    # One-time welcome WhatsApp acknowledgement (aa_freshlead_welcome_v1) for leads with
    # genuine general business communication permission, documented enquiry-response
    # authorization, verified campaign-level permission, or existing customer-initiated
    # WhatsApp conversation. Bare phone numbers with zero authorization remain suppressed.
    ENQUIRY_RESPONSE_WHATSAPP_ENABLED: bool = (
        os.getenv("ENQUIRY_RESPONSE_WHATSAPP_ENABLED", "true").lower() == "true"
    )

    # Analytics Avenue business WhatsApp number (digits only / E.164) for self-service wa.me
    # continuation links offered in welcome emails when WhatsApp authorization is missing.
    BUSINESS_WHATSAPP_NUMBER: str = os.getenv("BUSINESS_WHATSAPP_NUMBER", "917550279838")

    # Optional comma/JSON list of extra TeleCRM custom field keys carrying genuine opt-ins
    CAMPAIGN_WHATSAPP_CONSENT_KEYS: List[str] = _parse_list(
        os.getenv("CAMPAIGN_WHATSAPP_CONSENT_KEYS", "[]")
    )
    CAMPAIGN_GENERAL_CONSENT_KEYS: List[str] = _parse_list(
        os.getenv("CAMPAIGN_GENERAL_CONSENT_KEYS", "[]")
    )
    CAMPAIGN_EMAIL_CONSENT_KEYS: List[str] = _parse_list(
        os.getenv("CAMPAIGN_EMAIL_CONSENT_KEYS", "[]")
    )
    # Verified campaign-level authorizations (JSON array of objects containing:
    # campaign_id / form_id / campaign_source, authorization_ref, scope, authorized_at (ISO-8601),
    # optional business_name, source, authorized_by, permission_text).
    # Scales to all fresh leads from a verified campaign/form with zero per-lead config.
    CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS: str = os.getenv(
        "CAMPAIGN_LEVEL_WHATSAPP_AUTHORIZATIONS", "[]"
    )
    # Derive factual consent_source / consent_timestamp ONLY when explicit affirmative consent
    # is present alongside a genuine campaign form/source ID and submission timestamp in payload.
    CAMPAIGN_AUTO_RESOLVE_PROVENANCE_FROM_SOURCE: bool = (
        os.getenv("CAMPAIGN_AUTO_RESOLVE_PROVENANCE_FROM_SOURCE", "true").lower() == "true"
    )

    # Optional testing mechanism: Pre-authorized WhatsApp test contacts (JSON array of objects
    # containing phone (E.164), authorization_ref, scope, authorized_at (ISO-8601)).
    # Empty by default (fail closed). NOT required for ordinary eligible production leads.
    PREAUTHORIZED_WHATSAPP_TEST_CONTACTS: str = os.getenv(
        "PREAUTHORIZED_WHATSAPP_TEST_CONTACTS", "[]"
    )

    # Optional genuinely non-promotional UTILITY acknowledgement template (must be approved
    # on Meta WABA as category=UTILITY before configuring). Empty by default so promotional
    # MARKETING templates (aa_freshlead_welcome_v1) are never bypassed by enquiry-only auth.
    META_ACKNOWLEDGEMENT_TEMPLATE_NAME: str = os.getenv(
        "META_ACKNOWLEDGEMENT_TEMPLATE_NAME", ""
    )

    # Configurable WhatsApp candidate greeting template details
    META_GREETING_TEMPLATE_NAME: str = os.getenv("META_GREETING_TEMPLATE_NAME", "aa_freshlead_welcome_v1")
    META_GREETING_TEMPLATE_LANGUAGE: str = os.getenv("META_GREETING_TEMPLATE_LANGUAGE", "en_US")
    WHATSAPP_131049_RETRY_COOLDOWN_HOURS: int = int(os.getenv("WHATSAPP_131049_RETRY_COOLDOWN_HOURS", "24"))

    # ── Pipeline Follow-up Templates & Historical Cutoff ─────────────
    FOLLOWUP_ACTIVATION_CUTOFF: str = os.getenv("FOLLOWUP_ACTIVATION_CUTOFF", "2026-08-26T17:00:00+05:30")
    META_TEMPLATE_FRESH_LEAD_DAY1: str = os.getenv("META_TEMPLATE_FRESH_LEAD_DAY1", "aa_freshlead_day1_followup")
    META_TEMPLATE_FRESH_LEAD_DAY2: str = os.getenv("META_TEMPLATE_FRESH_LEAD_DAY2", "aa_freshlead_day2_followup")
    META_TEMPLATE_FRESH_LEAD_DAY4: str = os.getenv("META_TEMPLATE_FRESH_LEAD_DAY4", "aa_freshlead_day4_followup")
    META_TEMPLATE_PRES_SCHED_DAY1: str = os.getenv("META_TEMPLATE_PRES_SCHED_DAY1", "aa_pres_sched_day1_followup")
    META_TEMPLATE_PRES_SCHED_DAY2: str = os.getenv("META_TEMPLATE_PRES_SCHED_DAY2", "aa_pres_sched_day2_followup")
    META_TEMPLATE_PRES_SCHED_DAY3: str = os.getenv("META_TEMPLATE_PRES_SCHED_DAY3", "aa_pres_sched_day3_followup")
    META_TEMPLATE_PRES_DONE_DAY4: str = os.getenv("META_TEMPLATE_PRES_DONE_DAY4", "aa_pres_done_day4_followup")
    META_TEMPLATE_CALL_NOT_PICKED: str = os.getenv("META_TEMPLATE_CALL_NOT_PICKED", "aa_call_not_picked")
    META_TEMPLATE_FEE_PENDING: str = os.getenv("META_TEMPLATE_FEE_PENDING", "aa_fee_pending_reminder")
    META_TEMPLATE_FEE_PENDING_DAY2: str = os.getenv("META_TEMPLATE_FEE_PENDING_DAY2", "aa_fee_pending_day2_followup")
    META_TEMPLATE_FEE_PENDING_DAY4: str = os.getenv("META_TEMPLATE_FEE_PENDING_DAY4", "aa_fee_pending_day4_followup")
    META_TEMPLATE_WON_ONBOARDING: str = os.getenv("META_TEMPLATE_WON_ONBOARDING", "aa_won_onboarding_v3")

    # ── Smart Lead Follow-Up System Configuration ─────────────────────
    FOLLOWUP_5M_ENABLED: bool = os.getenv("FOLLOWUP_5M_ENABLED", "true").lower() == "true"
    FOLLOWUP_30M_ENABLED: bool = os.getenv("FOLLOWUP_30M_ENABLED", "true").lower() == "true"
    FOLLOWUP_1H_ENABLED: bool = os.getenv("FOLLOWUP_1H_ENABLED", "true").lower() == "true"
    FOLLOWUP_6H_ENABLED: bool = os.getenv("FOLLOWUP_6H_ENABLED", "true").lower() == "true"

    FOLLOWUP_5M_DELAY_MINUTES: int = int(os.getenv("FOLLOWUP_5M_DELAY_MINUTES", "5"))
    FOLLOWUP_15M_DELAY_MINUTES: int = int(os.getenv("FOLLOWUP_15M_DELAY_MINUTES", "15"))
    FOLLOWUP_30M_DELAY_MINUTES: int = int(os.getenv("FOLLOWUP_30M_DELAY_MINUTES", "30"))
    FOLLOWUP_1H_DELAY_MINUTES: int = int(os.getenv("FOLLOWUP_1H_DELAY_MINUTES", "60"))
    FOLLOWUP_6H_DELAY_MINUTES: int = int(os.getenv("FOLLOWUP_6H_DELAY_MINUTES", "360"))

    BUSINESS_HOURS_START: int = int(os.getenv("BUSINESS_HOURS_START", "9"))     # 09:00:00 IST
    BUSINESS_HOURS_END: int = int(os.getenv("BUSINESS_HOURS_END", "22"))        # 22:00:00 IST (exclusive)
    BUSINESS_TIMEZONE: str = os.getenv("BUSINESS_TIMEZONE", "Asia/Kolkata")

    CONVERSATION_FOLLOWUP_ENABLED: bool = os.getenv("CONVERSATION_FOLLOWUP_ENABLED", "true").lower() == "true"
    CONVERSATION_FOLLOWUP_INACTIVITY_HOURS: int = int(os.getenv("CONVERSATION_FOLLOWUP_INACTIVITY_HOURS", "4"))
    CONVERSATION_FOLLOWUP_MAX_PER_LEAD: int = int(os.getenv("CONVERSATION_FOLLOWUP_MAX_PER_LEAD", "2"))
    PROACTIVE_MESSAGE_COOLDOWN_MINUTES: int = int(os.getenv("PROACTIVE_MESSAGE_COOLDOWN_MINUTES", "15"))

    FOLLOWUP_SCHEDULER_INTERVAL_SECONDS: int = int(os.getenv("FOLLOWUP_SCHEDULER_INTERVAL_SECONDS", "300"))
    RUN_FOLLOWUP_SCHEDULER: bool = os.getenv("RUN_FOLLOWUP_SCHEDULER", "false").lower() == "true"

    META_FOLLOWUP_5M_TEMPLATE: str = os.getenv("META_FOLLOWUP_5M_TEMPLATE", "aa_followup_5m")
    META_FOLLOWUP_30M_TEMPLATE: str = os.getenv("META_FOLLOWUP_30M_TEMPLATE", "aa_followup_30m")
    META_FOLLOWUP_1H_TEMPLATE: str = os.getenv("META_FOLLOWUP_1H_TEMPLATE", "aa_followup_1h")
    META_FOLLOWUP_6H_TEMPLATE: str = os.getenv("META_FOLLOWUP_6H_TEMPLATE", "aa_followup_6h")
    META_MEMORY_FOLLOWUP_TEMPLATE: str = os.getenv("META_MEMORY_FOLLOWUP_TEMPLATE", "aa_freshlead_day2_followup")

    # ── Post-Conversation Consultant Re-Engagement Configuration ─────
    POST_CONVERSATION_FOLLOWUP_ENABLED: bool = os.getenv("POST_CONVERSATION_FOLLOWUP_ENABLED", "true").lower() == "true"
    POST_CONVERSATION_15M_DELAY_MINUTES: int = int(os.getenv("POST_CONVERSATION_15M_DELAY_MINUTES", "15"))
    POST_CONVERSATION_1H_DELAY_MINUTES: int = int(os.getenv("POST_CONVERSATION_1H_DELAY_MINUTES", "60"))
    META_POST_CONVERSATION_15M_TEMPLATE: str = os.getenv("META_POST_CONVERSATION_15M_TEMPLATE", "aa_freshlead_day1_followup")
    META_POST_CONVERSATION_1H_TEMPLATE: str = os.getenv("META_POST_CONVERSATION_1H_TEMPLATE", "aa_freshlead_day2_followup")

    OPT_OUT_KEYWORDS: str = os.getenv(
        "OPT_OUT_KEYWORDS",
        "STOP|UNSUBSCRIBE|DO NOT MESSAGE|REMOVE ME|OPT OUT|OPTOUT|DONT CONTACT|DO NOT CONTACT|NOT INTERESTED"
    )

    # WhatsApp Typing Indicator Configuration
    ENABLE_WHATSAPP_TYPING_INDICATOR: bool = os.getenv("ENABLE_WHATSAPP_TYPING_INDICATOR", "true").lower() == "true"
    TYPING_INDICATOR_TIMEOUT_SECONDS: float = float(os.getenv("TYPING_INDICATOR_TIMEOUT_SECONDS", "15.0"))

    # System Component Versions
    PROMPT_VERSION: str = "v8.0.0-sales-consultant"
    MODEL_VERSION: str = "groq/llama-3.3-70b-versatile"
    RAG_VERSION: str = "v7.0.0-enterprise-rag"
    POLICY_VERSION: str = "v3.0.0-deterministic-orchestrator"
    GIT_COMMIT_SHA: str = os.getenv("GIT_COMMIT_SHA", "dev-phase5-latest")

    # Transport Selection: "cloud_api" (primary, Meta official) or "baileys" (legacy fallback)
    WHATSAPP_TRANSPORT: str = os.getenv("WHATSAPP_TRANSPORT", "cloud_api")



    # ------------------------------------------------------------------ #
    #  SMTP / Email Service                                                #
    # ------------------------------------------------------------------ #
    SMTP_HOST: str = os.getenv("SMTP_HOST", "")
    SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USERNAME: str = os.getenv("SMTP_USERNAME", "")
    SMTP_PASSWORD: str = os.getenv("SMTP_PASSWORD", "")
    SMTP_TLS: bool = os.getenv("SMTP_TLS", "true").lower() == "true"
    SMTP_FROM_EMAIL: str = os.getenv("SMTP_FROM_EMAIL", "")
    SMTP_FROM_NAME: str = os.getenv("SMTP_FROM_NAME", "Analytics Avenue")
    SMTP_CC_EMAIL: str = os.getenv(
        "SMTP_CC_EMAIL",
        "madhu.consultant@analyticsavenue.in, vetri.consultant@analyticsavenue.in, subramanidatascientist@gmail.com, suba.consultant@analyticsavenue.in, Lavanya.consultant@analyticsavenue.in",
    )

    # ------------------------------------------------------------------ #
    #  CORS / Security                                                     #
    # ------------------------------------------------------------------ #
    CORS_ORIGINS: List[str] = _parse_list(
        os.getenv("CORS_ORIGINS", '["http://localhost:3000"]')
    )
    SECRET_KEY: str = os.getenv("SECRET_KEY", "change-me-in-production")
    ADMIN_SECRET: str = os.getenv("ADMIN_SECRET", "change-me-admin-secret")

    # ------------------------------------------------------------------ #
    #  Role Separators for Background Workers (Phase 15)                  #
    # ------------------------------------------------------------------ #
    RUN_WEB_API: bool = os.getenv("RUN_WEB_API", "true").lower() == "true"
    RUN_TELECRM_SCHEDULER: bool = os.getenv("RUN_TELECRM_SCHEDULER", "true").lower() == "true"
    RUN_CAMPAIGN_SCHEDULER: bool = os.getenv("RUN_CAMPAIGN_SCHEDULER", "true").lower() == "true"
    RUN_OUTBOUND_QUEUE: bool = os.getenv("RUN_OUTBOUND_QUEUE", "true").lower() == "true"
    RUN_EMAIL_POLLER: bool = os.getenv("RUN_EMAIL_POLLER", "true").lower() == "true"

    # Enable / disable the Awareness email follow-up scheduler
    RUN_AWARENESS_SCHEDULER: bool = os.getenv("RUN_AWARENESS_SCHEDULER", "true").lower() == "true"

    # How often (seconds) the awareness scheduler scans for due follow-ups (default: 900 = 15 min)
    AWARENESS_CHECK_INTERVAL_SECONDS: int = int(
        os.getenv("AWARENESS_CHECK_INTERVAL_SECONDS", "900")
    )

    # IST send-window: emails only dispatched between these hours (24h clock, IST Asia/Kolkata)
    AWARENESS_SEND_WINDOW_START_HOUR: int = int(
        os.getenv("AWARENESS_SEND_WINDOW_START_HOUR", "9")   # 9 AM IST
    )
    AWARENESS_SEND_WINDOW_END_HOUR: int = int(
        os.getenv("AWARENESS_SEND_WINDOW_END_HOUR", "21")    # 9 PM IST
    )

    # ------------------------------------------------------------------ #
    #  IMAP — Incoming Email Polling                                       #
    # ------------------------------------------------------------------ #
    IMAP_HOST: str = os.getenv("IMAP_HOST", "imap.gmail.com")
    IMAP_PORT: int = int(os.getenv("IMAP_PORT", "993"))
    IMAP_USERNAME: str = os.getenv("IMAP_USERNAME", "")
    IMAP_PASSWORD: str = os.getenv("IMAP_PASSWORD", "")
    IMAP_USE_SSL: bool = os.getenv("IMAP_USE_SSL", "true").lower() == "true"
    IMAP_POLL_INTERVAL_SECONDS: int = int(os.getenv("IMAP_POLL_INTERVAL_SECONDS", "30"))
    EMAIL_INBOX_FOLDER: str = os.getenv("EMAIL_INBOX_FOLDER", "INBOX")

    # ------------------------------------------------------------------ #
    #  Logging                                                             #
    # ------------------------------------------------------------------ #
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()
    # JSON or human-readable logs ("json" | "human")
    LOG_FORMAT: str = os.getenv("LOG_FORMAT", "json").lower()

    # ------------------------------------------------------------------ #
    #  AI Pipeline                                                         #
    # ------------------------------------------------------------------ #
    # Hard timeout for Groq LLM calls (seconds)
    GROQ_TIMEOUT_SECONDS: float = float(os.getenv("GROQ_TIMEOUT_SECONDS", "15.0"))

    # Hard timeout for CrossEncoder reranking (milliseconds).
    # Default 1200ms — bounded for responsive candidate scoring with fast fallback.
    RAG_RERANK_TIMEOUT_MS: int = int(os.getenv("RAG_RERANK_TIMEOUT_MS", "1200"))

    # Single authoritative hard timeout for message handler watchdog (seconds)
    WATCHDOG_TIMEOUT_SECONDS: float = float(os.getenv("WATCHDOG_TIMEOUT_SECONDS", "15.0"))

    # Hard timeout for LLM graph node completion call (seconds)
    LLM_NODE_TIMEOUT_SECONDS: float = float(os.getenv("LLM_NODE_TIMEOUT_SECONDS", "12.0"))

    # Hard timeout for QA node validation checks (seconds)
    QA_VALIDATION_TIMEOUT_SECONDS: float = float(os.getenv("QA_VALIDATION_TIMEOUT_SECONDS", "4.0"))

    # CPU Resource Limits & Pool Caps
    EMBEDDING_MAX_WORKERS: int = int(os.getenv("EMBEDDING_MAX_WORKERS", "2"))
    RERANKER_MAX_WORKERS: int = int(os.getenv("RERANKER_MAX_WORKERS", "2"))
    CPU_GENERAL_MAX_WORKERS: int = int(os.getenv("CPU_GENERAL_MAX_WORKERS", "2"))

    # Groq account TPM (tokens-per-minute) budget ceiling (default 7000 tokens/min with 1000 headroom below 8000)
    GROQ_TPM_LIMIT: int = int(os.getenv("GROQ_TPM_LIMIT", "7000"))

    # Semantic cache similarity threshold (0.0–1.0)
    SEMANTIC_CACHE_THRESHOLD: float = float(os.getenv("SEMANTIC_CACHE_THRESHOLD", "0.95"))

    # Max LLM regeneration retries on quality score failure
    MAX_RESPONSE_RETRIES: int = int(os.getenv("MAX_RESPONSE_RETRIES", "1"))

    # Enable per-request pipeline trace (admin-only debug mode)
    PIPELINE_TRACE_ENABLED: bool = os.getenv("PIPELINE_TRACE_ENABLED", "false").lower() == "true"

    # ------------------------------------------------------------------ #
    #  A/B Prompt Versioning                                               #
    # ------------------------------------------------------------------ #
    # Enable A/B prompt variant testing
    AB_PROMPT_ENABLED: bool = os.getenv("AB_PROMPT_ENABLED", "false").lower() == "true"

    # Distribution of A/B variants (JSON: {"A": 0.7, "B": 0.2, "C": 0.1})
    AB_PROMPT_DISTRIBUTION: str = os.getenv("AB_PROMPT_DISTRIBUTION", '{"A": 1.0}')

    # ------------------------------------------------------------------ #
    #  RAG Confidence Decision Thresholds                                  #
    # ------------------------------------------------------------------ #
    # Score >= this → answer directly from context (no LLM creativity needed)
    RAG_DIRECT_ANSWER_THRESHOLD: float = float(os.getenv("RAG_DIRECT_ANSWER_THRESHOLD", "0.90"))

    # Score >= this → use LLM with RAG context
    RAG_LLM_THRESHOLD: float = float(os.getenv("RAG_LLM_THRESHOLD", "0.45"))

    # Score < RAG_LLM_THRESHOLD → ask clarification
    # (handled in planner.py PlannerRoute.FALLBACK)

    # ------------------------------------------------------------------ #
    #  Enterprise RAG Upgrade Flags                                        #
    # ------------------------------------------------------------------ #
    ENABLE_ADAPTIVE_TOP_K: bool = os.getenv("ENABLE_ADAPTIVE_TOP_K", "true").lower() == "true"
    ENABLE_METADATA_SCORING: bool = os.getenv("ENABLE_METADATA_SCORING", "true").lower() == "true"
    ENABLE_TOPIC_TRACKER: bool = os.getenv("ENABLE_TOPIC_TRACKER", "true").lower() == "true"
    TOPIC_CONTEXT_WINDOW: int = int(os.getenv("TOPIC_CONTEXT_WINDOW", "5"))
    ENABLE_ANSWER_VALIDATION: bool = os.getenv("ENABLE_ANSWER_VALIDATION", "true").lower() == "true"
    ANSWER_VALIDATION_THRESHOLD: float = float(os.getenv("ANSWER_VALIDATION_THRESHOLD", "0.65"))
    MAX_REGENERATION_ATTEMPTS: int = int(os.getenv("MAX_REGENERATION_ATTEMPTS", "2"))
    ENABLE_SEMANTIC_QUERY_UNDERSTANDING: bool = (
        os.getenv("ENABLE_SEMANTIC_QUERY_UNDERSTANDING", "true").lower() == "true"
    )
    INTENT_CLASSIFIER_VERSION: str = os.getenv("INTENT_CLASSIFIER_VERSION", "hierarchical_v2")
    RAG_CLARIFICATION_THRESHOLD: float = float(os.getenv("RAG_CLARIFICATION_THRESHOLD", "0.50"))

    # ── Rollout Safety & RAG Gate Flags ──────────────────────────────
    ENABLE_IDENTITY_GATE: bool = os.getenv("ENABLE_IDENTITY_GATE", "true").lower() == "true"
    ENABLE_STANDALONE_QUERY_ISOLATION: bool = (
        os.getenv("ENABLE_STANDALONE_QUERY_ISOLATION", "true").lower() == "true"
    )
    RAG_RELEVANCE_THRESHOLD: float = float(os.getenv("RAG_RELEVANCE_THRESHOLD", "0.505"))

    # ------------------------------------------------------------------ #
    #  Knowledge Base Paths                                                #
    # ------------------------------------------------------------------ #
    # Root folder containing PDF knowledge source files
    KNOWLEDGE_BASE_DIR: str = os.getenv(
        "KNOWLEDGE_BASE_DIR",
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "Knowledge base"),
    )

    # Folder where FAISS indexes / BM25 mappings are persisted
    KNOWLEDGE_STORE_DIR: str = os.getenv(
        "KNOWLEDGE_STORE_DIR",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "knowledge_store"),
    )

    # ------------------------------------------------------------------ #
    #  Multi-Query Retrieval                                               #
    # ------------------------------------------------------------------ #
    # Generate additional query reformulations before retrieval.
    # Increases recall at the cost of slightly more FAISS/BM25 calls.
    ENABLE_MULTI_QUERY_RETRIEVAL: bool = (
        os.getenv("ENABLE_MULTI_QUERY_RETRIEVAL", "true").lower() == "true"
    )

    # Minimum number of sub-queries to generate (including the original)
    MULTI_QUERY_COUNT: int = int(os.getenv("MULTI_QUERY_COUNT", "2"))

    # ------------------------------------------------------------------ #
    #  RAG Chunk Quality                                                   #
    # ------------------------------------------------------------------ #
    # Chunks scoring below this value after RRF merge are hard-dropped
    # before passing to the CrossEncoder reranker.
    RAG_CHUNK_MIN_SCORE: float = float(os.getenv("RAG_CHUNK_MIN_SCORE", "0.35"))

    # ------------------------------------------------------------------ #
    #  Knowledge Versioning                                                #
    # ------------------------------------------------------------------ #
    # Current knowledge base version tag
    KNOWLEDGE_VERSION: str = os.getenv("KNOWLEDGE_VERSION", "v2.0.0-canonical-faqs")

    # ------------------------------------------------------------------ #
    #  Handoff Lifecycle                                                   #
    # ------------------------------------------------------------------ #
    HANDOFF_TIMEOUT_HOURS: int = int(os.getenv("HANDOFF_TIMEOUT_HOURS", "4"))
    RUN_HANDOFF_EXPIRY_SCANNER: bool = os.getenv("RUN_HANDOFF_EXPIRY_SCANNER", "true").lower() == "true"

    # ------------------------------------------------------------------ #
    #  Avy Phase 5: RAG Reliability & Guardrails                         #
    # ------------------------------------------------------------------ #
    ENABLE_CANONICAL_REGEN_GUARD: bool = os.getenv("ENABLE_CANONICAL_REGEN_GUARD", "true").lower() == "true"
    LANGGRAPH_RECURSION_LIMIT: int = int(os.getenv("LANGGRAPH_RECURSION_LIMIT", "25"))
    CANONICAL_EVIDENCE_ID_FIX: bool = os.getenv("CANONICAL_EVIDENCE_ID_FIX", "true").lower() == "true"
    # T2 (P0): Compound & Persona RAG retrieval improvements
    ENABLE_CANONICAL_SEMANTIC_SEARCH: bool = os.getenv("ENABLE_CANONICAL_SEMANTIC_SEARCH", "true").lower() == "true"
    ENABLE_PERSONA_EXTRACTION_FOR_RETRIEVAL: bool = os.getenv("ENABLE_PERSONA_EXTRACTION_FOR_RETRIEVAL", "true").lower() == "true"
    ENABLE_ADAPTIVE_SECOND_PASS_VARIATION: bool = os.getenv("ENABLE_ADAPTIVE_SECOND_PASS_VARIATION", "true").lower() == "true"
    ENABLE_FALLBACK_CANONICAL_CONSULTANT_OFFER: bool = os.getenv("ENABLE_FALLBACK_CANONICAL_CONSULTANT_OFFER", "true").lower() == "true"
    # T3 (P0): Follow-up vs live conversation race & recovery guards
    ENABLE_FOLLOWUP_INBOUND_RACE_GUARD: bool = os.getenv("ENABLE_FOLLOWUP_INBOUND_RACE_GUARD", "true").lower() == "true"
    SUPPRESS_NURTURE_INBOUND_WINDOW_MINUTES: int = int(os.getenv("SUPPRESS_NURTURE_INBOUND_WINDOW_MINUTES", "30"))
    ENABLE_FOLLOWUP_USER_LOCK_CHECK: bool = os.getenv("ENABLE_FOLLOWUP_USER_LOCK_CHECK", "true").lower() == "true"
    STARTUP_QUEUE_RECOVERY_MAX_AGE_SECONDS: int = int(os.getenv("STARTUP_QUEUE_RECOVERY_MAX_AGE_SECONDS", "7200"))
    FOLLOWUP_WINDOW_CLOSED_DEFER_HOURS: int = int(os.getenv("FOLLOWUP_WINDOW_CLOSED_DEFER_HOURS", "6"))
    # T4 (P1): Canonical lead resolution & deduplication
    ENABLE_CANONICAL_LEAD_RESOLUTION: bool = os.getenv("ENABLE_CANONICAL_LEAD_RESOLUTION", "true").lower() == "true"
    AUTO_MERGE_DUPLICATE_LEADS: bool = os.getenv("AUTO_MERGE_DUPLICATE_LEADS", "true").lower() == "true"
    # T5 (P1): Intent router confidence calibration & paraphrase parity
    ENABLE_INTENT_CONFIDENCE_CALIBRATION: bool = os.getenv("ENABLE_INTENT_CONFIDENCE_CALIBRATION", "true").lower() == "true"
    # T6 (P1): CrossEncoder reranker scores calibration & timeout cap
    ENABLE_RERANKER_SCORE_CALIBRATION: bool = os.getenv("ENABLE_RERANKER_SCORE_CALIBRATION", "true").lower() == "true"
    # T7 (P1): Pipeline observability & metrics correctness
    ENABLE_OBSERVABILITY_METRICS_CALIBRATION: bool = os.getenv("ENABLE_OBSERVABILITY_METRICS_CALIBRATION", "true").lower() == "true"
    # T8 (P1): Evaluation harness & CI gate
    ENABLE_EVALUATION_HARNESS_GATE: bool = os.getenv("ENABLE_EVALUATION_HARNESS_GATE", "true").lower() == "true"
    # T9 (P1): Multi-layer guardrails, HMAC verification, strike counter
    ENABLE_SECURITY_GUARDRAILS_HARDENING: bool = os.getenv("ENABLE_SECURITY_GUARDRAILS_HARDENING", "true").lower() == "true"
    ENABLE_WEBHOOK_HMAC_VERIFICATION: bool = os.getenv("ENABLE_WEBHOOK_HMAC_VERIFICATION", "true").lower() == "true"
    ENABLE_PER_PHONE_STRIKE_RATE_LIMITER: bool = os.getenv("ENABLE_PER_PHONE_STRIKE_RATE_LIMITER", "true").lower() == "true"
    MAX_USER_MESSAGE_LENGTH: int = int(os.getenv("MAX_USER_MESSAGE_LENGTH", "1000"))
    SECURITY_MAX_STRIKES_PER_PHONE: int = int(os.getenv("SECURITY_MAX_STRIKES_PER_PHONE", "3"))
    # T10 (P2): Production hygiene, offline HF hub, reduced LangGraph checkpoint writes
    ENABLE_PRODUCTION_HYGIENE: bool = os.getenv("ENABLE_PRODUCTION_HYGIENE", "true").lower() == "true"
    ENABLE_REDUCED_CHECKPOINT_WRITES: bool = os.getenv("ENABLE_REDUCED_CHECKPOINT_WRITES", "true").lower() == "true"
    HF_HUB_OFFLINE: bool = os.getenv("HF_HUB_OFFLINE", "1").lower() in ("1", "true", "yes")


    # ------------------------------------------------------------------ #
    #  Computed helpers                                                    #
    # ------------------------------------------------------------------ #

    @property
    def telecrm_sync_url(self) -> str:
        """Return the resolved TeleCRM Sync API URL."""
        url = self.TELECRM_SYNC_API_URL
        if "{enterprise_id}" in url:
            url = url.replace("{enterprise_id}", self.TELECRM_ENTERPRISE_ID)
        return url

    # ------------------------------------------------------------------ #
    #  Startup Validation                                                  #
    # ------------------------------------------------------------------ #

    def validate_smtp(self) -> None:
        """Log warnings for missing SMTP configuration."""
        import logging
        _logger = logging.getLogger(__name__)

        missing = []
        for field in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM_EMAIL"):
            if not getattr(self, field):
                missing.append(field)

        if missing:
            _logger.warning(
                f"⚠️  SMTP not fully configured — missing: {', '.join(missing)}. "
                "Welcome emails will be SKIPPED until these are set in .env"
            )
        else:
            _logger.info(
                f"✅ SMTP configured | host={self.SMTP_HOST}:{self.SMTP_PORT} "
                f"from={self.SMTP_FROM_NAME} <{self.SMTP_FROM_EMAIL}>"
            )

    def validate_crm_group(self) -> None:
        """Log CRM group routing configuration for visibility."""
        import logging
        _logger = logging.getLogger(__name__)
        if (self.CRM_TESTING_GROUP_JID or "").strip() == "1203630248888@g.us":
            _logger.warning(
                "⚠️  CRM_TESTING_GROUP_JID is set to legacy placeholder '1203630248888@g.us'. "
                "Set the real WhatsApp group JID in .env or leave blank for live /groups lookup."
            )
        _logger.info(
            f"🛡️  CRM Group Routing ACTIVE | "
            f"new_lead_group='{self.CRM_NEW_LEAD_GROUP}' | "
            f"updates_group='{self.CRM_UPDATES_GROUP}' | "
            "allowed_types=[CRM_NOTIFICATION, HUMAN_HANDOFF_ALERT, PIPELINE_FAILURE_ALERT]"
        )

    def validate_telecrm_sync(self) -> None:
        """Log TeleCRM Sync API configuration at startup."""
        import logging
        _logger = logging.getLogger(__name__)

        if not self.TELECRM_ACCESS_TOKEN:
            _logger.error(
                "❌ TELECRM_ACCESS_TOKEN is not set! "
                "The sync scheduler cannot authenticate with TeleCRM. "
                "Set TELECRM_ACCESS_TOKEN in .env"
            )
        else:
            from app.utils.comm_utils import mask_secret
            _logger.info(
                f"✅ TeleCRM Sync API configured | "
                f"url={self.telecrm_sync_url} | "
                f"interval={self.TELECRM_PULL_INTERVAL_SECONDS}s | "
                f"page_size={self.TELECRM_SYNC_PAGE_SIZE} | "
                f"max_pages={self.TELECRM_SYNC_MAX_PAGES} | "
                f"overlap_minutes={self.TELECRM_SYNC_OVERLAP_MINUTES} | "
                f"token_masked={mask_secret(self.TELECRM_ACCESS_TOKEN)}"
            )

        if not self.TELECRM_POLLING_ENABLED:
            _logger.warning(
                "⏸️  TELECRM_POLLING_ENABLED=false: TeleCRM lead polling is PAUSED (emergency pause). "
                "The sync scheduler will not run or fetch leads from TeleCRM."
            )
        else:
            _logger.info("▶️  TELECRM_POLLING_ENABLED=true: TeleCRM lead polling is ACTIVE.")

    def validate_outbound_safety(self) -> None:
        """Log outbound automation safety switch status at startup."""
        import logging
        _logger = logging.getLogger(__name__)
        if not self.OUTBOUND_AUTOMATION_ENABLED:
            _logger.warning(
                "🔒 OUTBOUND_AUTOMATION_ENABLED=false: Candidate-facing WhatsApp & Email sends are DISABLED. "
                "No candidate greetings, drip campaigns, follow-ups, or welcome/status emails will be enqueued or dispatched. "
                "Internal CRM notifications remain active. Operator must validate DB state and set OUTBOUND_AUTOMATION_ENABLED=true to enable."
            )
        else:
            _logger.info(
                "🚀 OUTBOUND_AUTOMATION_ENABLED=true: Candidate-facing outbound automation is ACTIVE."
            )

        if self.CATCHUP_CAMPAIGN_ENABLED:
            _logger.info(
                "🎯 CATCHUP_CAMPAIGN_ENABLED=true: Dedicated Catch-Up Campaign mode is ACTIVE. "
                "Authorized catch-up campaign WhatsApp & Email tasks will be processed."
            )
        else:
            _logger.info(
                "🔒 CATCHUP_CAMPAIGN_ENABLED=false: Catch-Up Campaign outreach is DISABLED."
            )

        if self.HISTORICAL_TELECRM_CAMPAIGN_ENABLED:
            _logger.info(
                f"📣 HISTORICAL_TELECRM_CAMPAIGN_ENABLED=true: Historical TeleCRM campaign "
                f"({self.HISTORICAL_TELECRM_CAMPAIGN_ID}) is ENABLED."
            )
        else:
            _logger.info(
                f"🔒 HISTORICAL_TELECRM_CAMPAIGN_ENABLED=false: Historical TeleCRM campaign "
                f"({self.HISTORICAL_TELECRM_CAMPAIGN_ID}) is DISABLED."
            )

        try:
            from app.services.consent_service import ConsentService
            from app.utils.comm_utils import mask_phone
            preauth_contacts = ConsentService.get_preauthorized_whatsapp_test_contacts()
            if preauth_contacts:
                masked = [mask_phone(c["phone_e164"]) for c in preauth_contacts]
                _logger.info(
                    f"✅ PREAUTHORIZED_WHATSAPP_TEST_CONTACTS loaded | count={len(preauth_contacts)} | "
                    f"phones={masked}"
                )
        except Exception as preauth_err:
            _logger.warning(f"⚠️  PREAUTHORIZED_WHATSAPP_TEST_CONTACTS validation failed: {preauth_err}")


    def __init__(self, **values) -> None:
        self.TELECRM_POLLING_ENABLED: bool = (
            os.getenv("TELECRM_POLLING_ENABLED", "false").lower() == "true"
        )
        for k, v in values.items():
            setattr(self, k, v)


settings = Settings()