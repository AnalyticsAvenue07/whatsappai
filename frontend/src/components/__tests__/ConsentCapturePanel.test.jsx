import React from 'react';
import { createRoot } from 'react-dom/client';
import { act } from 'react-dom/test-utils';
import ConsentCapturePanel from '../ConsentCapturePanel';
import * as api from '../../services/api';

jest.mock('../../services/api');
jest.mock('react-hot-toast', () => {
  const fn = jest.fn();
  fn.error = jest.fn();
  fn.success = jest.fn();
  fn.loading = jest.fn();
  return {
    __esModule: true,
    default: fn,
  };
});

global.IS_REACT_ACT_ENVIRONMENT = true;

function setNativeValue(element, value) {
  const valueSetter = Object.getOwnPropertyDescriptor(element, 'value')?.set;
  const prototype = Object.getPrototypeOf(element);
  const prototypeValueSetter = Object.getOwnPropertyDescriptor(prototype, 'value')?.set;
  if (prototypeValueSetter && valueSetter !== prototypeValueSetter) {
    prototypeValueSetter.call(element, value);
  } else if (valueSetter) {
    valueSetter.call(element, value);
  } else {
    element.value = value;
  }
  element.dispatchEvent(new Event('input', { bubbles: true }));
  element.dispatchEvent(new Event('change', { bubbles: true }));
}

describe('ConsentCapturePanel Component Tests', () => {
  let container = null;
  let root = null;

  const baseLead = {
    id: 143,
    lead_id: '6b329756851f7dc6526a5bfa',
    name: 'Target Review Lead',
    email: 'lead143@example.com',
    phone: '+919876543210',
    opted_out: false,
    marketing_opted_out: false,
    email_opted_out: false,
    whatsapp_opted_out: false,
    historical_import: false,
  };

  const baseConsentStatus = {
    lead_id: 143,
    source_normalized: 'TELECRM',
    opted_out: false,
    marketing_opted_out: false,
    email_opted_out: false,
    whatsapp_opted_out: false,
    email: {
      channel: 'email',
      granted: false,
      status: 'UNAVAILABLE_PENDING_REVIEW',
      reason: 'consent_evidence_unavailable_pending_review',
    },
    whatsapp: {
      channel: 'whatsapp',
      granted: false,
      status: 'UNAVAILABLE_PENDING_REVIEW',
      reason: 'consent_evidence_unavailable_pending_review',
    },
  };

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    jest.clearAllMocks();
  });

  afterEach(() => {
    act(() => {
      root.unmount();
    });
    container.remove();
    container = null;
  });

  test('renders separate Email and WhatsApp sections with no pre-selected consent', async () => {
    await act(async () => {
      root.render(<ConsentCapturePanel lead={baseLead} consentStatus={baseConsentStatus} onRefresh={jest.fn()} />);
    });

    expect(container.querySelector('[data-testid="consent-channel-email"]').textContent).toContain('UNAVAILABLE_PENDING_REVIEW');
    expect(container.querySelector('[data-testid="consent-channel-whatsapp"]').textContent).toContain('UNAVAILABLE_PENDING_REVIEW');

    // Open Email form and verify fields start completely blank / unselected
    await act(async () => {
      container.querySelector('[data-testid="toggle-email-consent-form"]').click();
    });

    expect(container.querySelector('[data-testid="email-consent-decision"]').value).toBe('');
    expect(container.querySelector('[data-testid="email-consent-source"]').value).toBe('');
    expect(container.querySelector('[data-testid="email-consent-timestamp"]').value).toBe('');
    expect(container.querySelector('[data-testid="email-consent-evidence-ref"]').value).toBe('');
    expect(container.querySelector('[data-testid="email-consent-permission-text"]').value).toBe('');
    expect(container.querySelector('[data-testid="whatsapp-consent-source"]')).toBeNull();
  });

  test('blocks submission when decision or evidence fields are missing', async () => {
    await act(async () => {
      root.render(<ConsentCapturePanel lead={baseLead} consentStatus={baseConsentStatus} onRefresh={jest.fn()} />);
    });

    await act(async () => {
      container.querySelector('[data-testid="toggle-email-consent-form"]').click();
    });

    await act(async () => {
      container.querySelector('[data-testid="save-email-consent-btn"]').click();
    });

    expect(api.recordLeadPermissions).not.toHaveBeenCalled();
    expect(container.querySelector('[data-testid="email-consent-error"]').textContent).toContain(
      'Please explicitly select Granted or Denied'
    );
  });

  test('submits independent email consent with auto_schedule=false and never touches whatsapp', async () => {
    const onRefresh = jest.fn().mockResolvedValue(undefined);
    api.recordLeadPermissions.mockResolvedValueOnce({
      lead_id: 143,
      recorded_channels: { email: 1 },
      preserved_revocations: [],
      blocked_by_opt_out: [],
      auto_schedule: false,
      queued: { email_scheduled: false, whatsapp_scheduled: false },
    });

    await act(async () => {
      root.render(<ConsentCapturePanel lead={baseLead} consentStatus={baseConsentStatus} onRefresh={onRefresh} />);
    });

    await act(async () => {
      container.querySelector('[data-testid="toggle-email-consent-form"]').click();
    });

    // MUI Select uses a hidden input behind the combobox; open menu or update native value via test-friendly click
    const selectTrigger = container.querySelector('[aria-labelledby="email-decision-label"]');
    await act(async () => {
      selectTrigger.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
    });
    const grantedOption = Array.from(document.querySelectorAll('li[role="option"]')).find(
      (el) => el.textContent.trim() === 'Granted'
    );
    await act(async () => {
      grantedOption.click();
    });

    await act(async () => {
      setNativeValue(container.querySelector('[data-testid="email-consent-source"]'), 'verified_email_reply');
      setNativeValue(container.querySelector('[data-testid="email-consent-timestamp"]'), '2026-12-20T10:30');
      setNativeValue(container.querySelector('[data-testid="email-consent-evidence-ref"]'), 'ticket-143-em');
      setNativeValue(container.querySelector('[data-testid="email-consent-evidence-notes"]'), 'Verified reply screenshot');
      setNativeValue(
        container.querySelector('[data-testid="email-consent-permission-text"]'),
        'I agree to receive email program updates from Analytics Avenue.'
      );
      setNativeValue(container.querySelector('[data-testid="email-consent-recorded-by"]'), 'admin@analyticsavenue.in');
    });

    await act(async () => {
      container.querySelector('[data-testid="save-email-consent-btn"]').click();
    });

    expect(api.recordLeadPermissions).toHaveBeenCalledTimes(1);
    const [calledLeadId, calledPayload] = api.recordLeadPermissions.mock.calls[0];
    expect(calledLeadId).toBe(143);
    expect(calledPayload.auto_schedule).toBe(false);
    expect(calledPayload.whatsapp_permission).toBeUndefined();
    expect(calledPayload.email_permission.scope).toBe('marketing_email');
    expect(calledPayload.email_permission.selection).toBe('granted');
    expect(calledPayload.email_permission.source).toBe('verified_email_reply');
    expect(calledPayload.email_permission.evidence_ref).toBe('ticket-143-em');
    expect(calledPayload.email_permission.evidence_notes).toBe('Verified reply screenshot');
    expect(calledPayload.email_permission.recorded_by).toBe('admin@analyticsavenue.in');
    expect(onRefresh).toHaveBeenCalled();
  });

  test('runs explicit auditable eligibility reevaluation with no auto-resend', async () => {
    const onRefresh = jest.fn().mockResolvedValue(undefined);
    api.reevaluateLeadEligibility.mockResolvedValueOnce({
      lead_id: 143,
      request_id: 'reeval_abc123',
      audit_log_id: 77,
      evaluated_at: '2026-12-28T17:00:00Z',
      auto_resent: false,
      messages_queued: false,
      email: {
        eligibility_status: 'ELIGIBLE',
        reason: 'verified_consent_eligible_no_auto_send',
        previously_suppressed_events: 1,
      },
      whatsapp: {
        eligibility_status: 'DENIED',
        reason: 'consent_revoked_or_denied',
        previously_suppressed_events: 1,
      },
    });

    await act(async () => {
      root.render(<ConsentCapturePanel lead={baseLead} consentStatus={baseConsentStatus} onRefresh={onRefresh} />);
    });

    await act(async () => {
      setNativeValue(container.querySelector('[data-testid="reeval-actor"]'), 'ops@analyticsavenue.in');
      setNativeValue(container.querySelector('[data-testid="reeval-reason"]'), 'Audit after consent review');
    });

    await act(async () => {
      container.querySelector('[data-testid="reevaluate-eligibility-btn"]').click();
    });

    expect(api.reevaluateLeadEligibility).toHaveBeenCalledWith(143, {
      requested_by: 'ops@analyticsavenue.in',
      reason: 'Audit after consent review',
    });

    const resultText = container.querySelector('[data-testid="reevaluation-result"]').textContent;
    expect(resultText).toContain('Audit Log #77');
    expect(resultText).toContain('EMAIL: ELIGIBLE');
    expect(resultText).toContain('WHATSAPP: DENIED');
    expect(resultText).toContain('1 suppressed preserved');
    expect(resultText).toContain('Auto-resent: No');
    expect(resultText).toContain('Queued: No');
    expect(onRefresh).toHaveBeenCalled();
  });

  test('displays opt-out safeguard warning when global opt-out is active', async () => {
    await act(async () => {
      root.render(
        <ConsentCapturePanel
          lead={{ ...baseLead, opted_out: true }}
          consentStatus={{ ...baseConsentStatus, opted_out: true }}
          onRefresh={jest.fn()}
        />
      );
    });

    expect(container.textContent).toContain('Active global opt-out is set on this lead');
  });
});
