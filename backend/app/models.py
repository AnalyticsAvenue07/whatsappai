from sqlalchemy import Column, Index, Integer, String, DateTime, Text, Boolean, JSON, ForeignKey, Float, UniqueConstraint
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship, validates
from app.database import Base


class Lead(Base):
    __tablename__ = "leads"

    id = Column(Integer, primary_key=True, index=True)
    lead_id = Column(String, unique=True, index=True)
    name = Column(String)
    phone = Column(String, index=True)
    email = Column(String)
    status = Column(String)
    source = Column(String)
    # ── Source-Aware Lead Ingestion & Permission Evidence Metadata ──────────
    source_normalized = Column(String(32), default="UNKNOWN", server_default="UNKNOWN", nullable=True, index=True)
    fb_campaign_id = Column(String(128), nullable=True, index=True)
    fb_ad_id = Column(String(128), nullable=True)
    fb_form_id = Column(String(128), nullable=True)
    source_timestamp = Column(DateTime(timezone=True), nullable=True)
    permission_evidence = Column(JSON, nullable=True)
    data = Column(JSON)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    first_seen_at = Column(DateTime(timezone=True), nullable=True)
    last_seen_at = Column(DateTime(timezone=True), nullable=True)

    # ── Welcome / Greeting idempotency & channel status tracking ─────────
    email_status = Column(String(64), default="NOT_CREATED", server_default="NOT_CREATED", nullable=False)
    whatsapp_status = Column(String(64), default="NOT_CREATED", server_default="NOT_CREATED", nullable=False)
    welcome_email_sent = Column(Boolean, default=False, nullable=False, server_default="false")
    welcome_whatsapp_sent = Column(Boolean, default=False, nullable=False, server_default="false")
    welcome_sent_at = Column(DateTime(timezone=True), nullable=True)
    notification_sent = Column(Boolean, default=False, nullable=False, server_default="false")

    # ── Status Sync & Automation Tracking ──────────────────────────────
    status_updated_at = Column(DateTime(timezone=True), nullable=True)
    status_source = Column(String(64), default="telecrm", server_default="telecrm")
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    status_version = Column(Integer, default=0, nullable=False, server_default="0")
    last_status_email_sent = Column(String(100), nullable=True)
    last_status_email_sent_at = Column(DateTime(timezone=True), nullable=True)
    telecrm_push_pending = Column(Boolean, default=False, nullable=False, server_default="false")
    telecrm_push_error = Column(Text, nullable=True)
    # ── Dedicated Email-Only Pacing Tracking ──────────
    scheduled_email_time = Column(DateTime(timezone=True), nullable=True, index=True)
    email_attempts = Column(Integer, default=0, nullable=False, server_default="0")
    email_last_attempt = Column(DateTime(timezone=True), nullable=True)
    email_worker_id = Column(String(100), nullable=True)
    email_locked_until = Column(DateTime(timezone=True), nullable=True)
    email_sent_at = Column(DateTime(timezone=True), nullable=True)
    email_error = Column(Text, nullable=True)

    # ── Historical Lead & Account Protection Flags ────────────────────────
    historical_import = Column(Boolean, default=False, nullable=False, server_default="false")
    communication_pending = Column(Boolean, default=True, nullable=False, server_default="true")

    # ── Meta Cloud API — 24h Session Window & Cutover & Compliance ───────
    last_customer_message_at = Column(DateTime(timezone=True), nullable=True)
    migrated_to_meta_api     = Column(Boolean, default=True, nullable=False, server_default="true")
    opted_out                = Column(Boolean, default=False, nullable=False, server_default="false")
    opted_out_at             = Column(DateTime(timezone=True), nullable=True)
    email_opted_out          = Column(Boolean, default=False, nullable=False, server_default="false")
    email_opted_out_at       = Column(DateTime(timezone=True), nullable=True)
    whatsapp_opted_out       = Column(Boolean, default=False, nullable=False, server_default="false")
    whatsapp_opted_out_at    = Column(DateTime(timezone=True), nullable=True)


    # ── Admissions AI Agent — Reply-Gate & Conversation Tracking ──────────
    awaiting_response = Column(Boolean, default=False, nullable=False, server_default="false")


    # ── STATE-1: Expanded 14-state conversation lifecycle ─────────────────
    # States: NEW_LEAD | GREETING_SENT | QUALIFICATION | INTEREST |
    #         COURSE_SELECTION | FEE_DISCUSSION | OBJECTION_HANDLING |
    #         CONSULTATION | FOLLOW_UP | PAYMENT | ENROLLED | COMPLETED |
    #         INACTIVE | PAUSED | ACTIVE_CONVERSATION | WAITING_FOR_REPLY |
    #         HANDOFF_REQUESTED | HANDOFF_ACTIVE | NEW
    conversation_state = Column(String(64), default="NEW", server_default="NEW", nullable=False)
    funnel_stage = Column(String(64), default="DISCOVERY", server_default="DISCOVERY", nullable=True)
    dialogue_phase = Column(String(64), nullable=True)

    conversation_stage = Column(String(100), nullable=True)
    last_message_time = Column(DateTime(timezone=True), nullable=True)

    # ── CANONICAL-LEAD: Duplicate suppression & canonical pointer ─────────
    is_duplicate = Column(Boolean, default=False, server_default="false", nullable=False)
    canonical_lead_id = Column(Integer, nullable=True)

    # ── Avy Campaign Drip Sequence ────────────────────────────────────────
    campaign_day_sent = Column(Integer, default=0, nullable=False, server_default="0")
    campaign_started_at = Column(DateTime(timezone=True), nullable=True)

    # ── HANDOFF-1: Human handoff tracking ────────────────────────────────
    handoff_at = Column(DateTime(timezone=True), nullable=True)
    handoff_reason = Column(String(255), nullable=True)
    handoff_active = Column(Boolean, default=False, nullable=False, server_default="false")
    handoff_started_at = Column(DateTime(timezone=True), nullable=True)
    consultation_requested = Column(Boolean, default=False, nullable=False, server_default="false")
    conversation_started_notified_at = Column(DateTime(timezone=True), nullable=True)

    # ── MEM-5: Multi-level memory storage ────────────────────────────────
    # Stores: {
    #   "short_term": [...last 20 messages],
    #   "episodic": {"goals": ..., "interests": ..., "budget": ..., "schedule": ...},
    #   "semantic": {"frequent_topics": [...], "preferences": {...}},
    #   "crm": {"consultation_booked": bool, "payment_status": ..., "follow_up_count": int},
    #   "legacy_memory": {...}  # backward compat
    # }
    memory_v2 = Column(JSON, nullable=True)

    # ── Smart Lead Follow-Up & Proactive Engagement Tracking ─────────────
    greeting_sent_at                  = Column(DateTime(timezone=True), nullable=True)
    followup_1_sent_at                = Column(DateTime(timezone=True), nullable=True)
    followup_2_sent_at                = Column(DateTime(timezone=True), nullable=True)
    followup_3_sent_at                = Column(DateTime(timezone=True), nullable=True)
    followup_4_sent_at                = Column(DateTime(timezone=True), nullable=True)
    initial_followup_sequence_stopped = Column(Boolean, default=False, nullable=False, server_default="false")
    sequence_stop_reason              = Column(String(100), nullable=True)
    last_proactive_message_at         = Column(DateTime(timezone=True), nullable=True)
    memory_followup_sent_at           = Column(DateTime(timezone=True), nullable=True)
    memory_followup_count             = Column(Integer, default=0, nullable=False, server_default="0")
    marketing_opted_out               = Column(Boolean, default=False, nullable=False, server_default="false")
    marketing_opted_out_at            = Column(DateTime(timezone=True), nullable=True)

    # ── Post-Conversation Consultant Re-Engagement Tracking ──────────────
    conversation_stopped_at           = Column(DateTime(timezone=True), nullable=True)
    conversation_version              = Column(Integer, default=1, nullable=False, server_default="1")
    post_conversation_followup_stopped= Column(Boolean, default=False, nullable=False, server_default="false")
    post_conv_followup_15m_sent_at    = Column(DateTime(timezone=True), nullable=True)
    post_conv_followup_1h_sent_at     = Column(DateTime(timezone=True), nullable=True)

    # ── Meta Provider Restriction, Cooldown & Authoritative Delivery ────
    last_provider_failure_at          = Column(DateTime(timezone=True), nullable=True)
    next_retry_at                     = Column(DateTime(timezone=True), nullable=True)
    provider_retry_blocked            = Column(Boolean, default=False, nullable=False, server_default="false")
    greeting_delivered_at             = Column(DateTime(timezone=True), nullable=True)

    # ── Durable Sequential Onboarding Workflow State Machine ──────────────
    # States: CRM_RECEIVED -> INTERNAL_NOTIFICATION_PENDING -> INTERNAL_NOTIFICATION_SENT ->
    #         WELCOME_EMAIL_SCHEDULED -> WELCOME_EMAIL_SENT -> WELCOME_WHATSAPP_SCHEDULED ->
    #         WELCOME_WHATSAPP_SENT -> FOLLOWUP_ACTIVE -> COMPLETED
    workflow_stage                    = Column(String(64), default="CRM_RECEIVED", server_default="CRM_RECEIVED", nullable=False, index=True)
    workflow_stage_updated_at         = Column(DateTime(timezone=True), nullable=True)
    workflow_last_error               = Column(Text, nullable=True)
    workflow_next_retry_at            = Column(DateTime(timezone=True), nullable=True)
    workflow_attempts                 = Column(Integer, default=0, nullable=False, server_default="0")

    conversations = relationship("Conversation", back_populates="lead", cascade="all, delete-orphan")
    communications = relationship(
        "CommunicationEvent",
        back_populates="lead",
        cascade="all, delete-orphan",
        order_by="CommunicationEvent.created_at",
    )
    email_followups = relationship(
        "LeadEmailFollowup",
        back_populates="lead",
        cascade="all, delete-orphan",
        order_by="LeadEmailFollowup.stage",
    )


class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(Integer, primary_key=True, index=True)
    lead_id = Column(Integer, ForeignKey("leads.id"))
    message = Column(Text)
    response = Column(Text)
    direction = Column(String)  # incoming or outgoing
    whatsapp_message_id = Column(String(255), unique=True, index=True, nullable=True)
    prompt_version = Column(String(50), nullable=True)
    # TRACE-1: End-to-end request tracing
    request_id = Column(String(64), nullable=True)
    # Response quality scoring
    quality_score = Column(Float, nullable=True)
    hit_type = Column(String(30), nullable=True)  # FAQ_HIT | RAG | LLM | CACHE | FALLBACK
    timestamp = Column(DateTime(timezone=True), server_default=func.now(), index=True)

    lead = relationship("Lead", back_populates="conversations")


class Notification(Base):
    __tablename__ = "notifications"

    id = Column(Integer, primary_key=True, index=True)
    type = Column(String)
    title = Column(String)
    message = Column(Text)
    data = Column(JSON)
    sent_to_whatsapp = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class CommunicationEvent(Base):
    """
    Persisted record of every outbound communication sent for a lead.
    """
    __tablename__ = "communication_events"

    id              = Column(Integer, primary_key=True, index=True)
    lead_id         = Column(Integer, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True)
    channel         = Column(String(50),  nullable=False)
    message_type    = Column(String(50),  nullable=False)
    recipient       = Column(String(255), nullable=True)
    subject         = Column(String(500), nullable=True)
    message         = Column(Text,        nullable=True)
    delivery_status = Column(String(64),  nullable=False, default="sent", server_default="sent")
    email_status    = Column(String(64),  nullable=True)
    whatsapp_status = Column(String(64),  nullable=True)
    template_name   = Column(String(100), nullable=True)
    message_version = Column(String(255), nullable=True)
    queue_lane      = Column(String(50),  nullable=True)
    # QUEUE-3: Priority for outbound queue
    priority        = Column(Integer, default=3, nullable=False, server_default="3")
    retry_count     = Column(Integer, default=0, nullable=False, server_default="0")
    suppression_reason = Column(Text, nullable=True)
    wamid           = Column(String(255), nullable=True, index=True)
    failure_reason  = Column(Text, nullable=True)
    # ── Meta WhatsApp Cloud API Provider Delivery State & Error Capture ───
    provider_status = Column(String(64), nullable=True)  # accepted | held_for_quality_assessment | sent | delivered | read | failed
    provider_error_code = Column(Integer, nullable=True)
    provider_error_title = Column(String(255), nullable=True)
    provider_error_message = Column(Text, nullable=True)
    provider_error_details = Column(Text, nullable=True)
    provider_error_raw_sanitized = Column(JSON, nullable=True)
    provider_recipient_id = Column(String(50), nullable=True)
    provider_timestamp = Column(DateTime(timezone=True), nullable=True)
    failure_timestamp = Column(DateTime(timezone=True), nullable=True)
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    read_at = Column(DateTime(timezone=True), nullable=True)
    template_params = Column(JSON, nullable=True)
    scheduled_at    = Column(DateTime(timezone=True), nullable=True, index=True)
    sent_at         = Column(DateTime(timezone=True), nullable=True)
    created_at      = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)

    lead = relationship("Lead", back_populates="communications")

    @validates('message_type')
    def validate_message_type(self, key, value):
        if value is None or not str(value).strip() or str(value).strip().lower() == "none":
            raise ValueError("CommunicationEvent.message_type cannot be NULL or empty")
        return str(value).strip()

    __table_args__ = (
        UniqueConstraint('lead_id', 'channel', 'message_type', 'message_version', name='uq_lead_channel_msg_ver'),
    )


class TeleCRMSyncState(Base):
    """Single-row table tracking TeleCRM polling scheduler state."""
    __tablename__ = "telecrm_sync_state"

    id                      = Column(Integer, primary_key=True, default=1)
    last_synced_at          = Column(DateTime(timezone=True), nullable=True)
    last_successful_sync    = Column(DateTime(timezone=True), nullable=True)
    last_processed_lead_id  = Column(String(255), nullable=True)
    total_leads_fetched     = Column(Integer, default=0, nullable=False)
    total_new_leads_found   = Column(Integer, default=0, nullable=False)
    consecutive_errors      = Column(Integer, default=0, nullable=False)
    last_error              = Column(Text, nullable=True)
    token_hash              = Column(String(64), nullable=True)
    enterprise_hash         = Column(String(64), nullable=True)
    initial_sync_completed  = Column(Boolean, default=False, nullable=False, server_default="false")
    initial_sync_completed_at = Column(DateTime(timezone=True), nullable=True)
    bridge_recovery_epoch   = Column(DateTime(timezone=True), nullable=True)
    recovery_generation     = Column(Integer, default=0, nullable=False, server_default="0")
    lock_state              = Column(String(64), default="LIVE_MODE", server_default="LIVE_MODE", nullable=False)
    # Keyset pagination cursor for fresh-lead reconciliation.
    # Stores the last Lead.id processed in the previous reconciliation page.
    # 0 means "start from the beginning" (first page).
    # NULL is treated the same as 0.
    fresh_lead_reconcile_last_id = Column(Integer, default=0, nullable=True, server_default="0")
    updated_at              = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class MetaAccountState(Base):
    """Single-row table tracking Meta Cloud API account quality rating and messaging tier."""
    __tablename__ = "meta_account_state"

    id               = Column(Integer, primary_key=True, default=1)
    quality_rating   = Column(String(50), default="GREEN", server_default="GREEN", nullable=False)
    messaging_tier   = Column(String(50), default="TIER_250", server_default="TIER_250", nullable=False)
    updated_at       = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )



class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(500), unique=True, index=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class SentEmail(Base):
    __tablename__ = "sent_emails"

    id = Column(Integer, primary_key=True, index=True)
    lead_id = Column(Integer, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False)
    campaign_type = Column(String(100), nullable=False)
    template_version = Column(String(20), nullable=False)
    sent_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("uq_sent_email_idx", "lead_id", "campaign_type", "template_version", unique=True),
    )


class JobLock(Base):
    """
    DB-level distributed lock.
    FIX-14: Added expires_at for TTL-based auto-expiry to prevent stale lock leaks.
    """
    __tablename__ = "job_locks"

    id = Column(Integer, primary_key=True, index=True)
    lock_key = Column(String(255), unique=True, index=True, nullable=False)
    acquired_at = Column(DateTime(timezone=True), server_default=func.now())
    # TTL expiry: locks older than this timestamp are considered stale and can be re-acquired
    expires_at = Column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    """
    SEC-6: Audit logging for security and compliance.
    Tracks: prompt_injections, jailbreak_attempts, validation_failures,
            handoff_triggers, duplicate_suppression events.
    """
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    event_type = Column(String(100), nullable=False, index=True)  # PROMPT_INJECTION, JAILBREAK, HANDOFF, etc.
    lead_id = Column(Integer, ForeignKey("leads.id", ondelete="SET NULL"), nullable=True)
    phone = Column(String(20), nullable=True)
    request_id = Column(String(64), nullable=True, index=True)
    details = Column(JSON, nullable=True)
    severity = Column(String(20), default="info", nullable=False)  # info | warning | critical
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class EmailThread(Base):
    """
    Tracks email conversation threads per lead.

    One EmailThread per logical conversation — identified by the first
    Message-ID or normalised Subject.  All subsequent replies reference
    the same thread so replies stay in the same inbox thread.

    Threading strategy (RFC 2822 / RFC 5322):
      - In-Reply-To header  → preferred match
      - References header   → fallback match
      - Subject (normalised)→ last-resort match
    """
    __tablename__ = "email_threads"

    id               = Column(Integer, primary_key=True, index=True)
    lead_id          = Column(Integer, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True)

    # The canonical thread identifier (our own UUID so it never changes)
    thread_id        = Column(String(64), unique=True, index=True, nullable=False)

    # Original subject line (raw) and normalised (Re:/Fwd: stripped, lowercased)
    subject          = Column(String(500), nullable=True)
    subject_norm     = Column(String(500), nullable=True, index=True)

    # RFC headers from the first email in this thread
    first_message_id = Column(String(500), nullable=True)

    # Most recent message ID in the thread (used for In-Reply-To when we reply)
    last_message_id  = Column(String(500), nullable=True)

    # Space-separated list of all Message-IDs seen (for References header)
    references_chain = Column(Text, nullable=True)

    # Email address of the external party (lead's email)
    email_address    = Column(String(255), nullable=True, index=True)

    # Turn counter
    turn_count       = Column(Integer, default=0, nullable=False, server_default="0")

    created_at       = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at       = Column(DateTime(timezone=True), onupdate=func.now())

    lead = relationship("Lead", backref="email_threads")


class InboundEmailLog(Base):
    """
    Deduplication log for processed inbound emails.

    Before processing any inbound email, we check this table.
    If the Message-ID already exists we discard it (already handled).
    This prevents duplicate AI replies when IMAP delivers the same
    message multiple times (e.g. on reconnect or IMAP error).
    """
    __tablename__ = "inbound_email_log"

    id           = Column(Integer, primary_key=True, index=True)
    message_id   = Column(String(500), unique=True, index=True, nullable=False)
    email_hash   = Column(String(64), nullable=True, index=True)   # sha256 of from+subject+body
    lead_id      = Column(Integer, nullable=True)
    thread_id    = Column(String(64), nullable=True)
    status       = Column(String(30), default="processed", nullable=False)  # processed | failed | skipped
    error        = Column(Text, nullable=True)
    processed_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class DeadLetterQueue(Base):
    """
    QUEUE-3: Dead letter queue for permanently failed outbound messages.
    """
    __tablename__ = "dead_letter_queue"

    id = Column(Integer, primary_key=True, index=True)
    task_type = Column(String(50), nullable=False)
    payload = Column(JSON, nullable=False)
    error_message = Column(Text, nullable=True)
    attempts = Column(Integer, default=0, nullable=False)
    lead_id = Column(Integer, nullable=True)
    request_id = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    failed_at = Column(DateTime(timezone=True), server_default=func.now())


class LeadEmailFollowup(Base):
    """
    Tracks each stage of the 5-step Awareness email nurturing sequence per lead.

    Stages:
      0 — First Awareness       (Day 0, immediate)
      1 — AW Follow up 1        (Day 1)
      2 — AW Follow up 2        (Day 3)
      3 — AW Follow up 3        (Day 5)
      4 — AW Follow up 4 Final  (Day 9)

    Status values:
      pending            — waiting to be sent (scheduled_at not yet reached)
      sent               — email dispatched successfully
      skipped_replied    — lead replied before this stage; sequence stopped
      closed_no_response — Stage 4 sent with no reply; sequence ended permanently
      skipped_no_email   — lead has no email address; skip without error
    """
    __tablename__ = "lead_email_followups"

    id            = Column(Integer, primary_key=True, index=True)
    lead_id       = Column(
        Integer,
        ForeignKey("leads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    stage         = Column(Integer,      nullable=False)                     # 0–4
    template_name = Column(String(100),  nullable=False)                     # e.g. "First Awareness"
    scheduled_at  = Column(DateTime(timezone=True), nullable=False, index=True)  # when to send
    sent_at       = Column(DateTime(timezone=True), nullable=True)           # when actually sent
    replied       = Column(Boolean, default=False, nullable=False, server_default="false")
    replied_at    = Column(DateTime(timezone=True), nullable=True)
    status        = Column(
        String(64),
        nullable=False,
        default="pending",
        server_default="pending",
        index=True,
    )
    error_detail  = Column(Text, nullable=True)
    created_at    = Column(DateTime(timezone=True), server_default=func.now(), index=True)

    lead = relationship("Lead", back_populates="email_followups")

    __table_args__ = (
        # One row per lead per stage — prevents duplicate sequence rows
        Index("uq_lead_followup_stage", "lead_id", "stage", unique=True),
    )


class LangGraphCheckpointRecord(Base):
    __tablename__ = "langgraph_checkpoints"

    thread_id = Column(String(100), primary_key=True, index=True)
    checkpoint_ns = Column(String(100), primary_key=True, default="")
    checkpoint_id = Column(String(100), primary_key=True)
    parent_checkpoint_id = Column(String(100), nullable=True)
    checkpoint_data = Column(Text, nullable=False)
    metadata_data = Column(Text, nullable=False)
    
    # Checkpoint v2 Versioning
    graph_version = Column(String(20), nullable=True)
    prompt_version = Column(String(20), nullable=True)
    memory_version = Column(String(20), nullable=True)
    retriever_version = Column(String(20), nullable=True)
    knowledge_version = Column(String(20), nullable=True)
    planner_version = Column(String(20), nullable=True)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class LangGraphCheckpointWriteRecord(Base):
    __tablename__ = "langgraph_checkpoint_writes"

    thread_id = Column(String(100), primary_key=True, index=True)
    checkpoint_ns = Column(String(100), primary_key=True, default="")
    checkpoint_id = Column(String(100), primary_key=True)
    task_id = Column(String(100), primary_key=True)
    idx = Column(Integer, primary_key=True)
    channel = Column(String(100), nullable=False)
    value_data = Column(Text, nullable=False)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class AIEventLog(Base):
    __tablename__ = "ai_event_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_name = Column(String(100), nullable=False, index=True)
    lead_id = Column(Integer, nullable=True)
    phone = Column(String(20), nullable=True)
    request_id = Column(String(64), nullable=True, index=True)
    payload = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class AILearningRecord(Base):
    __tablename__ = "ai_learning_records"

    id = Column(Integer, primary_key=True, autoincrement=True)
    lead_id = Column(Integer, nullable=True)
    question = Column(Text, nullable=False)
    intent_path = Column(String(255), nullable=True)
    similarity_score = Column(Float, nullable=True)
    retrieved_chunks = Column(JSON, nullable=True)
    final_answer = Column(Text, nullable=True)
    human_correction = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class AIResponseFeedback(Base):
    __tablename__ = "ai_response_feedbacks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    lead_id = Column(Integer, nullable=True)
    request_id = Column(String(64), nullable=True)
    is_useful = Column(Boolean, nullable=True)
    candidate_continued = Column(Boolean, nullable=True)
    candidate_stopped = Column(Boolean, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class MessageLifecycle(Base):
    __tablename__ = "message_lifecycles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    message_id = Column(String(255), unique=True, index=True, nullable=False)
    phone = Column(String(50), nullable=True)
    request_id = Column(String(64), nullable=True, index=True)
    status = Column(String(64), nullable=False)  # RECEIVED | QUEUED | PROCESSING | RETRIEVAL | LLM | VALIDATION | FORMATTING | OUTBOUND | DELIVERED
    received_at = Column(DateTime(timezone=True), nullable=True)
    queued_at = Column(DateTime(timezone=True), nullable=True)
    processing_at = Column(DateTime(timezone=True), nullable=True)
    retrieval_at = Column(DateTime(timezone=True), nullable=True)
    llm_at = Column(DateTime(timezone=True), nullable=True)
    validation_at = Column(DateTime(timezone=True), nullable=True)
    formatting_at = Column(DateTime(timezone=True), nullable=True)
    outbound_at = Column(DateTime(timezone=True), nullable=True)
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    error = Column(Text, nullable=True)


class LeadCommunicationQueue(Base):
    """
    Durable FIFO queue for sequential lead outbound communication.
    Survives restarts and enforces rate limiting (e.g. 5 minutes between leads).

    Valid status values:
      PENDING            — waiting to be processed (time-gate: scheduled_at <= NOW())
      PROCESSING         — currently being sent by the worker
      COMPLETED          — all communications sent successfully
      FAILED             — permanently failed after max_attempts retries
      SKIPPED_HISTORICAL — historical lead; automated communication permanently suppressed
    """
    __tablename__ = "lead_communication_queue"

    id             = Column(Integer, primary_key=True, index=True)
    lead_id        = Column(Integer, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True, unique=True)
    correlation_id = Column(String(64), nullable=False, index=True)
    status         = Column(String(64), nullable=False, default="PENDING", server_default="PENDING", index=True)  # PENDING | PROCESSING | COMPLETED | FAILED | SKIPPED_HISTORICAL
    queue_position = Column(Integer, nullable=False, default=1, server_default="1")
    attempts       = Column(Integer, default=0, nullable=False, server_default="0")
    last_error     = Column(Text, nullable=True)
    scheduled_at   = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)
    # ── SCHED-1: Persistent next-eligible timestamp — the DB-level time gate
    # that replaces the in-memory asyncio.sleep() delay. Set by the worker
    # after completing one lead, pointing to when the NEXT lead may be sent.
    # Survives application restarts, bridge reconnects, and worker crashes.
    # NULL means "eligible immediately" (first item in queue).
    next_eligible_send_at = Column(DateTime(timezone=True), nullable=True, index=True)
    # ── TTL-1: Queue Expiry Timestamp (24 hours after creation by default)
    # Items sitting past their TTL (e.g. prolonged bridge outage) expire safely
    # with status='EXPIRED' instead of sending stale greetings days later.
    expires_at     = Column(DateTime(timezone=True), nullable=True, index=True)
    priority       = Column(Integer, default=1, server_default="1", nullable=False, index=True)  # 1 = Fresh Lead (Highest), 2 = Recovery Task (Lowest)
    task_category  = Column(String(30), default="ONBOARDING", server_default="ONBOARDING", nullable=False)
    transport      = Column(String(20), default="cloud_api", server_default="cloud_api", nullable=False)
    greeting_state = Column(String(64), nullable=True)
    started_at     = Column(DateTime(timezone=True), nullable=True)
    completed_at   = Column(DateTime(timezone=True), nullable=True)
    created_at     = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at     = Column(DateTime(timezone=True), onupdate=func.now())

    lead = relationship("Lead", backref="comm_queue_entry")


class EmailPacingQueue(Base):
    """
    Dedicated Durable Queue for Welcome Email Pacing.
    Guarantees 3-minute inter-email spacing for fresh leads.
    Completely isolated from WhatsApp & general communication queue.

    Valid status values:
      QUEUED             — task created, waiting for schedule calculation
      SCHEDULED          — scheduled for send at scheduled_send_at
      PROCESSING         — actively being dispatched by email worker
      COMPLETED          — welcome email sent & confirmed via SMTP
      FAILED             — transient failure or error
      DEAD_LETTER        — permanently failed after max retries
      SKIPPED_HISTORICAL — historical lead; automated email permanently suppressed
      SKIPPED_OPT_OUT — opted-out lead; automated email permanently suppressed
    """
    __tablename__ = "email_pacing_queue"

    id                = Column(Integer, primary_key=True, index=True)
    lead_id           = Column(Integer, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True, unique=True)
    correlation_id    = Column(String(64), nullable=False, index=True)
    status            = Column(String(64), nullable=False, default="QUEUED", server_default="QUEUED", index=True)
    scheduled_send_at = Column(DateTime(timezone=True), nullable=False, index=True)
    attempts          = Column(Integer, default=0, nullable=False, server_default="0")
    last_error        = Column(Text, nullable=True)
    worker_id         = Column(String(100), nullable=True)
    locked_until      = Column(DateTime(timezone=True), nullable=True)
    sent_at           = Column(DateTime(timezone=True), nullable=True)
    created_at        = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at        = Column(DateTime(timezone=True), onupdate=func.now())

    lead = relationship("Lead", backref="email_pacing_entry")


class WhatsAppPacingState(Base):
    """
    Single-row table tracking global WhatsApp channel pacing state across backend instances and restarts.
    """
    __tablename__ = "whatsapp_pacing_state"

    id = Column(Integer, primary_key=True, default=1)
    last_send_at = Column(DateTime(timezone=True), nullable=True)        # Global last send timestamp of ANY WA msg
    last_relink_at = Column(DateTime(timezone=True), nullable=True)      # Timestamp of last fresh QR scan
    hourly_send_count = Column(Integer, default=0, nullable=False, server_default="0")   # Sends in current 1-hour window
    hour_window_start = Column(DateTime(timezone=True), nullable=True)   # Start of 1-hour window
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class LeadGroupNotificationQueue(Base):
    """
    Queue table for 5-minute paced WhatsApp group notifications to "Crm Testing" group.

    Status states:
      PENDING — queued for group notification dispatch
      SENT    — group notification sent successfully
      FAILED  — failed after max retry attempts (e.g. 3)
    """
    __tablename__ = "lead_group_notification_queue"

    id              = Column(Integer, primary_key=True, index=True)
    lead_id         = Column(Integer, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True)
    crm_lead_id     = Column(String, nullable=True, index=True)
    correlation_id  = Column(String(64), nullable=True, index=True)
    fresh_lead_only = Column(Boolean, default=True, nullable=False, server_default="true")
    transport       = Column(String(20), default="baileys", server_default="baileys", nullable=False)
    payload         = Column(JSON, nullable=True)
    status          = Column(String(64), nullable=False, default="PENDING", server_default="PENDING", index=True)
    attempts        = Column(Integer, default=0, nullable=False, server_default="0")
    sent_at         = Column(DateTime(timezone=True), nullable=True, index=True)
    error           = Column(Text, nullable=True)
    created_at      = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at      = Column(DateTime(timezone=True), onupdate=func.now())

    lead = relationship("Lead", backref="group_notifications")


class InboundFinalAnswerEvent(Base):
    """
    Idempotency record guaranteeing exactly ONE final customer-facing AI reply
    is dispatched per unique inbound WhatsApp message ID (inbound_wamid).
    """
    __tablename__ = "inbound_final_answer_events"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, nullable=True)
    inbound_wamid = Column(String(128), nullable=False, index=True)
    answer_version = Column(Integer, default=1, nullable=False, server_default="1")
    answer_status = Column(String(64), default="FINALIZED", server_default="FINALIZED", nullable=False)
    outbound_event_id = Column(String(128), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)

    __table_args__ = (
        UniqueConstraint("inbound_wamid", "answer_version", name="uq_inbound_final_answer"),
    )


class LeadFollowupSchedule(Base):
    """
    Durable, idempotent follow-up schedule for each lead.
    Tracks all candidate follow-up sequences across worker/system restarts.

    followup_type values:
      INITIAL_5M    — 5m no-reply follow-up
      INITIAL_30M   — first no-reply follow-up (30m from successful greeting)
      INITIAL_1H    — second no-reply follow-up (1h from successful greeting)
      INITIAL_6H    — third and final no-reply follow-up (6h from successful greeting)
      POST_CONVERSATION_15M — first consultant-oriented re-engagement (15m from conversation stopped)
      POST_CONVERSATION_1H  — second consultant-oriented re-engagement (1h from conversation stopped)
      MEMORY        — context-aware follow-up after conversation inactivity
      STATUS        — status-driven follow-up

    status values:
      PENDING       — scheduled, waiting for eligibility time
      PROCESSING    — claimed by worker, currently undergoing dispatch check
      SENT          — dispatched successfully to outbound queue
      FAILED        — transient failure during processing (retryable)
      CANCELLED     — cancelled due to candidate reply, opt-out, handoff
      SKIPPED       — skipped at dispatch time (opted out, won/lost, in conversation)
      DEFERRED      — deferred to next business hours window
      DEAD_LETTER   — permanently failed after max retries
    """
    __tablename__ = "lead_followup_schedule"

    id              = Column(Integer, primary_key=True, index=True)
    lead_id         = Column(Integer, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True)
    followup_type   = Column(String(50), nullable=False, index=True)
    scheduled_at    = Column(DateTime(timezone=True), nullable=False, index=True)
    status          = Column(String(64), nullable=False, default="PENDING", server_default="PENDING", index=True)
    idempotency_key = Column(String(255), unique=True, nullable=False, index=True)
    template_key    = Column(String(100), nullable=True)
    sent_at         = Column(DateTime(timezone=True), nullable=True)
    intended_at     = Column(DateTime(timezone=True), nullable=True)
    deferred_at     = Column(DateTime(timezone=True), nullable=True)
    next_eligible_check_at = Column(DateTime(timezone=True), nullable=True, index=True)
    defer_reason    = Column(Text, nullable=True)
    cycle           = Column(Integer, default=1, nullable=False, server_default="1")
    cancel_reason   = Column(Text, nullable=True)
    attempt_count   = Column(Integer, default=0, nullable=False, server_default="0")
    last_error      = Column(Text, nullable=True)
    last_attempt_at = Column(DateTime(timezone=True), nullable=True)
    locked_until    = Column(DateTime(timezone=True), nullable=True)
    worker_id       = Column(String(100), nullable=True)
    created_at      = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at      = Column(DateTime(timezone=True), onupdate=func.now())

    lead = relationship("Lead", backref="followup_schedules")


class LeadConsentRecord(Base):
    """
    Explicit per-lead, per-channel marketing consent record with provenance.
    Absence of an opt-out is NEVER treated as affirmative consent; records here
    must originate from documented consent sources and timestamps.
    """
    __tablename__ = "lead_consent_records"

    id                 = Column(Integer, primary_key=True, index=True)
    lead_id            = Column(Integer, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True)
    channel            = Column(String(30), nullable=False, index=True)  # email | whatsapp
    consent_granted    = Column(Boolean, nullable=False, default=False, server_default="false")
    consent_source     = Column(String(255), nullable=False)
    consent_timestamp  = Column(DateTime(timezone=True), nullable=False)
    selection          = Column(String(128), nullable=True)
    permission_text    = Column(Text, nullable=True)
    permission_scope   = Column(String(128), nullable=True)
    evidence_reference = Column(String(500), nullable=True)
    recorded_by        = Column(String(128), nullable=True)
    revoked_at         = Column(DateTime(timezone=True), nullable=True)
    created_at         = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at         = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    lead = relationship("Lead", backref="consent_records")

    __table_args__ = (
        UniqueConstraint("lead_id", "channel", name="uq_lead_consent_channel"),
    )


class ConsentCaptureToken(Base):
    """
    Unique, cryptographically signed, expiring self-service consent capture link token.
    Stores only SHA-256 hashes (never raw link/revocation tokens) and protects against
    forged requests, expired links, and duplicate form submissions.
    """
    __tablename__ = "consent_capture_tokens"

    id                         = Column(Integer, primary_key=True, index=True)
    lead_id                    = Column(Integer, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash                 = Column(String(64), unique=True, nullable=False, index=True)
    revocation_token_hash      = Column(String(64), unique=True, nullable=True, index=True)
    purpose_version            = Column(String(64), nullable=False, default="aa_comm_consent_v1")
    expires_at                 = Column(DateTime(timezone=True), nullable=False, index=True)
    consumed_at                = Column(DateTime(timezone=True), nullable=True)
    revoked_at                 = Column(DateTime(timezone=True), nullable=True)
    submission_id              = Column(String(64), nullable=True)
    submitted_email_consent    = Column(Boolean, nullable=True)
    submitted_whatsapp_consent = Column(Boolean, nullable=True)
    submitted_ip_hash          = Column(String(64), nullable=True)
    user_agent                 = Column(String(255), nullable=True)
    created_at                 = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at                 = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    lead = relationship("Lead", backref="consent_capture_tokens")


class HistoricalCampaignRun(Base):
    """
    Persistent control state for dedicated historical TeleCRM campaigns.
    Survives container, backend, and EC2 restarts.
    """
    __tablename__ = "historical_campaign_runs"

    id              = Column(Integer, primary_key=True, index=True)
    campaign_id     = Column(String(128), unique=True, nullable=False, index=True)
    status          = Column(String(64), nullable=False, default="PAUSED", server_default="PAUSED", index=True)  # PAUSED | RUNNING | COMPLETED | CANCELLED
    window_start_utc = Column(DateTime(timezone=True), nullable=False)
    window_end_utc   = Column(DateTime(timezone=True), nullable=False)
    started_at      = Column(DateTime(timezone=True), nullable=True)
    paused_at       = Column(DateTime(timezone=True), nullable=True)
    resumed_at      = Column(DateTime(timezone=True), nullable=True)
    cancelled_at    = Column(DateTime(timezone=True), nullable=True)
    completed_at    = Column(DateTime(timezone=True), nullable=True)
    started_by      = Column(String(128), nullable=True)
    last_error      = Column(Text, nullable=True)
    config_snapshot = Column(JSON, nullable=True)
    created_at      = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at      = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class HistoricalCampaignChannelPacing(Base):
    """
    Persistent per-channel pacing clock for the historical TeleCRM campaign.
    Each channel (crm_group, email, whatsapp) advances independently across restarts.
    """
    __tablename__ = "historical_campaign_channel_pacing"

    id                   = Column(Integer, primary_key=True, index=True)
    campaign_id          = Column(String(128), nullable=False, index=True)
    channel              = Column(String(30), nullable=False)  # crm_group | email | whatsapp
    last_success_sent_at = Column(DateTime(timezone=True), nullable=True)
    next_eligible_send_at = Column(DateTime(timezone=True), nullable=True, index=True)
    total_sent           = Column(Integer, nullable=False, default=0, server_default="0")
    updated_at           = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("campaign_id", "channel", name="uq_hist_campaign_pacing_channel"),
    )


class HistoricalCampaignEvent(Base):
    """
    Auditable, idempotent per-lead per-channel execution state for the
    historical TeleCRM outreach campaign.
    """
    __tablename__ = "historical_campaign_events"

    id                       = Column(Integer, primary_key=True, index=True)
    campaign_id              = Column(String(128), nullable=False, index=True)
    lead_id                  = Column(Integer, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True)
    crm_lead_id              = Column(String(255), nullable=True, index=True)
    channel                  = Column(String(30), nullable=False, index=True)  # crm_group | email | whatsapp
    message_type             = Column(String(50), nullable=False)
    template_name            = Column(String(100), nullable=True)
    message_version          = Column(String(64), nullable=False)
    idempotency_key          = Column(String(255), unique=True, nullable=False, index=True)
    recipient_masked         = Column(String(255), nullable=True)
    recipient_hash           = Column(String(64), nullable=True)
    status                   = Column(String(64), nullable=False, default="PENDING", server_default="PENDING", index=True)
    attempt_number           = Column(Integer, nullable=False, default=0, server_default="0")
    max_attempts             = Column(Integer, nullable=False, default=3, server_default="3")
    provider_message_id      = Column(String(255), nullable=True, index=True)
    provider_response_status = Column(String(100), nullable=True)
    error_reason             = Column(Text, nullable=True)
    suppression_reason       = Column(Text, nullable=True)
    consent_status           = Column(String(64), nullable=True)
    consent_evidence_ref     = Column(String(500), nullable=True)
    communication_event_id   = Column(Integer, ForeignKey("communication_events.id", ondelete="SET NULL"), nullable=True, index=True)
    worker_id                = Column(String(100), nullable=True)
    locked_until             = Column(DateTime(timezone=True), nullable=True, index=True)
    next_retry_at            = Column(DateTime(timezone=True), nullable=True, index=True)
    created_at               = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    attempt_at               = Column(DateTime(timezone=True), nullable=True)
    sent_at                  = Column(DateTime(timezone=True), nullable=True, index=True)
    delivered_at             = Column(DateTime(timezone=True), nullable=True)
    updated_at               = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    lead = relationship("Lead", backref="historical_campaign_events")

    __table_args__ = (
        UniqueConstraint("campaign_id", "lead_id", "channel", "message_version", name="uq_hist_campaign_lead_channel_ver"),
    )
