import React, { useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Collapse,
  Divider,
  FormControl,
  InputLabel,
  MenuItem,
  Select,
  TextField,
  Typography,
} from '@mui/material';
import VerifiedUserIcon from '@mui/icons-material/VerifiedUser';
import FactCheckIcon from '@mui/icons-material/FactCheck';
import EditNoteIcon from '@mui/icons-material/EditNote';
import BlockIcon from '@mui/icons-material/Block';
import toast from 'react-hot-toast';
import GlassCard from './ui/GlassCard';
import { colors } from '../theme/colors';
import { recordLeadPermissions, reevaluateLeadEligibility } from '../services/api';

const DISALLOWED_MARKERS = new Set([
  'n/a', 'na', 'none', 'null', 'nil', 'unknown', 'tbd', 'todo', '-', '.',
  'auto', 'auto_granted', 'auto-granted', 'inferred', 'assumed', 'implicit',
  'default', 'system_default', 'manual_default', 'phone_present',
  'email_present', 'no_opt_out', 'absence_of_opt_out', 'lead_source',
  'test_fake', 'placeholder',
]);

const CHANNEL_META = {
  email: {
    label: 'Email Consent',
    shortLabel: 'Email',
    scope: 'marketing_email',
    permKey: 'email_permission',
    optOutField: 'email_opted_out',
    contactField: 'email',
  },
  whatsapp: {
    label: 'WhatsApp Consent',
    shortLabel: 'WhatsApp',
    scope: 'marketing_whatsapp',
    permKey: 'whatsapp_permission',
    optOutField: 'whatsapp_opted_out',
    contactField: 'phone',
  },
};

const EMPTY_FORM = {
  decision: '',
  source: '',
  timestamp: '',
  evidence_ref: '',
  evidence_notes: '',
  permission_text: '',
  recorded_by: '',
};

function isPlaceholder(val) {
  const clean = String(val || '').trim().toLowerCase();
  return !clean || DISALLOWED_MARKERS.has(clean);
}

function fmtDateTimeLocalDisplay(ts) {
  if (!ts) return '—';
  try {
    const d = new Date(ts);
    if (isNaN(d.getTime())) return String(ts);
    const dateStr = d.toLocaleDateString('en-IN', {
      day: 'numeric',
      month: 'short',
      year: 'numeric',
      timeZone: 'Asia/Kolkata',
    });
    const timeStr = d.toLocaleTimeString('en-IN', {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: true,
      timeZone: 'Asia/Kolkata',
    });
    return `${dateStr} at ${timeStr} IST`;
  } catch {
    return String(ts);
  }
}

function extractApiError(err, fallback) {
  const detail = err?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    return detail.map((d) => d?.msg || JSON.stringify(d)).join('; ');
  }
  return err?.message || fallback;
}

export default function ConsentCapturePanel({
  lead,
  consentStatus,
  onRefresh,
  fmtDateTime = fmtDateTimeLocalDisplay,
}) {
  const leadId = lead?.id;
  const [expanded, setExpanded] = useState({ email: false, whatsapp: false });
  const [forms, setForms] = useState({
    email: { ...EMPTY_FORM },
    whatsapp: { ...EMPTY_FORM },
  });
  const [submitting, setSubmitting] = useState({ email: false, whatsapp: false });
  const [channelErrors, setChannelErrors] = useState({ email: '', whatsapp: '' });
  const [channelFeedback, setChannelFeedback] = useState({ email: null, whatsapp: null });

  const [reevaluating, setReevaluating] = useState(false);
  const [reevalError, setReevalError] = useState('');
  const [reevalResult, setReevalResult] = useState(null);
  const [reevalActor, setReevalActor] = useState('');
  const [reevalReason, setReevalReason] = useState('');

  if (!leadId && !consentStatus) return null;

  const isGlobalOptOut = Boolean(lead?.opted_out || consentStatus?.opted_out);
  const isMarketingOptOut = Boolean(lead?.marketing_opted_out || consentStatus?.marketing_opted_out);
  const isHistorical = Boolean(lead?.historical_import);

  const updateField = (ch, field, value) => {
    setForms((prev) => ({
      ...prev,
      [ch]: { ...prev[ch], [field]: value },
    }));
    setChannelErrors((prev) => ({ ...prev, [ch]: '' }));
  };

  const toggleForm = (ch) => {
    setExpanded((prev) => ({ ...prev, [ch]: !prev[ch] }));
    setChannelErrors((prev) => ({ ...prev, [ch]: '' }));
  };

  const resetChannelForm = (ch) => {
    setForms((prev) => ({ ...prev, [ch]: { ...EMPTY_FORM } }));
    setChannelErrors((prev) => ({ ...prev, [ch]: '' }));
  };

  const validateChannelForm = (ch) => {
    const f = forms[ch];
    const meta = CHANNEL_META[ch];
    if (f.decision !== 'granted' && f.decision !== 'denied') {
      return `Please explicitly select Granted or Denied for ${meta.label}.`;
    }
    if (isPlaceholder(f.source)) {
      return 'Consent source is required (placeholder or inferred values are rejected).';
    }
    if (!f.timestamp || !String(f.timestamp).trim()) {
      return 'Actual consent timestamp is required and cannot be left blank.';
    }
    const parsedTs = new Date(f.timestamp);
    if (isNaN(parsedTs.getTime())) {
      return 'Actual consent timestamp is invalid.';
    }
    if (parsedTs.getTime() > Date.now() + 5 * 60 * 1000) {
      return 'Actual consent timestamp cannot be in the future.';
    }
    if (isPlaceholder(f.evidence_ref)) {
      return 'Evidence reference is required (verifiable form, ticket, email, or call reference).';
    }
    if (isPlaceholder(f.permission_text) || String(f.permission_text).trim().length < 5) {
      return 'Permission wording / statement is required (minimum 5 characters).';
    }
    return '';
  };

  const handleSaveChannelConsent = async (ch) => {
    const validationErr = validateChannelForm(ch);
    if (validationErr) {
      setChannelErrors((prev) => ({ ...prev, [ch]: validationErr }));
      return;
    }

    const f = forms[ch];
    const meta = CHANNEL_META[ch];
    const isoTimestamp = new Date(f.timestamp).toISOString();
    const isGranted = f.decision === 'granted';

    const payload = {
      auto_schedule: false,
      [meta.permKey]: {
        selection: isGranted ? 'granted' : 'denied',
        permission_text: f.permission_text.trim(),
        source: f.source.trim(),
        timestamp: isoTimestamp,
        scope: meta.scope,
        evidence_ref: f.evidence_ref.trim(),
        ...(f.evidence_notes.trim() ? { evidence_notes: f.evidence_notes.trim() } : {}),
        ...(f.recorded_by.trim() ? { recorded_by: f.recorded_by.trim() } : {}),
        ...(!isGranted ? { revoked_at: isoTimestamp } : {}),
      },
    };

    setSubmitting((prev) => ({ ...prev, [ch]: true }));
    setChannelErrors((prev) => ({ ...prev, [ch]: '' }));
    setChannelFeedback((prev) => ({ ...prev, [ch]: null }));

    try {
      const resp = await recordLeadPermissions(leadId, payload);
      const preserved = Array.isArray(resp?.preserved_revocations) && resp.preserved_revocations.includes(ch);
      const blockedOptOut = Array.isArray(resp?.blocked_by_opt_out) && resp.blocked_by_opt_out.includes(ch);

      if (preserved) {
        setChannelFeedback((prev) => ({
          ...prev,
          [ch]: {
            severity: 'warning',
            message: `Existing revocation/denial preserved for ${meta.shortLabel}. A grant with an older or equal timestamp cannot overwrite it.`,
          },
        }));
        toast('Existing revocation preserved — no grant applied.');
      } else if (blockedOptOut) {
        setChannelFeedback((prev) => ({
          ...prev,
          [ch]: {
            severity: 'warning',
            message: `Active opt-out safeguard preserved for ${meta.shortLabel}. Consent remains denied and no message was queued.`,
          },
        }));
        toast('Opt-out safeguard preserved.');
      } else {
        setChannelFeedback((prev) => ({
          ...prev,
          [ch]: {
            severity: 'success',
            message: `${meta.label} recorded as ${isGranted ? 'Granted' : 'Denied'}. No message was sent or queued automatically. Use "Reevaluate Eligibility" below to audit updated eligibility.`,
          },
        }));
        toast.success(`${meta.label} recorded (no auto-send).`);
        resetChannelForm(ch);
        setExpanded((prev) => ({ ...prev, [ch]: false }));
      }

      if (onRefresh) {
        await onRefresh();
      }
    } catch (err) {
      const msg = extractApiError(err, `Failed to record ${meta.label}.`);
      setChannelErrors((prev) => ({ ...prev, [ch]: msg }));
      toast.error(msg);
    } finally {
      setSubmitting((prev) => ({ ...prev, [ch]: false }));
    }
  };

  const handleReevaluate = async () => {
    setReevaluating(true);
    setReevalError('');
    try {
      const resp = await reevaluateLeadEligibility(leadId, {
        ...(reevalActor.trim() ? { requested_by: reevalActor.trim() } : {}),
        ...(reevalReason.trim() ? { reason: reevalReason.trim() } : {}),
      });
      setReevalResult(resp);
      toast.success(`Eligibility reevaluated (Audit #${resp?.audit_log_id ?? 'recorded'}). No messages sent.`);
      if (onRefresh) {
        await onRefresh();
      }
    } catch (err) {
      const msg = extractApiError(err, 'Failed to reevaluate lead eligibility.');
      setReevalError(msg);
      toast.error(msg);
    } finally {
      setReevaluating(false);
    }
  };

  return (
    <GlassCard sx={{ mt: 3 }} data-testid="consent-capture-panel">
      <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 1.5, gap: 1 }}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75 }}>
          <VerifiedUserIcon sx={{ fontSize: 16, color: colors.primary.light }} />
          <Typography
            variant="caption"
            sx={{
              fontWeight: 800,
              color: colors.textMuted,
              letterSpacing: '0.08em',
              textTransform: 'uppercase',
            }}
          >
            CHANNEL ELIGIBILITY & CONSENT CAPTURE
          </Typography>
        </Box>
      </Box>

      {(isGlobalOptOut || isMarketingOptOut) && (
        <Alert severity="warning" icon={<BlockIcon fontSize="small" />} sx={{ mb: 1.5, fontSize: '0.72rem' }}>
          Active {isGlobalOptOut ? 'global' : 'marketing'} opt-out is set on this lead. Manual capture cannot override opt-outs.
        </Alert>
      )}

      {isHistorical && (
        <Alert severity="warning" sx={{ mb: 1.5, fontSize: '0.72rem' }}>
          Historical import lead: manual marketing grants are blocked by policy on this record.
        </Alert>
      )}

      <Typography variant="caption" sx={{ display: 'block', color: colors.textMuted, fontSize: '0.68rem', mb: 1.5, lineHeight: 1.45 }}>
        Email and WhatsApp consent are tracked independently. Nothing is pre-selected or inferred from a phone number or email address.
      </Typography>

      {['email', 'whatsapp'].map((ch) => {
        const meta = CHANNEL_META[ch];
        const info = consentStatus?.[ch] || {};
        const granted = Boolean(info.granted);
        const stateText = granted ? 'ELIGIBLE' : (info.status || 'UNAVAILABLE_PENDING_REVIEW');
        const badgeColor = granted ? colors.success.main : colors.warning.main;
        const evMeta = consentStatus?.permission_evidence?.channels?.[ch] || {};
        const classification = info.classification || evMeta.classification;
        const selection = info.selection ?? evMeta.selection;
        const permText = info.permission_text || evMeta.permission_text;
        const scope = info.permission_scope || evMeta.scope || meta.scope;
        const source = info.consent_source || evMeta.source;
        const timestamp = info.consent_timestamp || evMeta.timestamp;
        const evidenceRef = info.evidence_ref || evMeta.evidence_ref;
        const evidenceNotes = info.evidence_notes || evMeta.evidence_notes;
        const revokedAt = info.revoked_at || evMeta.revoked_at;
        const recordedBy = info.recorded_by;
        const chOptedOut = Boolean(lead?.[meta.optOutField] || consentStatus?.[meta.optOutField]);
        const form = forms[ch];
        const err = channelErrors[ch];
        const feedback = channelFeedback[ch];

        return (
          <Box
            key={ch}
            data-testid={`consent-channel-${ch}`}
            sx={{
              mb: 1.5,
              p: 1.25,
              borderRadius: 1.5,
              bgcolor: 'rgba(255,255,255,0.03)',
              border: `1px solid ${colors.borderGlow}`,
            }}
          >
            <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 1 }}>
              <Typography variant="caption" sx={{ fontWeight: 800, color: colors.textPrimary, textTransform: 'uppercase' }}>
                {meta.label}
              </Typography>
              <Chip
                size="small"
                label={stateText}
                sx={{
                  height: 19,
                  fontSize: '0.62rem',
                  fontWeight: 800,
                  color: badgeColor,
                  bgcolor: 'rgba(0,0,0,0.3)',
                }}
              />
            </Box>

            {chOptedOut && (
              <Alert severity="warning" sx={{ mt: 0.75, py: 0, fontSize: '0.66rem' }}>
                Channel opt-out is active ({ch === 'email' ? 'email_unsubscribed' : 'whatsapp_opted_out'}). Safeguard preserved.
              </Alert>
            )}

            {info.reason && !granted && (
              <Typography variant="caption" sx={{ display: 'block', fontFamily: 'monospace', fontSize: '0.64rem', color: colors.textSecondary, mt: 0.4 }}>
                Suppression Reason: {info.reason}
              </Typography>
            )}
            {classification && (
              <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mt: 0.2 }}>
                Classification: {classification}
              </Typography>
            )}
            {selection !== null && selection !== undefined && selection !== '' && (
              <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mt: 0.2 }}>
                Selection: {String(selection)}
              </Typography>
            )}
            {permText && (
              <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mt: 0.2 }}>
                Permission Text: {permText}
              </Typography>
            )}
            <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mt: 0.2 }}>
              Scope: {scope}
            </Typography>
            {source && (
              <Typography variant="caption" sx={{ display: 'block', fontSize: '0.64rem', color: colors.textMuted, mt: 0.2 }}>
                Evidence Source: {source}
              </Typography>
            )}
            {timestamp && (
              <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mt: 0.2 }}>
                Consent Timestamp: {fmtDateTime(timestamp)}
              </Typography>
            )}
            {evidenceRef && (
              <Typography variant="caption" sx={{ display: 'block', fontFamily: 'monospace', fontSize: '0.62rem', color: colors.textMuted, mt: 0.2 }}>
                Evidence Ref: {evidenceRef}
              </Typography>
            )}
            {evidenceNotes && (
              <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mt: 0.2 }}>
                Evidence Notes: {evidenceNotes}
              </Typography>
            )}
            {recordedBy && (
              <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mt: 0.2 }}>
                Recorded By: {recordedBy}
              </Typography>
            )}
            {revokedAt && (
              <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.error.light, mt: 0.2 }}>
                Revoked At: {fmtDateTime(revokedAt)}
              </Typography>
            )}

            {feedback && (
              <Alert severity={feedback.severity} sx={{ mt: 1, fontSize: '0.68rem' }}>
                {feedback.message}
              </Alert>
            )}

            {!isHistorical && (
              <Box sx={{ mt: 1 }}>
                <Button
                  size="small"
                  variant={expanded[ch] ? 'outlined' : 'contained'}
                  startIcon={<EditNoteIcon sx={{ fontSize: 15 }} />}
                  onClick={() => toggleForm(ch)}
                  data-testid={`toggle-${ch}-consent-form`}
                  sx={{
                    fontSize: '0.68rem',
                    fontWeight: 700,
                    py: 0.35,
                    px: 1.25,
                    ...(expanded[ch]
                      ? { borderColor: colors.borderGlow, color: colors.textSecondary }
                      : { bgcolor: colors.primary.main, '&:hover': { bgcolor: colors.primary.dark } }),
                  }}
                >
                  {expanded[ch] ? `Hide ${meta.shortLabel} Form` : `Record ${meta.label}`}
                </Button>
              </Box>
            )}

            <Collapse in={expanded[ch] && !isHistorical} unmountOnExit>
              <Box
                component="form"
                onSubmit={(e) => {
                  e.preventDefault();
                  handleSaveChannelConsent(ch);
                }}
                sx={{
                  mt: 1.25,
                  pt: 1.25,
                  borderTop: `1px solid ${colors.borderGlow}`,
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 1.15,
                }}
              >
                {err && (
                  <Alert severity="error" sx={{ fontSize: '0.68rem' }} data-testid={`${ch}-consent-error`}>
                    {err}
                  </Alert>
                )}

                <FormControl fullWidth size="small" required>
                  <InputLabel id={`${ch}-decision-label`}>{meta.label} Decision</InputLabel>
                  <Select
                    labelId={`${ch}-decision-label`}
                    value={form.decision}
                    label={`${meta.label} Decision`}
                    onChange={(e) => updateField(ch, 'decision', e.target.value)}
                    inputProps={{ 'data-testid': `${ch}-consent-decision` }}
                  >
                    <MenuItem value="">
                      <em>Select decision...</em>
                    </MenuItem>
                    <MenuItem value="granted">Granted</MenuItem>
                    <MenuItem value="denied">Denied</MenuItem>
                  </Select>
                </FormControl>

                <TextField
                  size="small"
                  fullWidth
                  required
                  label="Consent Source"
                  placeholder="e.g. manual_signed_form, verified_email_reply, recorded_phone_call"
                  value={form.source}
                  onChange={(e) => updateField(ch, 'source', e.target.value)}
                  inputProps={{ 'data-testid': `${ch}-consent-source` }}
                />

                <TextField
                  size="small"
                  fullWidth
                  required
                  type="datetime-local"
                  label="Actual Consent Timestamp"
                  InputLabelProps={{ shrink: true }}
                  helperText="Enter the actual date & time consent was given or denied (never auto-filled)."
                  value={form.timestamp}
                  onChange={(e) => updateField(ch, 'timestamp', e.target.value)}
                  inputProps={{ 'data-testid': `${ch}-consent-timestamp` }}
                />

                <TextField
                  size="small"
                  fullWidth
                  required
                  label="Evidence Reference"
                  placeholder="e.g. form-id-123, ticket-456, email-msg-id, call-rec-id"
                  value={form.evidence_ref}
                  onChange={(e) => updateField(ch, 'evidence_ref', e.target.value)}
                  inputProps={{ 'data-testid': `${ch}-consent-evidence-ref` }}
                />

                <TextField
                  size="small"
                  fullWidth
                  multiline
                  minRows={2}
                  label="Evidence Notes (optional)"
                  placeholder="Factual notes supporting how and where consent was verified"
                  value={form.evidence_notes}
                  onChange={(e) => updateField(ch, 'evidence_notes', e.target.value)}
                  inputProps={{ 'data-testid': `${ch}-consent-evidence-notes` }}
                />

                <TextField
                  size="small"
                  fullWidth
                  required
                  multiline
                  minRows={2}
                  label="Permission Wording / Statement"
                  placeholder={`Exact ${meta.shortLabel} permission wording shown to or confirmed by the lead`}
                  value={form.permission_text}
                  onChange={(e) => updateField(ch, 'permission_text', e.target.value)}
                  inputProps={{ 'data-testid': `${ch}-consent-permission-text` }}
                />

                <TextField
                  size="small"
                  fullWidth
                  label="Recorded By (Operator)"
                  placeholder="Your name or operator email"
                  value={form.recorded_by}
                  onChange={(e) => updateField(ch, 'recorded_by', e.target.value)}
                  inputProps={{ 'data-testid': `${ch}-consent-recorded-by` }}
                />

                <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
                  <Chip
                    size="small"
                    label={`Scope: ${meta.scope}`}
                    sx={{ height: 20, fontSize: '0.62rem', color: colors.textMuted, bgcolor: 'rgba(0,0,0,0.25)' }}
                  />
                  <Box sx={{ display: 'flex', gap: 1 }}>
                    <Button
                      size="small"
                      disabled={submitting[ch]}
                      onClick={() => resetChannelForm(ch)}
                      sx={{ fontSize: '0.68rem', color: colors.textMuted }}
                    >
                      Clear
                    </Button>
                    <Button
                      type="submit"
                      size="small"
                      variant="contained"
                      disabled={submitting[ch]}
                      data-testid={`save-${ch}-consent-btn`}
                      sx={{
                        fontSize: '0.68rem',
                        fontWeight: 700,
                        bgcolor: colors.primary.main,
                        '&:hover': { bgcolor: colors.primary.dark },
                      }}
                    >
                      {submitting[ch] ? <CircularProgress size={14} color="inherit" /> : `Save ${meta.label}`}
                    </Button>
                  </Box>
                </Box>
              </Box>
            </Collapse>
          </Box>
        );
      })}

      <Divider sx={{ my: 1.5, borderColor: colors.borderGlow }} />

      {/* Explicit, Auditable Eligibility Reevaluation Action */}
      <Box data-testid="eligibility-reevaluate-section">
        <Typography
          variant="caption"
          sx={{ fontWeight: 800, color: colors.textMuted, letterSpacing: '0.06em', textTransform: 'uppercase', display: 'block', mb: 0.75 }}
        >
          ELIGIBILITY REEVALUATION (NO AUTO-SEND)
        </Typography>
        <Typography variant="caption" sx={{ display: 'block', color: colors.textSecondary, fontSize: '0.66rem', mb: 1, lineHeight: 1.45 }}>
          After recording valid permission, run an auditable reevaluation. Previously suppressed messages are preserved and never automatically resent or duplicated.
        </Typography>

        <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1, mb: 1 }}>
          <TextField
            size="small"
            fullWidth
            label="Requested By (optional)"
            placeholder="Operator name or email"
            value={reevalActor}
            onChange={(e) => setReevalActor(e.target.value)}
            inputProps={{ 'data-testid': 'reeval-actor' }}
          />
          <TextField
            size="small"
            fullWidth
            label="Reevaluation Reason (optional)"
            placeholder="e.g. Manual consent evidence verified"
            value={reevalReason}
            onChange={(e) => setReevalReason(e.target.value)}
            inputProps={{ 'data-testid': 'reeval-reason' }}
          />
        </Box>

        <Button
          fullWidth
          size="small"
          variant="outlined"
          startIcon={reevaluating ? <CircularProgress size={14} /> : <FactCheckIcon sx={{ fontSize: 16 }} />}
          disabled={reevaluating}
          onClick={handleReevaluate}
          data-testid="reevaluate-eligibility-btn"
          sx={{
            fontWeight: 700,
            fontSize: '0.72rem',
            borderColor: colors.primary.light,
            color: colors.primary.light,
            '&:hover': { bgcolor: 'rgba(99, 102, 241, 0.12)', borderColor: colors.primary.main },
          }}
        >
          {reevaluating ? 'Reevaluating...' : 'Reevaluate Eligibility'}
        </Button>

        {reevalError && (
          <Alert severity="error" sx={{ mt: 1, fontSize: '0.68rem' }}>
            {reevalError}
          </Alert>
        )}

        {reevalResult && (
          <Box
            data-testid="reevaluation-result"
            sx={{
              mt: 1.25,
              p: 1.1,
              borderRadius: 1.5,
              bgcolor: 'rgba(16, 185, 129, 0.08)',
              border: `1px solid ${colors.success.border}`,
            }}
          >
            <Typography variant="caption" sx={{ display: 'block', fontWeight: 800, color: colors.success.main, mb: 0.4 }}>
              Audit Log #{reevalResult.audit_log_id ?? '—'} • {reevalResult.request_id}
            </Typography>
            <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mb: 0.6 }}>
              Evaluated: {fmtDateTime(reevalResult.evaluated_at)}
            </Typography>
            {['email', 'whatsapp'].map((ch) => {
              const r = reevalResult[ch] || {};
              return (
                <Typography
                  key={ch}
                  variant="caption"
                  sx={{ display: 'block', fontFamily: 'monospace', fontSize: '0.64rem', color: colors.textPrimary, mt: 0.25 }}
                >
                  {ch.toUpperCase()}: {r.eligibility_status || 'UNKNOWN'} ({r.reason || '—'})
                  {typeof r.previously_suppressed_events === 'number' && r.previously_suppressed_events > 0
                    ? ` • ${r.previously_suppressed_events} suppressed preserved`
                    : ''}
                </Typography>
              );
            })}
            <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textSecondary, mt: 0.6 }}>
              Auto-resent: {reevalResult.auto_resent ? 'Yes' : 'No'} • Queued: {reevalResult.messages_queued ? 'Yes' : 'No'}
            </Typography>
          </Box>
        )}
      </Box>
    </GlassCard>
  );
}
