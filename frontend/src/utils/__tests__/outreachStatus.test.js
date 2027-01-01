import { resolveChannelDisplayStatus } from '../outreachStatus';

describe('resolveChannelDisplayStatus', () => {
  test('distinguishes Pending, Queued, Retry Queued, Processing, Sent, Delivered, Read, Failed, and Suppressed', () => {
    expect(resolveChannelDisplayStatus('email', { status: 'NOT_SENT', sent: false }).label).toBe('Pending');
    expect(resolveChannelDisplayStatus('email', { status: 'QUEUED', sent: false }).label).toBe('Queued');
    expect(resolveChannelDisplayStatus('email', { status: 'SCHEDULED', sent: false }).label).toBe('Queued');
    expect(resolveChannelDisplayStatus('email', { status: 'RETRY_QUEUED', sent: false }).label).toBe('Retry Queued');
    expect(resolveChannelDisplayStatus('email', { status: 'PROCESSING', sent: false }).label).toBe('Processing');
    expect(resolveChannelDisplayStatus('email', { status: 'SENT', sent: true }).label).toBe('SMTP Accepted');
    expect(resolveChannelDisplayStatus('email', { status: 'DELIVERED', sent: true, delivered_at: '2026-12-20T00:00:00Z' }).label).toBe('Delivered');
    expect(resolveChannelDisplayStatus('email', { status: 'FAILED', sent: false, failure_reason: 'smtp_550' }).label).toBe('Failed');
    expect(resolveChannelDisplayStatus('email', { status: 'SUPPRESSED', sent: false, suppression_reason: 'consent_evidence_unavailable_pending_review' }).label).toBe('Suppressed');

    expect(resolveChannelDisplayStatus('whatsapp', { status: 'QUEUED', sent: false }).label).toBe('Queued');
    expect(resolveChannelDisplayStatus('whatsapp', { status: 'SENT', sent: true }).label).toBe('Sent');
    const waAccepted = resolveChannelDisplayStatus('whatsapp', { status: 'SENT', provider_status: 'accepted', wamid: 'wamid.123', sent: true });
    expect(waAccepted.label).toBe('Meta Accepted');
    expect(waAccepted.awaitingDeliveryConfirmation).toBe(true);
    expect(resolveChannelDisplayStatus('whatsapp', { status: 'DELIVERED', sent: true }).label).toBe('Delivered');
    expect(resolveChannelDisplayStatus('whatsapp', { status: 'READ', sent: true }).label).toBe('Read');
    expect(resolveChannelDisplayStatus('whatsapp', { status: 'DEAD_LETTER', sent: false }).label).toBe('Dead Letter');
    expect(resolveChannelDisplayStatus('whatsapp', { status: 'OPTED_OUT', sent: false, suppression_reason: 'whatsapp_opted_out' }).label).toBe('Suppressed');
    expect(resolveChannelDisplayStatus('whatsapp', { status: 'QUEUED', queue_state: 'STALE_QUEUED', sent: false }).label).toBe('Stale (Not in Queue)');
    expect(resolveChannelDisplayStatus('email', { status: 'SCHEDULED', queue_state: 'LIVE_DURABLE_QUEUE', sent: false }).label).toBe('Queued');
    expect(resolveChannelDisplayStatus('email', { status: 'QUEUED', queue_state: 'LIVE_DURABLE_QUEUE', sent: false }).label).toBe('Queued');
    expect(resolveChannelDisplayStatus('crm_group', { status: 'QUEUED', queue_state: 'LIVE_DURABLE_QUEUE', sent: false }).label).toBe('Queued');
    expect(resolveChannelDisplayStatus('crm_group', { status: 'QUEUED', queue_state: 'STALE_QUEUED', sent: false }).label).toBe('Stale (Not in Queue)');
    expect(resolveChannelDisplayStatus('crm_group', { status: 'SENT', sent: true, wamid: 'baileys.001' }).label).toBe('Sent');
  });

  test('never displays a suppressed or consent-blocked channel as Pending', () => {
    const res = resolveChannelDisplayStatus(
      'whatsapp',
      { status: 'NOT_SENT', sent: false },
      { consentInfo: { granted: false, status: 'UNAVAILABLE_PENDING_REVIEW', reason: 'consent_evidence_unavailable_pending_review' } }
    );
    expect(res.label).toBe('Suppressed');
    expect(res.isSuppressed).toBe(true);
    expect(res.reason).toBe('consent_evidence_unavailable_pending_review');
    expect(res.actionableReason).toMatch(/No verified communication permission/i);
    expect(res.actionableReason).not.toMatch(/Campaign WhatsApp opt-in/i);

    const emailRes = resolveChannelDisplayStatus(
      'email',
      { status: 'SUPPRESSED', sent: false, suppression_reason: 'consent_evidence_unavailable_pending_review' }
    );
    expect(emailRes.actionableReason).toMatch(/marketing emails/i);

    const enquiryEmail = resolveChannelDisplayStatus(
      'email',
      { status: 'NOT_SENT', sent: false },
      { consentInfo: { granted: false, enquiry_response_eligible: true, status: 'UNAVAILABLE_PENDING_REVIEW' } }
    );
    expect(enquiryEmail.label).toBe('Pending');
    expect(enquiryEmail.isSuppressed).toBe(false);

    const optedOut = resolveChannelDisplayStatus(
      'email',
      { status: 'PENDING', sent: false },
      { lead: { email_opted_out: true } }
    );
    expect(optedOut.label).toBe('Suppressed');
    expect(optedOut.reason).toBe('email_unsubscribed');
  });

  test('uses fallbackStatus when statusInfo is absent', () => {
    const res = resolveChannelDisplayStatus('whatsapp', null, { fallbackStatus: 'SUPPRESSED' });
    expect(res.label).toBe('Suppressed');
    expect(res.isSuppressed).toBe(true);
  });
});
