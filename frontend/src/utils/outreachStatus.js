const SUPPRESSED_STATUSES = new Set([
  'SUPPRESSED',
  'OPTED_OUT',
  'SKIPPED',
  'SKIPPED_OPT_OUT',
  'SKIPPED_HISTORICAL',
  'CANCELLED',
]);

const FAILED_STATUSES = new Set([
  'FAILED',
  'DEAD_LETTER',
  'UNCERTAIN_TIMEOUT',
  'QUEUE_ENQUEUE_FAILED',
]);

const SENT_STATUSES = new Set(['SENT', 'ACCEPTED', 'COMPLETED']);

const QUEUED_STATUSES = new Set(['QUEUED', 'SCHEDULED']);

const NON_TERMINAL_EMPTY_STATUSES = new Set(['', 'NOT_CREATED', 'NOT_SENT', 'PENDING']);

const CONSENT_SUPPRESSED_STATES = new Set([
  'DENIED',
  'REVOKED',
  'OPTED_OUT',
  'UNAVAILABLE_PENDING_REVIEW',
  'CONFLICTING',
  'AMBIGUOUS',
  'INVALID_LEAD',
]);

const HUMAN_REASON_MAP = {
  consent_evidence_unavailable_pending_review:
    'Campaign WhatsApp opt-in was not included in the TeleCRM payload. Enable opt-in field capture at the campaign source to dispatch automatically.',
  missing_consent_source:
    'Opt-in flag present without a valid campaign/form source identifier.',
  missing_consent_timestamp:
    'Opt-in flag present without a valid submission timestamp.',
  channel_consent_denied:
    'Recipient explicitly declined outreach on this channel.',
  consent_revoked_or_denied:
    'Permission was revoked or denied on this channel.',
  global_opt_out:
    'Recipient opted out of all automated messages.',
  marketing_opt_out:
    'Recipient opted out of marketing communications.',
  email_unsubscribed:
    'Recipient unsubscribed from emails.',
  whatsapp_opted_out:
    'Recipient opted out of WhatsApp messages.',
  historical_import:
    'Historical CRM import — automated outreach is permanently disabled.',
};

export function formatActionableReason(reason) {
  if (!reason) return null;
  const key = String(reason).trim().toLowerCase();
  if (HUMAN_REASON_MAP[key]) return HUMAN_REASON_MAP[key];
  if (key.startsWith('invalid_phone')) {
    return `Phone number failed validation (${reason}). Fix the phone number to enable WhatsApp.`;
  }
  if (key.includes('missing_or_invalid_email') || key.includes('invalid email')) {
    return 'Email address is missing or invalid.';
  }
  return reason;
}

/**
 * Resolve an authoritative UI display status for welcome_email / welcome_whatsapp / crm_notification.
 * Guarantees that:
 *  - Suppressed, opted-out, revoked, or consent-blocked channels NEVER render as merely "Pending".
 *  - Queued / Scheduled / Retry Queued / Processing are distinct from Pending.
 *  - Email SMTP acceptance ("SMTP Accepted") and WhatsApp acceptance ("Meta Accepted" / "Sent")
 *    are distinct from "Delivered" and "Read".
 *  - Awaiting delivery confirmation is explicitly exposed when accepted but not yet delivered.
 *  - Provider failures and uncertain timeouts render as "Failed" / "Dead Letter".
 */
export function resolveChannelDisplayStatus(channel, statusInfo, options = {}) {
  const {
    fallbackSent = false,
    fallbackStatus = null,
    consentInfo = null,
    lead = null,
  } = options;

  const normChannel = String(channel || '').toLowerCase();
  const isEmail = normChannel === 'email' || normChannel === 'welcome_email';
  const isWa = normChannel === 'whatsapp' || normChannel === 'welcome_whatsapp';

  let raw = '';
  if (statusInfo?.status) {
    raw = String(statusInfo.status).toUpperCase();
  } else if (fallbackSent) {
    raw = 'SENT';
  } else if (fallbackStatus) {
    raw = String(fallbackStatus).toUpperCase();
  } else {
    raw = 'NOT_SENT';
  }

  // Hard guard: never let fallbackSent override an explicit failure or non-sent statusInfo
  if (statusInfo && !statusInfo.sent) {
    if (FAILED_STATUSES.has(raw) || SUPPRESSED_STATUSES.has(raw)) {
      // keep explicit terminal status
    } else if (!raw) {
      raw = 'NOT_SENT';
    }
  }

  const queueState = statusInfo?.queue_state ? String(statusInfo.queue_state).toUpperCase() : null;
  let reason = statusInfo?.suppression_reason || statusInfo?.failure_reason || null;

  // Opt-out / consent suppression safety net when outreach status row is absent or empty
  if (NON_TERMINAL_EMPTY_STATUSES.has(raw)) {
    if (lead?.opted_out) {
      raw = 'OPTED_OUT';
      reason = reason || 'global_opt_out';
    } else if (lead?.marketing_opted_out) {
      raw = 'OPTED_OUT';
      reason = reason || 'marketing_opt_out';
    } else if (isEmail && lead?.email_opted_out) {
      raw = 'OPTED_OUT';
      reason = reason || 'email_unsubscribed';
    } else if (isWa && lead?.whatsapp_opted_out) {
      raw = 'OPTED_OUT';
      reason = reason || 'whatsapp_opted_out';
    } else if (lead?.historical_import) {
      raw = 'SKIPPED_HISTORICAL';
      reason = reason || 'historical_import';
    } else if (consentInfo && consentInfo.granted === false) {
      const cState = String(consentInfo.status || consentInfo.policy_status || '').toUpperCase();
      if (isEmail && consentInfo.enquiry_response_eligible) {
        // One-time requested enquiry response email is eligible independently of marketing consent
      } else if (CONSENT_SUPPRESSED_STATES.has(cState)) {
        raw = cState === 'OPTED_OUT' ? 'OPTED_OUT' : 'SUPPRESSED';
        reason = reason || consentInfo.reason || cState.toLowerCase();
      }
    }
  }

  const isStaleQueued = ['QUEUED', 'PROCESSING'].includes(raw) && queueState === 'STALE_QUEUED';
  let label = 'Pending';
  let category = 'pending';

  let awaitingDeliveryConfirmation = false;
  if (isStaleQueued) {
    label = 'Stale (Not in Queue)';
    category = 'warning';
  } else if (raw === 'READ') {
    label = 'Read';
    category = 'read';
  } else if (raw === 'DELIVERED' || (statusInfo?.delivered_at && (SENT_STATUSES.has(raw) || raw === 'DELIVERED'))) {
    label = 'Delivered';
    category = 'delivered';
  } else if (SENT_STATUSES.has(raw)) {
    const provStatus = String(statusInfo?.provider_status || '').toLowerCase();
    const hasMetaId = Boolean(statusInfo?.wamid || statusInfo?.meta_message_id);
    if (isEmail) {
      label = 'SMTP Accepted';
      awaitingDeliveryConfirmation = true;
    } else if (isWa && (provStatus === 'accepted' || hasMetaId)) {
      label = 'Meta Accepted';
      awaitingDeliveryConfirmation = true;
    } else {
      label = 'Sent';
    }
    category = 'sent';
  } else if (raw === 'PROCESSING' || queueState === 'PROCESSING_ACTIVE') {
    label = 'Processing';
    category = 'queued';
  } else if (raw === 'RETRY_QUEUED' || raw === 'RETRYING') {
    label = 'Retry Queued';
    category = 'queued';
  } else if (QUEUED_STATUSES.has(raw)) {
    label = 'Queued';
    category = 'queued';
  } else if (raw === 'DEAD_LETTER') {
    label = 'Dead Letter';
    category = 'failed';
  } else if (FAILED_STATUSES.has(raw)) {
    label = 'Failed';
    category = 'failed';
  } else if (SUPPRESSED_STATUSES.has(raw)) {
    label = 'Suppressed';
    category = 'suppressed';
  } else if (['DEFERRED', 'PAUSED', 'DEFERRED_WINDOW_CLOSED', 'COOLDOWN'].includes(raw)) {
    label = 'Deferred';
    category = 'warning';
  } else {
    label = 'Pending';
    category = 'pending';
  }

  return {
    status: raw,
    label,
    category,
    reason,
    actionableReason: formatActionableReason(reason),
    awaitingDeliveryConfirmation,
    isStaleQueued,
    isSuppressed: category === 'suppressed',
    isFailed: category === 'failed',
  };
}
