import React from 'react';
import { act } from 'react-dom/test-utils';
import { createRoot } from 'react-dom/client';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import ConversationView from '../ConversationView';
import * as api from '../../services/api';
import { websocketService } from '../../services/websocket';

jest.mock('../../services/api', () => ({
  getLead: jest.fn(),
  getLeadTimeline: jest.fn(),
  getLeadConsentStatus: jest.fn(),
  getLeadWorkflowStatus: jest.fn(),
  generateAIResponse: jest.fn(),
  sendWhatsAppMessage: jest.fn(),
  updateLeadStatus: jest.fn(),
  resendGreeting: jest.fn(),
}));

jest.mock('../../services/websocket', () => ({
  websocketService: {
    connect: jest.fn(),
    onMessage: jest.fn(),
  },
}));

describe('ConversationView — Operational View (No Manual Consent Capture)', () => {
  let container;
  let root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    Element.prototype.scrollIntoView = jest.fn();
    websocketService.onMessage.mockReturnValue(() => {});

    api.getLead.mockResolvedValue({
      id: 201,
      name: 'Priya Sharma',
      phone: '+919876543210',
      email: 'priya@example.com',
      status: 'Fresh Lead',
      source: 'Facebook Ads',
      source_normalized: 'FACEBOOK',
      welcome_email_sent: true,
      welcome_whatsapp_sent: true,
      notification_sent: true,
      outreach_status: {
        welcome_email: { status: 'SENT', sent: true, sent_at: '2026-12-29T10:00:00Z' },
        welcome_whatsapp: {
          status: 'DELIVERED',
          sent: true,
          wamid: 'wamid.TEST.201',
          template_name: 'aa_freshlead_welcome_v1',
          delivered_at: '2026-12-29T10:01:00Z',
        },
        crm_notification: { status: 'SENT', sent: true, sent_at: '2026-12-29T09:59:00Z' },
      },
    });
    api.getLeadTimeline.mockResolvedValue([
      {
        id: 'ev-1',
        type: 'WELCOME_WHATSAPP',
        channel: 'whatsapp',
        direction: 'outbound',
        message: 'Template [aa_freshlead_welcome_v1]: Priya Sharma, Consultant',
        timestamp: '2026-12-29T10:00:30Z',
        delivery_status: 'DELIVERED',
      },
      {
        id: 'conv-1',
        type: 'INBOUND_WHATSAPP',
        channel: 'whatsapp',
        direction: 'incoming',
        message: 'What is the course duration?',
        response: 'The Data Analytics program is 12 weeks.',
        timestamp: '2026-12-29T10:05:00Z',
      },
    ]);
    api.getLeadConsentStatus.mockResolvedValue({
      lead_id: 201,
      email: { granted: true, status: 'GRANTED', consent_source: 'facebook_lead_form:101' },
      whatsapp: { granted: true, status: 'GRANTED', consent_source: 'facebook_lead_form:101' },
    });
    api.getLeadWorkflowStatus.mockResolvedValue({
      lead_id: 201,
      workflow_stage: 'FOLLOWUP_ACTIVE',
      followups: [
        { id: 1, followup_type: 'INITIAL_5M', status: 'PENDING', scheduled_at: '2026-12-29T10:06:00Z', attempt_count: 0 },
        { id: 2, followup_type: 'INITIAL_30M', status: 'PENDING', scheduled_at: '2026-12-29T10:31:00Z', attempt_count: 0 },
        { id: 3, followup_type: 'INITIAL_1H', status: 'PENDING', scheduled_at: '2026-12-29T11:01:00Z', attempt_count: 0 },
        { id: 4, followup_type: 'INITIAL_6H', status: 'PENDING', scheduled_at: '2026-12-29T16:01:00Z', attempt_count: 0 },
      ],
    });
  });

  afterEach(() => {
    act(() => {
      root.unmount();
    });
    document.body.removeChild(container);
    jest.clearAllMocks();
  });

  test('renders operational info and does NOT render manual consent-capture or reevaluate forms', async () => {
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={['/leads/201/conversations']}>
          <Routes>
            <Route path="/leads/:leadId/conversations" element={<ConversationView />} />
          </Routes>
        </MemoryRouter>
      );
    });

    const text = container.textContent;
    // Operational details present
    expect(text).toContain('Priya Sharma');
    expect(text).toContain('Welcome WhatsApp');
    expect(text).toContain('Welcome Email');
    expect(text).toContain('CRM Notification');
    expect(text).toContain('FOLLOW-UP SCHEDULE & STATUS');
    expect(text).toContain('INITIAL_5M');
    expect(text).toContain('INITIAL_30M');
    expect(text).toContain('INITIAL_1H');
    expect(text).toContain('INITIAL_6H');
    expect(text).toContain('Communication Timeline');
    expect(text).toContain('What is the course duration?');

    // Manual consent-capture forms & buttons completely absent
    expect(container.querySelector('[data-testid="consent-capture-panel"]')).toBeNull();
    expect(container.querySelector('[data-testid="reevaluate-eligibility-btn"]')).toBeNull();
    expect(container.querySelector('[data-testid="save-email-consent-btn"]')).toBeNull();
    expect(container.querySelector('[data-testid="save-whatsapp-consent-btn"]')).toBeNull();
    expect(text).not.toContain('Save Email Consent');
    expect(text).not.toContain('Save WhatsApp Consent');
    expect(text).not.toContain('Reevaluate Eligibility');
  });
});
