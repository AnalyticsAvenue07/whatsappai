import axios from 'axios';

// In development: proxy in vite.config.js handles /api → localhost:8000
// In production (Docker): Nginx proxies /api/ → backend:8000 internally.
// REACT_APP_API_URL is baked in at Docker build time (see frontend/Dockerfile ARG).
const API_BASE_URL =
  process.env.REACT_APP_API_URL
    ? `${process.env.REACT_APP_API_URL}/api`
    : "/api";

const api = axios.create({
  baseURL: API_BASE_URL,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Leads API
export const getLeadStats = async () => {
  const response = await api.get('/leads/stats');
  return response.data;
};

export const getLeads = async (params = {}) => {
  const { skip = 0, limit = 2000, status, search } = params;
  const response = await api.get('/leads/', {
    params: {
      skip,
      limit,
      ...(status && status !== 'ALL' ? { status } : {}),
      ...(search ? { search } : {}),
    }
  });
  return response.data;
};

export const getLead = async (leadId) => {
  const response = await api.get(`/leads/${leadId}`);
  return response.data;
};

export const createLead = async (payload) => {
  const response = await api.post('/leads/', payload);
  return response.data;
};


export const updateLeadStatus = async (leadId, status, reason = null) => {
  const response = await api.patch(`/leads/${leadId}/status`, { status, reason });
  return response.data;
};

export const getLeadConversations = async (leadId) => {
  const response = await api.get(`/leads/${leadId}/conversations`);
  return response.data;
};

/**
 * GET /leads/{leadId}/timeline
 * Returns the complete chronological communication timeline for a lead.
 * Merges: WELCOME_WHATSAPP, WELCOME_EMAIL, CRM_NOTIFICATION, INBOUND_WHATSAPP, AI_RESPONSE
 */
export const getLeadTimeline = async (leadId) => {
  const response = await api.get(`/leads/${leadId}/timeline`);
  return response.data;
};

export const generateAIResponse = async (leadId, message) => {
  const response = await api.post(`/conversations/${leadId}/respond`, { message });
  return response.data;
};

export const resendGreeting = async (leadId) => {
  const response = await api.post(`/leads/${leadId}/resend-greeting`);
  return response.data;
};

export const getLeadConsentStatus = async (leadId) => {
  const response = await api.get(`/consent/leads/${leadId}/status`);
  return response.data;
};

export const recordLeadPermissions = async (leadId, payload) => {
  const response = await api.post(`/leads/${leadId}/permissions`, payload);
  return response.data;
};

export const reevaluateLeadEligibility = async (leadId, payload = {}) => {
  const response = await api.post(`/leads/${leadId}/eligibility/reevaluate`, payload);
  return response.data;
};

// WhatsApp API
export const sendWhatsAppMessage = async (to, message) => {
  const response = await api.post('/whatsapp/send', { to, message });
  return response.data;
};

export const broadcastToGroup = async (message) => {
  const response = await api.post('/whatsapp/group/broadcast', null, {
    params: { message }
  });
  return response.data;
};

export const getWhatsAppStatus = async () => {
  const response = await api.get('/whatsapp/status');
  return response.data;
};

/**
 * GET /webhooks/telecrm/status
 * Returns webhook health monitor data: last webhook time, last event type,
 * bridge status, and timestamps of last successful sends.
 */
export const getWebhookStatus = async () => {
  const response = await api.get('/webhooks/telecrm/status');
  return response.data;
};

// Webhook (for testing)
export const simulateTeleCRMWebhook = async (data) => {
  const response = await api.post('/webhooks/telecrm', data);
  return response.data;
};


// ── Awareness Email Follow-up Sequence API ─────────────────────────────────

export const getAwarenessStatus = async (skip = 0, limit = 5000) => {
  const response = await api.get('/awareness/status', {
    params: { skip, limit }
  });
  return response.data;
};

export const getAwarenessSchedulerStats = async () => {
  const response = await api.get('/awareness/scheduler-stats');
  return response.data;
};

export const triggerAwarenessCycle = async () => {
  const response = await api.post('/awareness/trigger-cycle');
  return response.data;
};

export const seedAllAwarenessSequences = async () => {
  const response = await api.post('/awareness/seed-all');
  return response.data;
};

export const getLeadAwarenessStatus = async (leadId) => {
  const response = await api.get(`/leads/${leadId}/awareness-status`);
  return response.data;
};

// ── RAG Evaluation & Dashboard API ──────────────────────────────────────────

export const getRagEvalDashboard = async () => {
  const response = await api.get('/rag-eval/dashboard');
  return response.data;
};

export const runRagBenchmark = async (params = {}) => {
  const response = await api.post('/rag-eval/run', params);
  return response.data;
};

export const getRagEvalHistory = async () => {
  const response = await api.get('/rag-eval/history');
  return response.data;
};

export const getRagLiveTelemetry = async (window = 100) => {
  const response = await api.get('/rag-eval/live-telemetry', { params: { window } });
  return response.data;
};

export const getRagEvalDataset = async () => {
  const response = await api.get('/rag-eval/dataset');
  return response.data;
};



// ── WhatsApp Message Failures API ─────────────────────────────────────────

export const getWhatsAppFailureSummary = async () => {
  const response = await api.get('/whatsapp/failures/summary');
  return response.data;
};

export const getWhatsAppFailedLeads = async (params = {}) => {
  const {
    page = 1,
    page_size = 10,
    search = '',
    failure_category = '',
    message_type = '',
    start_date = '',
    end_date = '',
    sort_by = 'failed_at',
    sort_order = 'desc',
  } = params;
  const response = await api.get('/whatsapp/failures/leads', {
    params: {
      page,
      page_size,
      ...(search ? { search } : {}),
      ...(failure_category ? { failure_category } : {}),
      ...(message_type ? { message_type } : {}),
      ...(start_date ? { start_date } : {}),
      ...(end_date ? { end_date } : {}),
      sort_by,
      sort_order,
    },
  });
  return response.data;
};

export const getWhatsAppFailedMessages = async (params = {}) => {
  const {
    page = 1,
    page_size = 10,
    search = '',
    failure_category = '',
    message_type = '',
    start_date = '',
    end_date = '',
    sort_by = 'failed_at',
    sort_order = 'desc',
  } = params;
  const response = await api.get('/whatsapp/failures/messages', {
    params: {
      page,
      page_size,
      ...(search ? { search } : {}),
      ...(failure_category ? { failure_category } : {}),
      ...(message_type ? { message_type } : {}),
      ...(start_date ? { start_date } : {}),
      ...(end_date ? { end_date } : {}),
      sort_by,
      sort_order,
    },
  });
  return response.data;
};

export const getWhatsAppFailureDetail = async (messageId) => {
  const response = await api.get(`/whatsapp/failures/${messageId}`);
  return response.data;
};
