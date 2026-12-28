from pydantic import BaseModel
from datetime import datetime
from typing import Optional, Dict, Any, List

class LeadBase(BaseModel):
    lead_id: str
    name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    status: Optional[str] = None
    source: Optional[str] = None
    source_normalized: Optional[str] = None
    fb_campaign_id: Optional[str] = None
    fb_ad_id: Optional[str] = None
    fb_form_id: Optional[str] = None
    source_timestamp: Optional[datetime] = None
    permission_evidence: Optional[Dict[str, Any]] = None
    data: Optional[Dict[str, Any]] = None

class ChannelPermissionInput(BaseModel):
    """
    Explicit, auditable channel-specific permission capture payload.
    All required fields must be genuinely supplied — never inferred or fabricated.
    """
    selection: Optional[Any] = None             # Actual selection (e.g. True/"Yes, I agree"/False/"No")
    permission_text: Optional[str] = None       # Exact permission wording shown/confirmed
    source: Optional[str] = None                # Genuine capture source (e.g. manual_signed_form, web_consent_portal)
    timestamp: Optional[str] = None             # ISO-8601 UTC/tz-aware timestamp of permission
    scope: Optional[str] = None                 # e.g. marketing_email | marketing_whatsapp
    evidence_ref: Optional[str] = None          # Reference ID/URL/artifact proving permission
    evidence_notes: Optional[str] = None        # Optional factual operator notes supporting the evidence
    recorded_by: Optional[str] = None           # Operator/system recording the evidence
    revoked_at: Optional[str] = None            # Optional ISO-8601 revocation timestamp


class LeadPermissionUpdate(BaseModel):
    """Explicit per-channel permission update request (never infers or grants missing channels)."""
    email_permission: Optional[ChannelPermissionInput] = None
    whatsapp_permission: Optional[ChannelPermissionInput] = None
    auto_schedule: bool = True


class LeadEligibilityReevaluateRequest(BaseModel):
    """Explicit, auditable eligibility reevaluation request (never sends or queues messages)."""
    requested_by: Optional[str] = None
    reason: Optional[str] = None


class LeadCreate(LeadBase):
    email_permission: Optional[ChannelPermissionInput] = None
    whatsapp_permission: Optional[ChannelPermissionInput] = None


class LeadResponse(LeadBase):
    id: int
    created_at: datetime
    updated_at: Optional[datetime] = None
    first_seen_at: Optional[datetime] = None
    last_seen_at: Optional[datetime] = None
    welcome_email_sent: bool = False
    welcome_whatsapp_sent: bool = False
    notification_sent: bool = False
    historical_import: bool = False
    opted_out: bool = False
    marketing_opted_out: bool = False
    email_opted_out: bool = False
    whatsapp_opted_out: bool = False
    # Admissions AI Agent — reply-gate state
    awaiting_response: bool = False
    conversation_state: str = "NEW"
    conversation_stage: Optional[str] = None

    # Status Sync & Automation Tracking
    status_updated_at: Optional[datetime] = None
    status_source: Optional[str] = "telecrm"
    last_synced_at: Optional[datetime] = None
    status_version: int = 0
    last_status_email_sent: Optional[str] = None
    last_status_email_sent_at: Optional[datetime] = None
    telecrm_push_pending: bool = False
    telecrm_push_error: Optional[str] = None
    email_status: Optional[str] = None
    whatsapp_status: Optional[str] = None
    workflow_stage: Optional[str] = "CRM_RECEIVED"
    workflow_stage_updated_at: Optional[datetime] = None
    workflow_last_error: Optional[str] = None
    workflow_next_retry_at: Optional[datetime] = None
    workflow_attempts: int = 0
    outreach_status: Optional[Dict[str, Any]] = None

    class Config:
        from_attributes = True

class LeadStatusUpdate(BaseModel):
    status: str
    reason: Optional[str] = None

class StatusSyncResponse(BaseModel):
    lead_id: int
    external_lead_id: Optional[str] = None
    old_status: Optional[str] = None
    new_status: str
    status_source: str
    telecrm_synced: bool
    email_triggered: bool
    timeline_updated: bool
    status_updated_at: datetime

class ConversationBase(BaseModel):
    lead_id: int
    message: str
    response: Optional[str] = None
    direction: str
    whatsapp_message_id: Optional[str] = None
    prompt_version: Optional[str] = None

class ConversationCreate(ConversationBase):
    pass

class ConversationResponse(ConversationBase):
    id: int
    timestamp: datetime

    class Config:
        from_attributes = True

class NotificationBase(BaseModel):
    type: str
    title: str
    message: str
    data: Optional[Dict[str, Any]] = None

class NotificationResponse(NotificationBase):
    id: int
    sent_to_whatsapp: bool
    created_at: datetime

    class Config:
        from_attributes = True

class WhatsAppMessage(BaseModel):
    to: str
    message: str
    group_name: Optional[str] = None

class AIResponse(BaseModel):
    response: str
    sentiment: Optional[str] = None
    consultation_requested: Optional[bool] = False


# ── Canonical Greeting Dispatch Payload ────────────────────────────────────

from dataclasses import dataclass, field

@dataclass
class GreetingDispatchPayload:
    """
    Canonical resolved payload for fresh lead Meta WhatsApp greeting.
    Single source of truth passed across scheduler, queue, outbound worker, and whatsapp_client.
    """
    lead_id: int
    recipient: str
    template_name: str
    template_params: List[str]
    language: str
    correlation_id: str
    event_id: Optional[int] = None


@dataclass
class CampaignDispatchPayload:
    """
    Canonical resolved payload for scheduled WhatsApp drip campaign messages.
    Conforms to Section 36 requirement:
    campaign_id, lead_id, recipient, stage, template_name, language, template_params,
    event_id, correlation_id, idempotency_key.
    """
    campaign_id: str
    lead_id: int
    recipient: str
    stage: str
    template_name: str
    language: str
    template_params: List[str]
    event_id: Optional[int] = None
    correlation_id: Optional[str] = None
    idempotency_key: Optional[str] = None



# ── Communication Events ───────────────────────────────────────────────────

class CommunicationEventCreate(BaseModel):
    """
    Schema for creating a new outbound communication record.
    One record per: welcome WhatsApp, welcome email, CRM group notification.
    """
    lead_id: int
    channel: str                           # 'whatsapp' | 'email' | 'crm_group'
    message_type: str                      # 'WELCOME_WHATSAPP' | 'WELCOME_EMAIL' | 'CRM_NOTIFICATION'
    recipient: Optional[str] = None        # phone / email / group name
    subject: Optional[str] = None          # email subject
    message: Optional[str] = None          # message body
    delivery_status: str = "sent"          # 'sent' | 'failed' | 'skipped'
    # ── Template tracking (Phase 5) ──────────────────────────────────────────
    template_name: Optional[str] = None    # e.g. 'welcome_v2', 'whatsapp_greeting_v2'
    template_params: Optional[Any] = None
    message_version: Optional[str] = None  # e.g. '2.0'
    queue_lane: Optional[str] = None       # 'CUSTOMER_WHATSAPP_META' | 'CRM_INTERNAL_BAILEYS' | 'EMAIL'
    priority: Optional[int] = 3
    wamid: Optional[str] = None
    provider_status: Optional[str] = None
    failure_reason: Optional[str] = None
    scheduled_at: Optional[datetime] = None

class CommunicationEventResponse(CommunicationEventCreate):
    id: int
    created_at: datetime
    sent_at: Optional[datetime] = None
    provider_status: Optional[str] = None
    provider_error_code: Optional[int] = None
    provider_error_title: Optional[str] = None
    provider_error_message: Optional[str] = None
    provider_error_details: Optional[str] = None
    failure_timestamp: Optional[datetime] = None
    delivered_at: Optional[datetime] = None
    read_at: Optional[datetime] = None
    scheduled_at: Optional[datetime] = None
    template_params: Optional[Any] = None

    class Config:
        from_attributes = True


# ── Timeline Item (unified view) ────────────────────────────────────────────

class TimelineItem(BaseModel):
    """
    A single item in the lead's communication timeline.
    Merges CommunicationEvents and Conversations into one chronological list.
    """
    id: int
    item_type: str           # 'WELCOME_WHATSAPP' | 'WELCOME_EMAIL' | 'CRM_NOTIFICATION'
                             # | 'INBOUND_WHATSAPP' | 'AI_RESPONSE' | 'OUTBOUND_WHATSAPP'
    channel: str             # 'whatsapp' | 'email' | 'crm_group'
    direction: str           # 'outbound' | 'inbound'
    timestamp: datetime
    message: Optional[str] = None
    subject: Optional[str] = None
    recipient: Optional[str] = None
    sender: Optional[str] = None
    delivery_status: Optional[str] = None
    provider_status: Optional[str] = None
    provider_error_code: Optional[int] = None
    provider_error_title: Optional[str] = None
    provider_error_message: Optional[str] = None
    provider_error_details: Optional[str] = None
    failure_timestamp: Optional[datetime] = None
    delivered_at: Optional[datetime] = None
    read_at: Optional[datetime] = None
    template_name: Optional[str] = None
    template_params: Optional[Any] = None
    wamid: Optional[str] = None
    failure_reason: Optional[str] = None
    suppression_reason: Optional[str] = None
    queue_state: Optional[str] = None
    scheduled_at: Optional[datetime] = None
    retry_count: Optional[int] = 0
    retryable: Optional[bool] = None
    sent_at: Optional[datetime] = None
    intended_at: Optional[datetime] = None
    next_eligible_check_at: Optional[datetime] = None
    defer_reason: Optional[str] = None
    source_table: str        # 'communication_events' | 'conversations' | 'lead_followup_schedule'


# ── TeleCRM Sync Status ────────────────────────────────────────────────────

class TeleCRMSyncStatus(BaseModel):
    """Response schema for GET /telecrm/status endpoint."""
    scheduler_running: bool
    polling_enabled: bool = False
    polling_status: str = "DISABLED_BY_CONFIG"
    status_message: Optional[str] = None
    last_sync_time: Optional[str] = None
    last_successful_sync: Optional[str] = None
    total_leads_fetched: int = 0
    new_leads_found: int = 0
    last_processed_lead: Optional[str] = None
    sync_errors: List[Dict[str, Any]] = []
    consecutive_errors: int = 0
    sync_interval_seconds: int


# ── Awareness Email Follow-up Sequence ─────────────────────────────────────

class LeadEmailFollowupResponse(BaseModel):
    """Single stage row from lead_email_followups."""
    id: int
    lead_id: int
    stage: int
    template_name: str
    scheduled_at: datetime
    sent_at: Optional[datetime] = None
    replied: bool = False
    replied_at: Optional[datetime] = None
    status: str
    created_at: datetime

    class Config:
        from_attributes = True


class AwarenessStatusRow(BaseModel):
    """
    Admin dashboard row — one entry per lead showing awareness sequence summary.
    Returned by GET /awareness/status.
    """
    lead_id: int
    lead_name: Optional[str] = None
    lead_email: Optional[str] = None
    lead_status: Optional[str] = None

    # Sequence summary
    current_stage: int                       # highest stage that is 'sent' (-1 if none sent)
    last_sent_template: Optional[str] = None # template_name of the most recent sent stage
    last_sent_at: Optional[datetime] = None
    replied: bool = False
    replied_at: Optional[datetime] = None
    next_scheduled_template: Optional[str] = None
    next_scheduled_at: Optional[datetime] = None
    sequence_status: str                     # 'active' | 'replied' | 'closed_no_response' | 'pending'

    # All stages for drill-down
    stages: List[LeadEmailFollowupResponse] = []

    class Config:
        from_attributes = True


# ── Real-Time Dashboard & Analytics Schemas ─────────────────────────────────

class StatusCountItem(BaseModel):
    name: str
    value: int
    percentage: float = 0.0


class DailyVelocityItem(BaseModel):
    date: str
    leads: int = 0
    messages: int = 0


class ChannelOutreachStats(BaseModel):
    welcome_email_sent: int = 0
    welcome_whatsapp_sent: int = 0
    crm_notification_sent: int = 0


class LeadStatsResponse(BaseModel):
    total_leads: int = 0
    new_leads: int = 0
    contacted_leads: int = 0
    qualified_leads: int = 0
    converted_leads: int = 0
    status_distribution: List[StatusCountItem] = []
    chart_data_7d: List[DailyVelocityItem] = []
    chart_data_14d: List[DailyVelocityItem] = []
    chart_data_30d: List[DailyVelocityItem] = []
    outreach_stats: ChannelOutreachStats = ChannelOutreachStats()
    recent_leads: List[LeadResponse] = []
    last_updated: datetime


