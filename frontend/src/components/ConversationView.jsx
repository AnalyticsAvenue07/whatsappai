import React, { useState, useEffect, useRef } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import {
  Box,
  Typography,
  IconButton,
  Button,
  Select,
  MenuItem,
  Chip,
  Grid,
  Avatar,
  CircularProgress,
  TextField,
} from '@mui/material';
import ArrowBackIcon from '@mui/icons-material/ArrowBack';
import SendIcon from '@mui/icons-material/Send';
import CheckCircleIcon from '@mui/icons-material/CheckCircle';
import CancelIcon from '@mui/icons-material/Cancel';
import SyncIcon from '@mui/icons-material/Sync';
import ErrorOutlineIcon from '@mui/icons-material/ErrorOutline';
import CloseIcon from '@mui/icons-material/Close';
import ContentCopyIcon from '@mui/icons-material/ContentCopy';
import HourglassEmptyIcon from '@mui/icons-material/HourglassEmpty';
import PauseCircleOutlineIcon from '@mui/icons-material/PauseCircleOutline';
import BlockIcon from '@mui/icons-material/Block';
import InfoOutlinedIcon from '@mui/icons-material/InfoOutlined';
import Dialog from '@mui/material/Dialog';
import DialogTitle from '@mui/material/DialogTitle';
import DialogContent from '@mui/material/DialogContent';
import DialogActions from '@mui/material/DialogActions';
import Tooltip from '@mui/material/Tooltip';
import { getLead, getLeadTimeline, getLeadConsentStatus, getLeadWorkflowStatus, recordLeadPermissions, generateAIResponse, sendWhatsAppMessage, updateLeadStatus, resendGreeting } from '../services/api';
import { websocketService } from '../services/websocket';
import toast from 'react-hot-toast';
import { colors } from '../theme/colors';

// Modular UI Components
import GlassCard from './ui/GlassCard';
import Breadcrumbs from './ui/Breadcrumbs';
import StatusBadge from './ui/StatusBadge';
import ErrorBoundary from './ErrorBoundary';
import { resolveChannelDisplayStatus } from '../utils/outreachStatus';

// ─── Inline Icons ────────────────────────────────────────────────────────────
const icons = {
  whatsapp: () => (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
      <path d="M17.472 14.382c-.297-.149-1.758-.867-2.03-.967-.273-.099-.471-.148-.67.15-.197.297-.767.966-.94 1.164-.173.199-.347.223-.644.075-.297-.15-1.255-.463-2.39-1.475-.883-.788-1.48-1.761-1.653-2.059-.173-.297-.018-.458.13-.606.134-.133.298-.347.446-.52.149-.174.198-.298.298-.497.099-.198.05-.371-.025-.52-.075-.149-.669-1.612-.916-2.207-.242-.579-.487-.5-.669-.51-.173-.008-.371-.01-.57-.01-.198 0-.52.074-.792.372-.272.297-1.04 1.016-1.04 2.479 0 1.462 1.065 2.875 1.213 3.074.149.198 2.096 3.2 5.077 4.487.709.306 1.262.489 1.694.625.712.227 1.36.195 1.871.118.571-.085 1.758-.719 2.006-1.413.248-.694.248-1.289.173-1.413-.074-.124-.272-.198-.57-.347z" />
    </svg>
  ),
  email: () => (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
      <path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z" />
      <polyline points="22,6 12,13 2,6" />
    </svg>
  ),
  crm: () => (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
      <path d="M18 8h1a4 4 0 0 1 0 8h-1" />
      <path d="M2 8h16v9a4 4 0 0 1-4 4H6a4 4 0 0 1-4-4V8z" />
    </svg>
  ),
  inbound: () => (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
      <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
    </svg>
  ),
  ai: () => (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
      <circle cx="12" cy="12" r="3" />
      <path d="M19.07 4.93a10 10 0 0 1 0 14.14M4.93 4.93a10 10 0 0 0 0 14.14" />
    </svg>
  ),
};

const ITEM_CONFIG = {
  WELCOME_WHATSAPP: { label: 'Welcome WhatsApp (Template)', color: '#10b981', Icon: icons.whatsapp },
  WELCOME_MESSAGE: { label: 'Welcome WhatsApp (Legacy Event)', color: '#10b981', Icon: icons.whatsapp },
  WELCOME_EMAIL: { label: 'Welcome Email', color: '#3b82f6', Icon: icons.email },
  CRM_NOTIFICATION: { label: 'CRM Group / Baileys', color: '#f59e0b', Icon: icons.crm },
  FOLLOW_UP: { label: 'WhatsApp Follow-Up (Text)', color: '#06b6d4', Icon: icons.whatsapp },
  INITIAL_5M: { label: '5m Follow-Up (Text)', color: '#06b6d4', Icon: icons.whatsapp },
  INITIAL_5M_TEXT: { label: '5m Follow-Up (Text)', color: '#06b6d4', Icon: icons.whatsapp },
  INITIAL_30M: { label: '30m Follow-Up (Text)', color: '#06b6d4', Icon: icons.whatsapp },
  INITIAL_30M_TEXT: { label: '30m Follow-Up (Text)', color: '#06b6d4', Icon: icons.whatsapp },
  INITIAL_1H: { label: '1h Follow-Up (Text)', color: '#06b6d4', Icon: icons.whatsapp },
  INITIAL_1H_TEXT: { label: '1h Follow-Up (Text)', color: '#06b6d4', Icon: icons.whatsapp },
  INITIAL_6H: { label: '6h Follow-Up (Text)', color: '#06b6d4', Icon: icons.whatsapp },
  INITIAL_6H_TEXT: { label: '6h Follow-Up (Text)', color: '#06b6d4', Icon: icons.whatsapp },
  INBOUND_WHATSAPP: { label: 'Customer Message', color: '#a78bfa', Icon: icons.inbound },
  OUTBOUND_WHATSAPP: { label: 'Outbound WhatsApp', color: '#10b981', Icon: icons.whatsapp },
  AI_RESPONSE: { label: 'AI Response Generated', color: '#94a3b8', Icon: icons.ai },
  STATUS_CHANGED: { label: 'Status Updated', color: '#ec4899', Icon: icons.crm },
  STATUS_EMAIL_QUEUED: { label: 'Status Email Queued', color: '#06b6d4', Icon: icons.email },
  STATUS_EMAIL_SENT: { label: 'Status Email Sent (SMTP Accepted)', color: '#10b981', Icon: icons.email },
  CONSULTATION_REQUESTED: { label: 'Consultation Requested', color: '#f59e0b', Icon: icons.crm },
  HUMAN_HANDOFF: { label: 'Human Handoff Triggered', color: '#ef4444', Icon: icons.crm },
};

const DEFAULT_STATUS_OPTIONS = [
  'Fresh',
  'Contacted',
  'Presentation Scheduled',
  'Presentation Done',
  'Follow-up Pending',
  'Call Not Picked',
  'Future Prospect',
  'Not Reachable',
  'Call Back Later',
  'Wrong Number',
  'Interested',
  'Hot',
  'Won',
  'Lost',
  'new',
  'qualified',
  'converted',
];

function fmtTime(ts) {
  if (!ts) return '';
  try {
    const d = new Date(ts);
    if (isNaN(d.getTime())) return '';
    return d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: true, timeZone: 'Asia/Kolkata' }) + ' IST';
  } catch {
    return '';
  }
}

function fmtDate(ts) {
  if (!ts) return 'Earlier Events';
  try {
    const d = new Date(ts);
    if (isNaN(d.getTime())) return 'Earlier Events';
    return d.toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'Asia/Kolkata' });
  } catch {
    return 'Earlier Events';
  }
}

function fmtDateTime(ts) {
  if (!ts) return '—';
  try {
    const d = new Date(ts);
    if (isNaN(d.getTime())) return '—';
    const dateStr = d.toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'Asia/Kolkata' });
    const timeStr = d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true, timeZone: 'Asia/Kolkata' });
    return `${dateStr} at ${timeStr} IST`;
  } catch {
    return '—';
  }
}

function getStatusStyle(rawStatus, providerStatus, queueState, channel, deliveredAt) {
  const status = (rawStatus || '').toUpperCase();
  const prov = (providerStatus || '').toLowerCase();
  const qState = (queueState || '').toUpperCase();
  const isEmail = String(channel || '').toLowerCase() === 'email';

  if (prov === 'read' || status === 'READ') {
    return {
      bg: 'rgba(59, 130, 246, 0.15)',
      color: '#60a5fa',
      border: 'rgba(59, 130, 246, 0.35)',
      label: 'Read',
    };
  }
  if (prov === 'delivered' || status === 'DELIVERED') {
    return {
      bg: colors.success.bg,
      color: colors.success.main,
      border: colors.success.border,
      label: 'Delivered',
    };
  }
  if (prov === 'accepted' || ['SENT', 'ACCEPTED', 'COMPLETED'].includes(status)) {
    const isUnconfirmedEmail = isEmail && !deliveredAt && status === 'SENT';
    return {
      bg: 'rgba(16, 185, 129, 0.12)',
      color: '#34d399',
      border: 'rgba(16, 185, 129, 0.3)',
      label: isUnconfirmedEmail ? 'Sent (SMTP Accepted)' : 'Sent',
    };
  }
  if (['FAILED', 'DEAD_LETTER'].includes(status)) {
    return {
      bg: colors.error.bg,
      color: colors.error.main,
      border: colors.error.border,
      label: status === 'DEAD_LETTER' ? 'Dead Letter (Permanent)' : 'Failed',
    };
  }
  if (['PROVIDER_RESTRICTED'].includes(status)) {
    return {
      bg: 'rgba(239, 68, 68, 0.15)',
      color: colors.error.light,
      border: 'rgba(239, 68, 68, 0.3)',
      label: 'Provider Restricted',
    };
  }
  if (['COOLDOWN'].includes(status)) {
    return {
      bg: colors.warning.bg,
      color: colors.warning.main,
      border: colors.warning.border,
      label: 'Cooldown Active',
    };
  }
  if (['DEFERRED_WINDOW_CLOSED'].includes(status)) {
    return {
      bg: colors.warning.bg,
      color: colors.warning.main,
      border: colors.warning.border,
      label: 'Waiting for WhatsApp session',
    };
  }
  if (['QUEUED', 'PROCESSING'].includes(status)) {
    if (qState === 'STALE_QUEUED') {
      return {
        bg: colors.warning.bg,
        color: colors.warning.main,
        border: colors.warning.border,
        label: 'Stale (Not in Queue)',
      };
    }
    if (qState === 'PROCESSING_ACTIVE' || status === 'PROCESSING') {
      return {
        bg: colors.info.bg,
        color: colors.info.main,
        border: colors.info.border,
        label: 'Processing',
      };
    }
    return {
      bg: colors.info.bg,
      color: colors.info.main,
      border: colors.info.border,
      label: qState === 'LIVE_QUEUED' || qState === 'LIVE_DURABLE_QUEUE' ? 'Queued (Waiting)' : 'Queued',
    };
  }
  if (['SCHEDULED', 'RETRYING'].includes(status)) {
    return {
      bg: colors.info.bg,
      color: colors.info.main,
      border: colors.info.border,
      label: status,
    };
  }
  if (['DEFERRED', 'PAUSED'].includes(status)) {
    return {
      bg: colors.warning.bg,
      color: colors.warning.main,
      border: colors.warning.border,
      label: status,
    };
  }
  if (['CANCELLED', 'SKIPPED', 'OPTED_OUT', 'SUPPRESSED'].includes(status)) {
    return {
      bg: 'rgba(255,255,255,0.06)',
      color: colors.textSecondary,
      border: 'rgba(255,255,255,0.15)',
      label: status,
    };
  }
  return {
    bg: 'rgba(255,255,255,0.06)',
    color: colors.textSecondary,
    border: 'rgba(255,255,255,0.12)',
    label: status || 'UNKNOWN',
  };
}

function formatCountdown(totalSeconds) {
  if (totalSeconds <= 0) return '0s';
  const h = Math.floor(totalSeconds / 3600);
  const m = Math.floor((totalSeconds % 3600) / 60);
  const s = totalSeconds % 60;
  if (h > 0) {
    return `${h}h ${m.toString().padStart(2, '0')}m ${s.toString().padStart(2, '0')}s`;
  }
  if (m > 0) {
    return `${m}m ${s.toString().padStart(2, '0')}s`;
  }
  return `${s}s`;
}

function ResendGreetingControl({ status, statusInfo, resending, onResend, onCooldownExpired }) {
  const errCode = statusInfo?.provider_error_code;
  const is131049 = errCode === 131049;

  const [secondsRemaining, setSecondsRemaining] = useState(() => {
    if (!statusInfo?.next_retry_at) return 0;
    try {
      const target = new Date(statusInfo.next_retry_at).getTime();
      const diff = Math.max(0, Math.floor((target - Date.now()) / 1000));
      return isNaN(diff) ? 0 : diff;
    } catch {
      return 0;
    }
  });

  useEffect(() => {
    if (!statusInfo?.next_retry_at) {
      setSecondsRemaining(0);
      return;
    }
    const updateCountdown = () => {
      try {
        const target = new Date(statusInfo.next_retry_at).getTime();
        const diff = Math.max(0, Math.floor((target - Date.now()) / 1000));
        const rem = isNaN(diff) ? 0 : diff;
        setSecondsRemaining(rem);
        if (rem === 0 && onCooldownExpired) {
          onCooldownExpired();
        }
      } catch {
        setSecondsRemaining(0);
      }
    };

    updateCountdown();
    const timer = setInterval(updateCountdown, 1000);
    return () => clearInterval(timer);
  }, [statusInfo?.next_retry_at]);

  const isCooldown = is131049 && secondsRemaining > 0;
  let nextRetryDate = null;
  if (statusInfo?.next_retry_at) {
    try {
      nextRetryDate = new Date(statusInfo.next_retry_at);
      if (isNaN(nextRetryDate.getTime())) nextRetryDate = null;
    } catch {
      nextRetryDate = null;
    }
  }

  // 1. SENDING state
  if (resending) {
    return (
      <Button
        size="small"
        variant="contained"
        disabled
        sx={{
          height: 20,
          fontSize: '0.62rem',
          fontWeight: 700,
          px: 1,
          minWidth: 0,
        }}
      >
        Sending...
      </Button>
    );
  }

  // 2. AWAITING DELIVERY state (HTTP 200 accepted, awaiting webhook delivery)
  if (['SENT', 'ACCEPTED'].includes(status) && !['DELIVERED', 'READ'].includes(status)) {
    return (
      <Chip
        size="small"
        icon={<SyncIcon sx={{ fontSize: '11px !important', color: `${colors.info.main} !important` }} />}
        label="Awaiting delivery..."
        sx={{
          height: 20,
          fontSize: '0.62rem',
          fontWeight: 700,
          bgcolor: colors.info.bg,
          color: colors.info.main,
          border: `1px solid ${colors.info.border}`,
        }}
      />
    );
  }

  // 3. DELIVERED / READ state
  if (['DELIVERED', 'READ'].includes(status)) {
    return null;
  }

  // 4. FAILED / DEAD_LETTER states
  if (['FAILED', 'DEAD_LETTER'].includes(status)) {
    // 4a. 131049 with active cooldown (COOLDOWN / PROVIDER_RESTRICTED)
    if (is131049 && isCooldown) {
      return (
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, flexWrap: 'wrap' }}>
          <Tooltip title={nextRetryDate ? `Meta restriction active until ${fmtDateTime(nextRetryDate)}` : 'Meta delivery temporarily restricted (24h cooldown)'}>
            <Chip
              size="small"
              icon={<BlockIcon sx={{ fontSize: '11px !important', color: `${colors.warning.main} !important` }} />}
              label={`Meta restriction (${formatCountdown(secondsRemaining)})`}
              sx={{
                height: 20,
                fontSize: '0.62rem',
                fontWeight: 700,
                bgcolor: colors.warning.bg,
                color: colors.warning.main,
                border: `1px solid ${colors.warning.border}`,
              }}
            />
          </Tooltip>
          <Tooltip title={`Cooldown in progress. Retry available in ${formatCountdown(secondsRemaining)}`}>
            <span>
              <Button
                size="small"
                variant="outlined"
                disabled
                sx={{
                  height: 20,
                  fontSize: '0.62rem',
                  fontWeight: 700,
                  color: colors.textMuted,
                  borderColor: 'rgba(255,255,255,0.15)',
                  px: 0.75,
                  minWidth: 0,
                }}
              >
                Retry ({formatCountdown(secondsRemaining)})
              </Button>
            </span>
          </Tooltip>
          <WhyButton errorCode={131049} nextRetryAt={statusInfo?.next_retry_at} secondsRemaining={secondsRemaining} />
        </Box>
      );
    }

    // 4b. 131049 with cooldown expired (AVAILABLE state)
    if (is131049 && !isCooldown) {
      return (
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5 }}>
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={(e) => {
              e.stopPropagation();
              onResend && onResend();
            }}
            sx={{
              height: 20,
              fontSize: '0.62rem',
              fontWeight: 700,
              px: 1,
              minWidth: 0,
              bgcolor: colors.primary.main,
              '&:hover': {
                bgcolor: colors.primary.dark,
              },
            }}
          >
            Resend Welcome Greeting
          </Button>
          <WhyButton errorCode={131049} nextRetryAt={statusInfo?.next_retry_at} secondsRemaining={0} />
        </Box>
      );
    }

    // 4c. Permanent non-retryable provider error (e.g. 131026, 131030, 133010)
    if (statusInfo?.retryable === false || [131026, 131030, 133010].includes(errCode)) {
      return (
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5 }}>
          <Chip
            size="small"
            icon={<BlockIcon sx={{ fontSize: '11px !important', color: `${colors.error.light} !important` }} />}
            label={`Meta restricted (Error ${errCode || 'permanent'})`}
            sx={{
              height: 20,
              fontSize: '0.62rem',
              fontWeight: 700,
              bgcolor: 'rgba(239, 68, 68, 0.15)',
              color: colors.error.light,
              border: '1px solid rgba(239, 68, 68, 0.3)',
            }}
          />
          <WhyButton errorCode={errCode || 'permanent'} />
        </Box>
      );
    }

    // 4d. Normal retryable failure (AVAILABLE state)
    if (onResend) {
      return (
        <Button
          size="small"
          variant="outlined"
          onClick={(e) => {
            e.stopPropagation();
            onResend();
          }}
          sx={{
            height: 20,
            fontSize: '0.62rem',
            fontWeight: 700,
            color: colors.primary.light,
            borderColor: colors.borderGlow,
            px: 0.75,
            minWidth: 0,
            '&:hover': {
              borderColor: colors.primary.main,
              bgcolor: 'rgba(99, 102, 241, 0.1)',
            },
          }}
        >
          Resend Welcome Greeting
        </Button>
      );
    }
  }

  return null;
}

function OutreachBadge({ statusInfo, fallbackSent, fallbackStatus, consentInfo, lead, label, onResend, resending, onCooldownExpired }) {
  const isEmailLabel = label === 'Welcome Email';
  const isWaLabel = label === 'Welcome WhatsApp';
  const channelKey = isEmailLabel ? 'email' : (isWaLabel ? 'whatsapp' : 'crm_group');
  const resolved = resolveChannelDisplayStatus(channelKey, statusInfo, {
    fallbackSent,
    fallbackStatus,
    consentInfo,
    lead,
  });
  const status = resolved.status;
  const displayLabel = resolved.label;
  const detailReason = resolved.reason;
  const isStaleQueued = resolved.isStaleQueued;
  
  let icon = <HourglassEmptyIcon sx={{ fontSize: '14px !important' }} />;
  let bgColor = 'rgba(255,255,255,0.05)';
  let textColor = colors.textMuted;
  let borderColor = 'rgba(255,255,255,0.1)';

  if (resolved.category === 'read') {
    icon = <CheckCircleIcon sx={{ fontSize: '14px !important' }} />;
    bgColor = 'rgba(59, 130, 246, 0.15)';
    textColor = '#60a5fa';
    borderColor = 'rgba(59, 130, 246, 0.35)';
  } else if (resolved.category === 'delivered') {
    icon = <CheckCircleIcon sx={{ fontSize: '14px !important' }} />;
    bgColor = colors.success.bg;
    textColor = colors.success.main;
    borderColor = colors.success.border;
  } else if (resolved.category === 'sent') {
    icon = <CheckCircleIcon sx={{ fontSize: '14px !important' }} />;
    bgColor = 'rgba(16, 185, 129, 0.12)';
    textColor = '#34d399';
    borderColor = 'rgba(16, 185, 129, 0.3)';
  } else if (resolved.isFailed || ['FAILED', 'DEAD_LETTER', 'UNCERTAIN_TIMEOUT'].includes(status)) {
    icon = <CancelIcon sx={{ fontSize: '14px !important' }} />;
    bgColor = colors.error.bg;
    textColor = colors.error.main;
    borderColor = colors.error.border;
  } else if (isStaleQueued) {
    icon = <PauseCircleOutlineIcon sx={{ fontSize: '14px !important' }} />;
    bgColor = colors.warning.bg;
    textColor = colors.warning.main;
    borderColor = colors.warning.border;
  } else if (resolved.category === 'queued' || ['QUEUED', 'PROCESSING', 'SCHEDULED', 'RETRYING', 'RETRY_QUEUED'].includes(status)) {
    icon = <SyncIcon sx={{ fontSize: '14px !important' }} />;
    bgColor = colors.info.bg;
    textColor = colors.info.main;
    borderColor = colors.info.border;
  } else if (['DEFERRED', 'PAUSED', 'DEFERRED_WINDOW_CLOSED', 'COOLDOWN'].includes(status)) {
    icon = <PauseCircleOutlineIcon sx={{ fontSize: '14px !important' }} />;
    bgColor = colors.warning.bg;
    textColor = colors.warning.main;
    borderColor = colors.warning.border;
  } else if (resolved.isSuppressed || ['SKIPPED', 'SKIPPED_OPT_OUT', 'SKIPPED_HISTORICAL', 'OPTED_OUT', 'CANCELLED', 'SUPPRESSED'].includes(status)) {
    icon = <BlockIcon sx={{ fontSize: '14px !important' }} />;
    bgColor = colors.warning.bg;
    textColor = colors.warning.main;
    borderColor = colors.warning.border;
  }

  return (
    <Box
      sx={{
        display: 'flex',
        flexDirection: 'column',
        gap: 0.6,
        p: 1.1,
        borderRadius: 2,
        bgcolor: bgColor,
        border: `1px solid ${borderColor}`,
      }}
    >
      <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 1 }}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
          {icon}
          <Typography variant="body2" sx={{ fontWeight: 700, fontSize: '0.78rem', color: textColor }}>
            {label}
          </Typography>
        </Box>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
          <Chip
            size="small"
            label={displayLabel}
            sx={{
              height: 19,
              fontSize: '0.62rem',
              fontWeight: 800,
              bgcolor: 'rgba(0,0,0,0.35)',
              color: textColor,
              border: `1px solid ${borderColor}`,
            }}
          />
          {label === 'Welcome WhatsApp' && (
            <ResendGreetingControl
              status={status}
              statusInfo={statusInfo}
              resending={resending}
              onResend={onResend}
              onCooldownExpired={onCooldownExpired}
            />
          )}
        </Box>
      </Box>
      {detailReason && (resolved.isSuppressed || resolved.isFailed) && (
        <Typography
          variant="caption"
          sx={{
            fontSize: '0.66rem',
            color: textColor,
            opacity: 0.92,
            wordBreak: 'break-word',
          }}
        >
          {consentInfo?.awaiting_permission || consentInfo?.channel_state === 'AWAITING_PERMISSION'
            ? `Awaiting Permission: ${resolved.actionableReason || detailReason}`
            : resolved.isSuppressed
            ? `Suppressed: ${resolved.actionableReason || detailReason}`
            : `Failure: ${resolved.actionableReason || detailReason}`}
          {statusInfo?.provider_error_code ? ` (Meta ${statusInfo.provider_error_code})` : ''}
        </Typography>
      )}
      {(statusInfo?.wamid || statusInfo?.meta_message_id) && (
        <Typography
          variant="caption"
          sx={{ fontFamily: 'monospace', fontSize: '0.62rem', color: colors.textMuted, wordBreak: 'break-all' }}
        >
          {isWaLabel ? 'Meta ID' : 'Message ID'}: {statusInfo.wamid || statusInfo.meta_message_id}
        </Typography>
      )}
      {isWaLabel && statusInfo?.template_name && (
        <Typography
          variant="caption"
          sx={{ fontSize: '0.62rem', color: colors.textMuted }}
        >
          Template: {statusInfo.template_name}
        </Typography>
      )}
      {statusInfo?.scheduled_at && !statusInfo?.sent_at && !statusInfo?.delivered_at && (resolved.category === 'queued' || status === 'SCHEDULED') && (
        <Typography
          variant="caption"
          sx={{ fontSize: '0.62rem', color: colors.textMuted }}
        >
          Scheduled: {fmtDateTime(statusInfo.scheduled_at)}
        </Typography>
      )}
      {statusInfo?.sent_at && ['sent', 'delivered', 'read'].includes(resolved.category) && (
        <Typography
          variant="caption"
          sx={{ fontSize: '0.62rem', color: colors.textMuted }}
        >
          {isEmailLabel && !statusInfo?.delivered_at
            ? 'SMTP Accepted (Awaiting delivery confirmation)'
            : isWaLabel && !statusInfo?.delivered_at
            ? 'Meta Accepted (Awaiting delivery confirmation)'
            : 'Sent / Accepted'}
          : {fmtDateTime(statusInfo.sent_at)}
        </Typography>
      )}
      {statusInfo?.delivered_at && (
        <Typography
          variant="caption"
          sx={{ fontSize: '0.62rem', color: colors.success.main }}
        >
          Delivered: {fmtDateTime(statusInfo.delivered_at)}
        </Typography>
      )}
      {statusInfo?.read_at && (
        <Typography
          variant="caption"
          sx={{ fontSize: '0.62rem', color: '#60a5fa' }}
        >
          Read: {fmtDateTime(statusInfo.read_at)}
        </Typography>
      )}
      {(resolved.isFailed || status === 'RETRY_QUEUED' || (!['sent', 'delivered', 'read'].includes(resolved.category) && (statusInfo?.last_attempted_at || statusInfo?.timestamp))) && (statusInfo?.last_attempted_at || statusInfo?.timestamp) && (
        <Typography
          variant="caption"
          sx={{ fontSize: '0.62rem', color: colors.textMuted }}
        >
          Last Attempted: {fmtDateTime(statusInfo.last_attempted_at || statusInfo.timestamp)}
        </Typography>
      )}
    </Box>
  );
}

function WhyButton({ errorCode, nextRetryAt, secondsRemaining }) {
  const [open, setOpen] = useState(false);
  const codeNum = Number(errorCode);

  let dialogTitle = "Meta Account-Level Restriction on Recipient (Not a System Failure)";
  let badgeTitle = `⚠️ Recipient Delivery Suppressed by Meta WhatsApp (Error ${errorCode})`;
  let badgeColor = colors.warning.main;
  let badgeBg = 'rgba(245, 158, 11, 0.12)';
  let badgeBorder = 'rgba(245, 158, 11, 0.3)';
  let descriptionText = "This is NOT an error or bug in our application, server, or CRM system. Meta Cloud API has enforced a per-recipient account-level restriction directly on this customer's phone number.";
  let detailText = "To protect WhatsApp ecosystem quality and prevent unwanted commercial messaging, Meta blocks business templates to numbers with low engagement history or recipient-level restrictions. Repeatedly clicking 'Resend' will not bypass Meta's platform controls and would degrade our WhatsApp Business Account quality rating.";
  let operatorTips = [
    "Do not try to force resend while cooldown is active. Wait until the timer reaches zero.",
    "If the candidate replies or messages first on WhatsApp, Meta immediately opens the 24-hour customer service window, and messaging will work immediately.",
  ];

  if (codeNum === 130472) {
    dialogTitle = "Recipient Experiment Restriction (Meta Error 130472)";
    badgeTitle = "🧪 Phone Number Part of a Meta Experiment (Error 130472)";
    badgeColor = colors.warning.main;
    badgeBg = 'rgba(245, 158, 11, 0.12)';
    badgeBorder = 'rgba(245, 158, 11, 0.3)';
    descriptionText = "Meta reported that this recipient's phone number is part of a Meta experiment and cannot receive this marketing template message.";
    detailText = "Automated retries are blocked for this restriction to avoid degrading account quality. This is a Meta-side recipient restriction, not a CRM bug.";
    operatorTips = [
      "Do not blindly retry sending this template to this number.",
      "Follow up via Welcome Email or phone call instead.",
    ];
  } else if (codeNum === 131026) {
    dialogTitle = "Recipient Phone Number Not on WhatsApp (Error 131026)";
    badgeTitle = "🚫 Number Not Registered on WhatsApp (Error 131026)";
    badgeColor = colors.error.light;
    badgeBg = 'rgba(239, 68, 68, 0.15)';
    badgeBorder = 'rgba(239, 68, 68, 0.3)';
    descriptionText = "Meta reported error 131026: The recipient's phone number is not registered on WhatsApp or the device cannot receive WhatsApp messages. This is a permanent recipient status.";
    detailText = "Zero spam retry policy is enforced. The application has marked this lead's WhatsApp status as Failed and stopped automated retry attempts. The record is permanently preserved.";
    operatorTips = [
      "Verify the candidate's phone number and country code in TeleCRM.",
      "Reach out via phone call or welcome email instead of WhatsApp.",
    ];
  } else if (codeNum === 132001) {
    dialogTitle = "Meta Template Configuration Notice (Error 132001)";
    badgeTitle = "⚠️ Meta Template Translation Missing (Error 132001)";
    badgeColor = colors.info.main;
    badgeBg = colors.info.bg;
    badgeBorder = colors.info.border;
    descriptionText = "Meta reported error 132001: The template name does not exist or translation is missing in Meta Business Manager. This is a template configuration issue, NOT a candidate phone number issue.";
    detailText = "The recipient's phone number is healthy and eligible. Automated campaign reconciliation resolves the canonical template through MetaTemplateRegistry to prevent message drops.";
    operatorTips = [
      "Ensure templates in Meta Business Manager are approved in 'en_US' language.",
      "The system automatically routes through approved template aliases.",
    ];
  }

  return (
    <>
      <Button
        size="small"
        onClick={(e) => {
          e.stopPropagation();
          setOpen(true);
        }}
        sx={{
          height: 20,
          fontSize: '0.62rem',
          fontWeight: 700,
          color: colors.textSecondary,
          textDecoration: 'underline',
          minWidth: 0,
          p: 0.25,
          '&:hover': { color: colors.textPrimary },
        }}
      >
        Why?
      </Button>
      <Dialog open={open} onClose={() => setOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle sx={{ display: 'flex', alignItems: 'center', gap: 1, color: badgeColor, fontSize: '0.98rem', fontWeight: 700 }}>
          <BlockIcon sx={{ fontSize: 20 }} />
          {dialogTitle}
        </DialogTitle>
        <DialogContent sx={{ display: 'flex', flexDirection: 'column', gap: 1.5, pt: 1 }}>
          <Box sx={{ p: 1.5, borderRadius: 1.5, bgcolor: badgeBg, border: `1px solid ${badgeBorder}` }}>
            <Typography variant="body2" sx={{ color: badgeColor, fontWeight: 700, mb: 0.5 }}>
              {badgeTitle}
            </Typography>
            <Typography variant="body2" sx={{ color: colors.textPrimary, fontSize: '0.82rem', lineHeight: 1.6 }}>
              {descriptionText}
            </Typography>
          </Box>

          <Typography variant="caption" sx={{ color: colors.textSecondary, display: 'block', lineHeight: 1.7, fontSize: '0.78rem' }}>
            {detailText}
          </Typography>

          {nextRetryAt && codeNum === 131049 && (
            <Box sx={{ p: 1.2, borderRadius: 1.5, bgcolor: 'rgba(255,255,255,0.04)', border: '1px solid rgba(255,255,255,0.08)' }}>
              <Typography variant="caption" sx={{ color: colors.textPrimary, display: 'block', fontWeight: 600 }}>
                Mandatory Safety Cooldown:
              </Typography>
              <Typography variant="caption" sx={{ color: secondsRemaining > 0 ? colors.warning.main : colors.success.main, display: 'block', fontWeight: 700 }}>
                {secondsRemaining > 0 
                  ? `Active countdown: ${formatCountdown(secondsRemaining)} remaining (Available at ${fmtDateTime(nextRetryAt)})`
                  : `Cooldown expired at ${fmtDateTime(nextRetryAt)}. Exactly one controlled retry is now available.`}
              </Typography>
            </Box>
          )}

          <Box sx={{ p: 1.2, borderRadius: 1.5, bgcolor: colors.info.bg, border: `1px solid ${colors.info.border}` }}>
            <Typography variant="caption" sx={{ color: colors.info.main, display: 'block', fontWeight: 600 }}>
              💡 What should operators do?
            </Typography>
            <Typography variant="caption" sx={{ color: colors.textSecondary, display: 'block', mt: 0.5, lineHeight: 1.5 }}>
              {operatorTips.map((tip, idx) => (
                <span key={idx} style={{ display: 'block', marginBottom: 4 }}>
                  {idx + 1}. {tip}
                </span>
              ))}
            </Typography>
          </Box>
        </DialogContent>
        <DialogActions sx={{ p: 2 }}>
          <Button size="small" variant="contained" onClick={() => setOpen(false)}>Understood</Button>
        </DialogActions>
      </Dialog>
    </>
  );
}


function TimelineItem({ item, onClick }) {
  if (!item) return null;
  const itemType = item.item_type || 'AI_RESPONSE';
  const cfg = ITEM_CONFIG[itemType] || { label: itemType, color: colors.textMuted, Icon: icons.ai };
  const Icon = cfg.Icon || icons.ai;
  const stStyle = getStatusStyle(item.delivery_status, item.provider_status, item.queue_state, item.channel, item.delivered_at);

  return (
    <Box sx={{ display: 'flex', gap: 2, py: 1.5, position: 'relative' }}>
      <Box sx={{ display: 'flex', flexDirection: 'column', alignItems: 'center', minWidth: 36 }}>
        <Box
          sx={{
            width: 36,
            height: 36,
            borderRadius: '50%',
            bgcolor: 'rgba(15, 23, 42, 0.9)',
            border: `2px solid ${cfg.color || colors.primary.main}`,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            color: cfg.color || colors.primary.main,
            zIndex: 1,
          }}
        >
          {typeof Icon === 'function' ? <Icon /> : null}
        </Box>
        <Box sx={{ width: 2, flex: 1, bgcolor: colors.borderGlow, minHeight: 16, mt: 0.5 }} />
      </Box>

      <Box
        onClick={onClick}
        sx={{
          flex: 1,
          bgcolor: 'rgba(15, 23, 42, 0.65)',
          border: `1px solid ${colors.borderGlow}`,
          borderLeft: `3px solid ${cfg.color || colors.primary.main}`,
          borderRadius: 2.5,
          p: 1.75,
          cursor: 'pointer',
          transition: 'all 0.2s ease-in-out',
          '&:hover': {
            transform: 'translateX(3px)',
            borderColor: cfg.color || colors.primary.light,
            boxShadow: '0 4px 20px rgba(0,0,0,0.4)',
            bgcolor: 'rgba(30, 41, 59, 0.75)',
          },
        }}
      >
        <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <Typography variant="subtitle2" sx={{ fontWeight: 700, color: cfg.color || colors.textPrimary, fontSize: '0.85rem' }}>
              {cfg.label || itemType}
            </Typography>
            {itemType.startsWith('INITIAL_') || item.transport_mode === 'text' ? (
              <Chip
                size="small"
                label="Plain Text"
                sx={{
                  height: 16,
                  fontSize: '0.6rem',
                  fontWeight: 600,
                  bgcolor: 'rgba(56, 189, 248, 0.12)',
                  color: '#38bdf8',
                  border: '1px solid rgba(56, 189, 248, 0.25)',
                }}
              />
            ) : Boolean(item.template_name && item.template_name !== 'manual' && item.template_name !== 'none') ? (
              <Chip
                size="small"
                label={item.template_name}
                sx={{
                  height: 16,
                  fontSize: '0.6rem',
                  fontWeight: 600,
                  bgcolor: 'rgba(255,255,255,0.05)',
                  color: colors.textMuted,
                }}
              />
            ) : null}
          </Box>
          <Typography variant="caption" sx={{ color: colors.textMuted }}>
            {fmtTime(item.timestamp)}
          </Typography>
        </Box>

        {item.recipient && (
          <Typography variant="caption" sx={{ color: colors.textMuted, display: 'block', mt: 0.5 }}>
            → {item.recipient}
          </Typography>
        )}
        {item.subject && (
          <Typography variant="caption" sx={{ color: colors.textSecondary, display: 'block', mt: 0.5 }}>
            Subject: {item.subject}
          </Typography>
        )}
        {item.message && (
          <Typography
            variant="body2"
            sx={{
              color: colors.textPrimary,
              mt: 1,
              fontSize: '0.85rem',
              lineHeight: 1.5,
              whiteSpace: 'pre-line',
            }}
          >
            {item.message}
          </Typography>
        )}
        {item.intended_at && item.scheduled_at && item.intended_at !== item.scheduled_at && (
          <Box sx={{ mt: 0.5, p: 0.75, borderRadius: 1, bgcolor: 'rgba(245, 158, 11, 0.08)', border: '1px solid rgba(245, 158, 11, 0.2)' }}>
            <Typography variant="caption" sx={{ color: '#fbbf24', display: 'block', fontSize: '0.7rem', fontWeight: 600 }}>
              Original target: {fmtTime(item.intended_at)} • Next valid slot: {fmtTime(item.scheduled_at)}
            </Typography>
            <Typography variant="caption" sx={{ color: colors.textMuted, display: 'block', fontSize: '0.65rem' }}>
              Reason: Outside business hours
            </Typography>
          </Box>
        )}

        <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mt: 1 }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            {item.delivery_status && (
              <Chip
                size="small"
                label={stStyle.label}
                sx={{
                  height: 18,
                  fontSize: '0.65rem',
                  fontWeight: 700,
                  bgcolor: stStyle.bg,
                  color: stStyle.color,
                  border: `1px solid ${stStyle.border}`,
                }}
              />
            )}
            {item.failure_reason && (
              <Chip
                size="small"
                icon={<ErrorOutlineIcon sx={{ fontSize: '12px !important', color: `${colors.error.main} !important` }} />}
                label={item.failure_reason.length > 30 ? `${item.failure_reason.substring(0, 30)}...` : item.failure_reason}
                sx={{
                  height: 18,
                  fontSize: '0.62rem',
                  fontWeight: 600,
                  bgcolor: colors.error.bg,
                  color: colors.error.main,
                  border: `1px solid ${colors.error.border}`,
                }}
              />
            )}
          </Box>
          <Typography variant="caption" sx={{ color: colors.primary.light, fontSize: '0.68rem', fontWeight: 600 }}>
            View details →
          </Typography>
        </Box>
      </Box>
    </Box>
  );
}

// ─── Full Message Viewer Modal ───────────────────────────────────────────────
function MessageDetailModal({ item, open, onClose, lead, onResend, resending, onCooldownExpired }) {
  if (!item) return null;
  const itemType = item.item_type || 'MESSAGE';
  const cfg = ITEM_CONFIG[itemType] || { label: itemType, color: colors.textMuted };
  const stStyle = getStatusStyle(item.delivery_status, item.provider_status, item.queue_state, item.channel, item.delivered_at);

  const handleCopy = () => {
    if (item.message) {
      navigator.clipboard.writeText(item.message);
      toast.success('Message copied to clipboard');
    }
  };

  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth="md"
      fullWidth
      PaperProps={{
        sx: {
          bgcolor: 'rgba(15, 23, 42, 0.95)',
          backdropFilter: 'blur(16px)',
          border: `1px solid ${colors.borderGlow}`,
          borderRadius: 3,
          color: colors.textPrimary,
          p: 1,
        },
      }}
    >
      <DialogTitle sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', pb: 1 }}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
          <Typography variant="h6" sx={{ fontWeight: 800, color: cfg.color || colors.textPrimary }}>
            {cfg.label || itemType}
          </Typography>
          {item.delivery_status && (
            <Chip
              size="small"
              label={stStyle.label}
              sx={{
                height: 22,
                fontSize: '0.7rem',
                fontWeight: 800,
                bgcolor: stStyle.bg,
                color: stStyle.color,
                border: `1px solid ${stStyle.border}`,
              }}
            />
          )}
        </Box>
        <IconButton onClick={onClose} size="small" sx={{ color: colors.textMuted }}>
          <CloseIcon />
        </IconButton>
      </DialogTitle>

      <DialogContent dividers sx={{ borderColor: colors.borderGlow, display: 'flex', flexDirection: 'column', gap: 2.5 }}>
        {/* Metadata Grid */}
        <Grid container spacing={2}>
          <Grid item xs={12} sm={6}>
            <Box sx={{ p: 1.5, borderRadius: 2, bgcolor: 'rgba(0,0,0,0.3)', border: `1px solid ${colors.borderGlow}` }}>
              <Typography variant="caption" sx={{ color: colors.textMuted, display: 'block', fontWeight: 700, mb: 0.5 }}>
                RECIPIENT / CHANNEL
              </Typography>
              <Typography variant="body2" sx={{ fontWeight: 600 }}>
                {item.recipient || lead?.phone || lead?.email || 'N/A'}
              </Typography>
              <Typography variant="caption" sx={{ color: colors.textSecondary }}>
                Channel: {item.channel === 'crm_group' ? 'CRM GROUP / BAILEYS' : (item.channel ? item.channel.toUpperCase() : 'N/A')} ({item.direction || 'outbound'})
              </Typography>
            </Box>
          </Grid>

          <Grid item xs={12} sm={6}>
            <Box sx={{ p: 1.5, borderRadius: 2, bgcolor: 'rgba(0,0,0,0.3)', border: `1px solid ${colors.borderGlow}` }}>
              <Typography variant="caption" sx={{ color: colors.textMuted, display: 'block', fontWeight: 700, mb: 0.5 }}>
                PROVIDER STATUS & LIFECYCLE
              </Typography>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 0.5 }}>
                <Chip
                  size="small"
                  label={item.provider_status ? `Provider: ${item.provider_status.toUpperCase()}` : `Status: ${stStyle.label}`}
                  sx={{
                    height: 20,
                    fontSize: '0.65rem',
                    fontWeight: 700,
                    bgcolor: stStyle.bg,
                    color: stStyle.color,
                    border: `1px solid ${stStyle.border}`,
                  }}
                />
              </Box>
              <Typography variant="caption" sx={{ color: colors.textSecondary, display: 'block' }}>
                {item.queue_state === 'STALE_QUEUED' ? 'Created (Not in Queue)' : 'Created / Enqueued'}: {fmtDateTime(item.timestamp)}
              </Typography>
              {item.sent_at && (
                <Typography variant="caption" sx={{ color: colors.textSecondary, display: 'block' }}>
                  {item.channel === 'email' && !item.delivered_at ? 'Sent (SMTP Accepted — Delivery Unconfirmed)' : 'Sent / Accepted'}: {fmtDateTime(item.sent_at)}
                </Typography>
              )}
              {item.delivered_at && (
                <Typography variant="caption" sx={{ color: colors.success.main, display: 'block', fontWeight: 600 }}>
                  Delivered: {fmtDateTime(item.delivered_at)}
                </Typography>
              )}
              {item.read_at && (
                <Typography variant="caption" sx={{ color: '#60a5fa', display: 'block', fontWeight: 600 }}>
                  Read: {fmtDateTime(item.read_at)}
                </Typography>
              )}
              {item.failure_timestamp && (
                <Typography variant="caption" sx={{ color: colors.error.main, display: 'block', fontWeight: 600 }}>
                  Failed: {fmtDateTime(item.failure_timestamp)}
                </Typography>
              )}
            </Box>
          </Grid>

          {item.wamid && (
            <Grid item xs={12}>
              <Box sx={{ p: 1.5, borderRadius: 2, bgcolor: 'rgba(0,0,0,0.3)', border: `1px solid ${colors.borderGlow}`, display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                <Box>
                  <Typography variant="caption" sx={{ color: colors.textMuted, display: 'block', fontWeight: 700 }}>
                    META WAMID / MESSAGE ID
                  </Typography>
                  <Typography variant="body2" sx={{ fontFamily: 'monospace', fontSize: '0.8rem', color: colors.info.light }}>
                    {item.wamid}
                  </Typography>
                </Box>
                <Tooltip title="Copy WAMID">
                  <IconButton size="small" onClick={() => { navigator.clipboard.writeText(item.wamid); toast.success('WAMID copied'); }}>
                    <ContentCopyIcon sx={{ fontSize: 16 }} />
                  </IconButton>
                </Tooltip>
              </Box>
            </Grid>
          )}

          {Boolean(item.intended_at || item.scheduled_at || item.next_eligible_check_at) && (
            <Grid item xs={12}>
              <Box sx={{ p: 1.5, borderRadius: 2, bgcolor: 'rgba(0,0,0,0.3)', border: `1px solid ${colors.borderGlow}` }}>
                <Typography variant="caption" sx={{ color: colors.textMuted, display: 'block', fontWeight: 700, mb: 0.5 }}>
                  SCHEDULE TIMING & BUSINESS HOURS (ASIA/KOLKATA)
                </Typography>
                {item.intended_at && (
                  <Typography variant="caption" sx={{ color: colors.textSecondary, display: 'block' }}>
                    Intended Dispatch: {fmtDateTime(item.intended_at)}
                  </Typography>
                )}
                {item.scheduled_at && (
                  <Typography variant="caption" sx={{ color: colors.textSecondary, display: 'block' }}>
                    Scheduled Slot: {fmtDateTime(item.scheduled_at)}
                  </Typography>
                )}
                {item.next_eligible_check_at && (
                  <Typography variant="caption" sx={{ color: colors.info.main, display: 'block' }}>
                    Next Evaluation: {fmtDateTime(item.next_eligible_check_at)}
                  </Typography>
                )}
                {item.defer_reason && (
                  <Typography variant="caption" sx={{ color: colors.warning.main, display: 'block' }}>
                    Defer Reason: {item.defer_reason}
                  </Typography>
                )}
              </Box>
            </Grid>
          )}

          {Boolean(item.template_name && item.template_name !== 'manual' && item.template_name !== 'none') && !itemType.startsWith('INITIAL_') && item.transport_mode !== 'text' ? (
            <Grid item xs={12}>
              <Box sx={{ p: 1.5, borderRadius: 2, bgcolor: 'rgba(0,0,0,0.3)', border: `1px solid ${colors.borderGlow}` }}>
                <Typography variant="caption" sx={{ color: colors.textMuted, display: 'block', fontWeight: 700, mb: 0.5 }}>
                  META TEMPLATE DETAILS
                </Typography>
                <Typography variant="body2" sx={{ fontWeight: 600, color: colors.primary.light }}>
                  Template: {item.template_name}
                </Typography>
                {item.template_params && Array.isArray(item.template_params) && item.template_params.length > 0 && (
                  <Box sx={{ mt: 1, display: 'flex', flexWrap: 'wrap', gap: 0.75 }}>
                    {item.template_params.map((p, idx) => (
                      <Chip
                        key={idx}
                        size="small"
                        label={`{{${idx + 1}}}: ${p}`}
                        sx={{
                          height: 20,
                          fontSize: '0.65rem',
                          bgcolor: 'rgba(255,255,255,0.06)',
                          color: colors.textPrimary,
                          border: `1px solid ${colors.borderGlow}`,
                        }}
                      />
                    ))}
                  </Box>
                )}
              </Box>
            </Grid>
          ) : item.channel === 'whatsapp' ? (
            <Grid item xs={12}>
              <Box sx={{ p: 1.5, borderRadius: 2, bgcolor: 'rgba(0,0,0,0.3)', border: `1px solid ${colors.borderGlow}` }}>
                <Typography variant="caption" sx={{ color: colors.textMuted, display: 'block', fontWeight: 700, mb: 0.5 }}>
                  MESSAGE TRANSPORT
                </Typography>
                <Typography variant="body2" sx={{ fontWeight: 600, color: '#06b6d4' }}>
                  Plain Text WhatsApp Message (No Meta Template)
                </Typography>
              </Box>
            </Grid>
          ) : null}

          {(item.suppression_reason || item.failure_reason || item.provider_error_code || item.provider_error_message) && (
            <Grid item xs={12}>
              {['SUPPRESSED', 'OPTED_OUT', 'SKIPPED', 'SKIPPED_HISTORICAL'].includes(String(item.delivery_status || '').toUpperCase()) ? (
                <Box sx={{ p: 1.5, borderRadius: 2, bgcolor: colors.warning.bg, border: `1px solid ${colors.warning.border}` }}>
                  <Typography variant="caption" sx={{ color: colors.warning.main, fontWeight: 800, display: 'block', mb: 0.5 }}>
                    OUTBOUND POLICY / CONSENT SUPPRESSION
                  </Typography>
                  <Typography variant="body2" sx={{ color: colors.warning.main, fontWeight: 600, fontFamily: 'monospace', fontSize: '0.82rem' }}>
                    {item.suppression_reason || item.failure_reason}
                  </Typography>
                </Box>
              ) : (
                <Box sx={{ p: 1.5, borderRadius: 2, bgcolor: colors.error.bg, border: `1px solid ${colors.error.border}` }}>
                  <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 0.5 }}>
                    <Typography variant="caption" sx={{ color: colors.error.main, fontWeight: 800 }}>
                      META DELIVERY FAILURE & ERROR ANALYSIS
                    </Typography>
                    {item.provider_error_code && (
                      <Chip
                        size="small"
                        label={`Error Code ${item.provider_error_code}`}
                        sx={{
                          height: 19,
                          fontSize: '0.65rem',
                          fontWeight: 800,
                          bgcolor: 'rgba(239, 68, 68, 0.2)',
                          color: colors.error.main,
                          border: `1px solid ${colors.error.main}`,
                        }}
                      />
                    )}
                  </Box>
                  {item.provider_error_title && (
                    <Typography variant="body2" sx={{ color: colors.error.main, fontWeight: 700, mb: 0.5 }}>
                      {item.provider_error_title}
                    </Typography>
                  )}
                  <Typography variant="body2" sx={{ color: colors.error.main, fontWeight: 600, fontFamily: 'monospace', fontSize: '0.82rem' }}>
                    {item.provider_error_message || item.failure_reason}
                  </Typography>
                  {item.provider_error_details && (
                    <Typography variant="caption" sx={{ color: colors.textSecondary, display: 'block', mt: 0.5, fontStyle: 'italic' }}>
                      Details: {item.provider_error_details}
                    </Typography>
                  )}
                  {item.retry_count > 0 && (
                    <Typography variant="caption" sx={{ color: colors.error.main, display: 'block', mt: 0.5 }}>
                      Attempts: {item.retry_count}/3
                    </Typography>
                  )}
                </Box>
              )}
            </Grid>
          )}
        </Grid>

        {/* Message Body Section */}
        <Box>
          <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 1 }}>
            <Typography variant="caption" sx={{ fontWeight: 800, color: colors.textMuted, letterSpacing: '0.08em', textTransform: 'uppercase' }}>
              ACTUAL MESSAGE BODY (STORED AUDIT TRAIL)
            </Typography>
            <Button
              size="small"
              startIcon={<ContentCopyIcon sx={{ fontSize: 14 }} />}
              onClick={handleCopy}
              sx={{ fontSize: '0.72rem', color: colors.textSecondary }}
            >
              Copy Text
            </Button>
          </Box>
          <Box
            sx={{
              p: 2,
              borderRadius: 2,
              bgcolor: 'rgba(0, 0, 0, 0.45)',
              border: `1px solid ${colors.borderGlow}`,
              maxHeight: 280,
              overflowY: 'auto',
            }}
          >
            <Typography
              variant="body2"
              sx={{
                color: colors.textPrimary,
                whiteSpace: 'pre-wrap',
                wordBreak: 'break-word',
                lineHeight: 1.6,
                fontSize: '0.88rem',
              }}
            >
              {item.message || '(No message content recorded)'}
            </Typography>
          </Box>
        </Box>
      </DialogContent>

      <DialogActions sx={{ p: 2, display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
        {item.item_type === 'WELCOME_WHATSAPP' && ['FAILED', 'DEAD_LETTER'].includes(item.delivery_status) ? (
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <ResendGreetingControl
              statusInfo={lead?.outreach_status?.welcome_whatsapp || {
                status: item.delivery_status,
                sent: false,
                provider_error_code: item.provider_error_code,
                retryable: item.retryable,
                next_retry_at: item.next_retry_at || lead?.next_retry_at,
                provider_retry_blocked: item.provider_retry_blocked ?? lead?.provider_retry_blocked,
              }}
              onResend={async () => {
                if (onResend) {
                  await onResend();
                }
              }}
              resending={resending}
              onCooldownExpired={onCooldownExpired}
            />
          </Box>
        ) : <Box />}
        <Button variant="outlined" onClick={onClose} sx={{ borderColor: colors.borderGlow, color: colors.textSecondary }}>
          Close
        </Button>
      </DialogActions>
    </Dialog>
  );
}

function ConversationViewContent() {
  const { leadId } = useParams();
  const navigate = useNavigate();
  const [lead, setLead] = useState(null);
  const [consentStatus, setConsentStatus] = useState(null);
  const [workflowStatus, setWorkflowStatus] = useState(null);
  const [timeline, setTimeline] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [newMessage, setNewMessage] = useState('');
  const [sending, setSending] = useState(false);
  const [selectedItem, setSelectedItem] = useState(null);
  const [resendingGreeting, setResendingGreeting] = useState(false);
  const [permDialogOpen, setPermDialogOpen] = useState(false);
  const [permChannel, setPermChannel] = useState('email');
  const [permSaving, setPermSaving] = useState(false);
  const [permError, setPermError] = useState('');
  const [permForm, setPermForm] = useState({
    selection: '',
    source: '',
    timestamp: '',
    evidence_ref: '',
    permission_text: '',
    evidence_notes: '',
    recorded_by: '',
  });
  const bottomRef = useRef(null);

  useEffect(() => {
    if (leadId) {
      loadAll();
      const iv = setInterval(loadTimeline, 8000);

      // WebSocket live update subscription
      websocketService.connect();
      const unsubscribe = websocketService.onMessage((data) => {
        const eventName = data.type || data.event;
        const updateType = data.update_type || data.data?.update_type;
        const msgLeadId = data.lead_id || data.data?.lead_id;
        const isMatch = !msgLeadId || String(msgLeadId) === String(leadId);

        if (
          isMatch &&
          (
            [
              'lead_update',
              'NEW_LEAD_RECEIVED',
              'LEAD_STATUS_UPDATED',
              'STATUS_CHANGED',
              'STATUS_UPDATE',
              'COMMUNICATION_STATUS_CHANGED',
              'WHATSAPP_SESSION_WINDOW_OPENED',
              'FOLLOWUP_STATUS_UPDATED',
              'notification',
            ].includes(eventName) ||
            updateType === 'COMMUNICATION_STATUS_CHANGED'
          )
        ) {
          loadLead();
          loadTimeline();
          loadConsentStatus();
          loadWorkflowStatus();
        }
      });

      return () => {
        clearInterval(iv);
        unsubscribe();
      };
    }
  }, [leadId]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [timeline]);

  async function loadAll() {
    setLoading(true);
    setError(null);
    try {
      await Promise.all([loadLead(), loadTimeline(), loadConsentStatus(), loadWorkflowStatus()]);
    } catch (err) {
      console.error('Error loading lead conversation details:', err);
      setError('Failed to fetch lead communication records.');
    } finally {
      setLoading(false);
    }
  }

  async function loadLead() {
    try {
      const data = await getLead(leadId);
      setLead(data);
    } catch (err) {
      console.error('Failed to load lead details:', err);
      toast.error('Failed to load lead details');
    }
  }

  async function loadConsentStatus() {
    try {
      const data = await getLeadConsentStatus(leadId);
      setConsentStatus(data);
    } catch (err) {
      console.warn('Consent status load skipped:', err?.message);
    }
  }

  async function loadWorkflowStatus() {
    try {
      const data = await getLeadWorkflowStatus(leadId);
      setWorkflowStatus(data);
    } catch (err) {
      console.warn('Workflow status load skipped:', err?.message);
    }
  }

  async function loadTimeline() {
    try {
      const data = await getLeadTimeline(leadId);
      setTimeline(Array.isArray(data) ? data : []);
    } catch (err) {
      console.error('Timeline load error:', err);
    }
  }

  async function handleSend() {
    if (!newMessage.trim() || !lead) return;
    setSending(true);
    try {
      const aiResp = await generateAIResponse(leadId, newMessage);
      if (lead.phone) {
        await sendWhatsAppMessage(lead.phone, aiResp.response || 'Thank you for contacting us.');
        toast.success('Reply dispatched via WhatsApp');
      }
      setNewMessage('');
      await loadTimeline();
    } catch (err) {
      console.error('Failed to send WhatsApp message:', err);
      toast.error('Failed to send message');
    } finally {
      setSending(false);
    }
  }

  async function handleStatusChange(newStatus) {
    if (!lead || newStatus === lead.status) return;
    const targetLeadId = lead.id || leadId;
    try {
      toast.loading(`Syncing status to '${newStatus}'...`, { id: 'status_update' });
      await updateLeadStatus(targetLeadId, newStatus);
      toast.success(`Status updated to '${newStatus}' & synced to TeleCRM!`, { id: 'status_update' });
      await Promise.all([loadLead(), loadTimeline()]);
    } catch (err) {
      toast.error('Failed to update status: ' + (err.response?.data?.detail || err.message), { id: 'status_update' });
    }
  }

  async function handleResendGreeting() {
    if (!leadId) return;
    setResendingGreeting(true);
    try {
      toast.loading('Initiating greeting recovery via Meta...', { id: 'resend_greeting' });
      await resendGreeting(leadId);
      toast.success('Greeting resend accepted by WhatsApp! Awaiting delivery confirmation.', { id: 'resend_greeting' });
      await Promise.all([loadLead(), loadTimeline()]);
    } catch (err) {
      toast.error('Greeting resend failed: ' + (err.response?.data?.detail || err.message), { id: 'resend_greeting' });
    } finally {
      setResendingGreeting(false);
    }
  }

  function openPermissionImportDialog(channel = 'email') {
    setPermChannel(channel);
    setPermError('');
    setPermForm({
      selection: '',
      source: '',
      timestamp: '',
      evidence_ref: '',
      permission_text: '',
      evidence_notes: '',
      recorded_by: '',
    });
    setPermDialogOpen(true);
  }

  async function handleImportPermission() {
    setPermError('');
    if (!permForm.selection) {
      setPermError('Select an explicit decision (Yes / No) from the genuine source record.');
      return;
    }
    if (!permForm.source.trim() || !permForm.timestamp.trim() || !permForm.evidence_ref.trim() || permForm.permission_text.trim().length < 5) {
      setPermError('Source, ISO-8601 timestamp, verifiable evidence ref, and permission wording (min 5 chars) are all required.');
      return;
    }
    const isoCandidate = permForm.timestamp.trim();
    const parsedTs = new Date(isoCandidate);
    if (isNaN(parsedTs.getTime())) {
      setPermError('Timestamp must be a valid ISO-8601 UTC/timezone-aware timestamp (e.g. 2026-12-30T05:00:00Z).');
      return;
    }
    const payloadKey = permChannel === 'whatsapp' ? 'whatsapp_permission' : 'email_permission';
    const payload = {
      [payloadKey]: {
        selection: permForm.selection === 'granted' ? 'Yes, I agree' : 'No',
        source: permForm.source.trim(),
        timestamp: parsedTs.toISOString(),
        scope: permChannel === 'whatsapp' ? 'marketing_whatsapp' : 'marketing_email',
        evidence_ref: permForm.evidence_ref.trim(),
        permission_text: permForm.permission_text.trim(),
        evidence_notes: permForm.evidence_notes.trim() || undefined,
        recorded_by: permForm.recorded_by.trim() || 'manual_operator',
      },
    };
    setPermSaving(true);
    try {
      const res = await recordLeadPermissions(lead?.id || leadId, payload);
      const blocked = Array.isArray(res?.blocked_by_opt_out) && res.blocked_by_opt_out.includes(permChannel);
      const preserved = Array.isArray(res?.preserved_revocations) && res.preserved_revocations.includes(permChannel);
      const wasQueued = permChannel === 'whatsapp'
        ? Boolean(res?.queued?.whatsapp_scheduled)
        : Boolean(res?.queued?.email_scheduled);
      if (blocked) {
        toast.error(`Opt-out active for ${permChannel}; grant was blocked and no message was scheduled.`);
      } else if (preserved) {
        toast.error(`Existing newer revocation preserved for ${permChannel}; no message was scheduled.`);
      } else if (wasQueued) {
        toast.success(`Verified ${permChannel} permission evidence imported and outbound job queued.`);
      } else {
        toast.success(`Verified ${permChannel} permission evidence imported (no new job queued).`);
      }
      setPermDialogOpen(false);
      await Promise.all([loadLead(), loadTimeline(), loadConsentStatus(), loadWorkflowStatus()]);
    } catch (err) {
      const detail = err?.response?.data?.detail || err?.message || 'Failed to import permission evidence.';
      setPermError(typeof detail === 'string' ? detail : JSON.stringify(detail));
    } finally {
      setPermSaving(false);
    }
  }

  function groupByDate(items) {
    const groups = {};
    if (!Array.isArray(items)) return groups;
    for (const item of items) {
      if (!item) continue;
      const key = fmtDate(item.timestamp);
      if (!groups[key]) groups[key] = [];
      groups[key].push(item);
    }
    return groups;
  }

  if (loading) {
    return (
      <Box sx={{ display: 'flex', flexDirection: 'column', justifyContent: 'center', alignItems: 'center', minHeight: '60vh', gap: 2 }}>
        <CircularProgress color="primary" />
        <Typography variant="body1" sx={{ color: colors.textMuted }}>
          Loading Lead Communication Timeline...
        </Typography>
      </Box>
    );
  }

  if (error) {
    return (
      <Box sx={{ p: 3, textAlign: 'center' }}>
        <ErrorOutlineIcon sx={{ fontSize: 48, color: colors.error.main, mb: 1 }} />
        <Typography variant="h6" sx={{ color: colors.textPrimary, mb: 1 }}>{error}</Typography>
        <Button variant="contained" onClick={loadAll}>Retry Loading</Button>
      </Box>
    );
  }

  // Ensure current lead status is included in menu options to prevent MUI Select out-of-range warnings
  const currentStatus = lead?.status || 'Fresh';
  const statusOptions = Array.from(new Set([...DEFAULT_STATUS_OPTIONS, currentStatus]));
  const grouped = groupByDate(timeline);

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
      {/* Header */}
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 2 }}>
        <IconButton onClick={() => navigate('/leads')} sx={{ color: colors.textSecondary, bgcolor: colors.glassPaper }}>
          <ArrowBackIcon />
        </IconButton>
        <Box sx={{ flex: 1 }}>
          <Breadcrumbs items={[{ label: 'Leads', path: '/leads' }, { label: lead?.name || `Lead #${leadId}` }]} />
          <Typography variant="h4" sx={{ fontWeight: 800, color: colors.textPrimary }}>
            {lead?.name || lead?.phone || `Lead #${leadId}`}
          </Typography>
        </Box>
        <StatusBadge status={currentStatus} />
      </Box>

      {/* Main Split Layout */}
      <Grid container spacing={3}>
        {/* Left Side Info & Sync Controls */}
        <Grid item xs={12} md={4}>
          <GlassCard sx={{ mb: 3 }}>
            <Typography variant="caption" sx={{ fontWeight: 800, color: colors.textMuted, letterSpacing: '0.08em', textTransform: 'uppercase', mb: 2, display: 'block' }}>
              LEAD INFORMATION
            </Typography>

            <Box sx={{ mb: 1.5 }}>
              <Typography variant="caption" sx={{ color: colors.textMuted, fontSize: '0.72rem' }}>Full Name</Typography>
              <Typography variant="body1" sx={{ fontWeight: 700, color: colors.textPrimary }}>{lead?.name || '—'}</Typography>
            </Box>

            <Box sx={{ mb: 1.5 }}>
              <Typography variant="caption" sx={{ color: colors.textMuted, fontSize: '0.72rem' }}>Phone Number</Typography>
              <Typography variant="body2" sx={{ fontFamily: 'monospace', color: colors.primary.light }}>{lead?.phone || '—'}</Typography>
            </Box>

            <Box sx={{ mb: 1.5 }}>
              <Typography variant="caption" sx={{ color: colors.textMuted, fontSize: '0.72rem' }}>Email Address</Typography>
              <Typography variant="body2" sx={{ color: colors.textSecondary }}>{lead?.email || '—'}</Typography>
            </Box>

            <Box sx={{ mb: 1.5 }}>
              <Typography variant="caption" sx={{ color: colors.textMuted, fontSize: '0.72rem', display: 'block', mb: 0.4 }}>Lead Source</Typography>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
                <Chip
                  size="small"
                  label={lead?.source_normalized || consentStatus?.source_normalized || 'UNKNOWN'}
                  sx={{ height: 20, fontSize: '0.64rem', fontWeight: 800, bgcolor: 'rgba(99,102,241,0.18)', color: colors.primary.light, border: `1px solid ${colors.borderGlow}` }}
                />
                {lead?.source && (
                  <Typography variant="caption" sx={{ color: colors.textMuted, fontSize: '0.68rem' }}>
                    Original: {lead.source}
                  </Typography>
                )}
              </Box>
              {(lead?.fb_campaign_id || lead?.fb_ad_id || lead?.fb_form_id) && (
                <Typography variant="caption" sx={{ display: 'block', fontFamily: 'monospace', fontSize: '0.64rem', color: colors.textSecondary, mt: 0.5 }}>
                  {[
                    lead?.fb_campaign_id ? `Campaign: ${lead.fb_campaign_id}` : null,
                    lead?.fb_ad_id ? `Ad: ${lead.fb_ad_id}` : null,
                    lead?.fb_form_id ? `Form: ${lead.fb_form_id}` : null,
                  ].filter(Boolean).join(' • ')}
                </Typography>
              )}
            </Box>
          </GlassCard>

          {/* TeleCRM Status Sync Controls */}
          <GlassCard sx={{ mb: 3 }}>
            <Typography variant="caption" sx={{ fontWeight: 800, color: colors.textMuted, letterSpacing: '0.08em', textTransform: 'uppercase', mb: 2, display: 'block' }}>
              TELECRM BIDIRECTIONAL SYNC
            </Typography>

            <Typography variant="caption" sx={{ color: colors.textMuted, display: 'block', mb: 0.5 }}>Current Status</Typography>
            <Select
              fullWidth
              size="small"
              value={currentStatus}
              onChange={(e) => handleStatusChange(e.target.value)}
              sx={{ bgcolor: 'rgba(0,0,0,0.4)', color: colors.primary.light, fontWeight: 700, mb: 2 }}
            >
              {statusOptions.map((opt) => (
                <MenuItem key={opt} value={opt}>
                  {opt}
                </MenuItem>
              ))}
            </Select>

            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, color: colors.info.main }}>
              <SyncIcon sx={{ fontSize: 16 }} />
              <Typography variant="caption" sx={{ fontSize: '0.72rem' }}>
                Synced source: {lead?.status_source || 'telecrm'}
              </Typography>
            </Box>
          </GlassCard>

          {/* Outreach Status */}
          <GlassCard>
            <Typography variant="caption" sx={{ fontWeight: 800, color: colors.textMuted, letterSpacing: '0.08em', textTransform: 'uppercase', mb: 2, display: 'block' }}>
              OUTREACH STATUS
            </Typography>
            <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1.2 }}>
              <OutreachBadge
                statusInfo={lead?.outreach_status?.welcome_whatsapp}
                fallbackSent={lead?.welcome_whatsapp_sent}
                fallbackStatus={lead?.whatsapp_status}
                consentInfo={consentStatus?.whatsapp}
                lead={lead}
                label="Welcome WhatsApp"
                onResend={handleResendGreeting}
                resending={resendingGreeting}
                onCooldownExpired={loadLead}
              />
              <OutreachBadge
                statusInfo={lead?.outreach_status?.welcome_email}
                fallbackSent={lead?.welcome_email_sent}
                fallbackStatus={lead?.email_status}
                consentInfo={consentStatus?.email}
                lead={lead}
                label="Welcome Email"
              />
              <OutreachBadge
                statusInfo={lead?.outreach_status?.crm_notification}
                fallbackSent={lead?.notification_sent}
                label="CRM Notification"
              />
            </Box>
          </GlassCard>

          {/* Follow-up Schedule & Workflow Status (Read-Only) */}
          {workflowStatus && (
            <GlassCard sx={{ mt: 3 }} data-testid="followup-schedule-panel">
              <Typography variant="caption" sx={{ fontWeight: 800, color: colors.textMuted, letterSpacing: '0.08em', textTransform: 'uppercase', mb: 1.5, display: 'block' }}>
                FOLLOW-UP SCHEDULE & STATUS
              </Typography>
              <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 1.2 }}>
                <Typography variant="caption" sx={{ color: colors.textSecondary, fontWeight: 600 }}>
                  Workflow Stage
                </Typography>
                <Chip
                  size="small"
                  label={workflowStatus.workflow_stage || 'CRM_RECEIVED'}
                  sx={{ height: 18, fontSize: '0.62rem', fontWeight: 800, color: colors.primary.light, bgcolor: 'rgba(99,102,241,0.18)', border: `1px solid ${colors.borderGlow}` }}
                />
              </Box>
              {(workflowStatus.ingestion_status || workflowStatus.detected_at) && (
                <Box sx={{ mb: 1.2, p: 0.9, borderRadius: 1.5, bgcolor: 'rgba(255,255,255,0.02)', border: `1px solid ${colors.borderGlow}` }}>
                  <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <Typography variant="caption" sx={{ fontSize: '0.62rem', fontWeight: 700, color: colors.textSecondary }}>
                      Ingestion: {workflowStatus.ingestion_status || 'INGESTED'}
                    </Typography>
                    {typeof workflowStatus.meets_60s_dispatch_target === 'boolean' && (
                      <Chip
                        size="small"
                        label={workflowStatus.meets_60s_dispatch_target ? '≤60s Target Met' : '>60s Dispatch'}
                        sx={{
                          height: 17,
                          fontSize: '0.58rem',
                          fontWeight: 800,
                          color: workflowStatus.meets_60s_dispatch_target ? colors.success.main : colors.warning.main,
                          bgcolor: 'rgba(0,0,0,0.3)',
                        }}
                      />
                    )}
                  </Box>
                  {workflowStatus.detected_at && (
                    <Typography variant="caption" sx={{ display: 'block', fontSize: '0.6rem', color: colors.textMuted, mt: 0.25 }}>
                      Detected: {fmtDateTime(workflowStatus.detected_at)}
                    </Typography>
                  )}
                  {workflowStatus.channels && (
                    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 0.5, mt: 0.7 }}>
                      {[
                        ['CRM Group', workflowStatus.channels.crm_notification],
                        ['Email', workflowStatus.channels.welcome_email],
                        ['WhatsApp', workflowStatus.channels.welcome_whatsapp],
                      ].map(([label, ch]) => {
                        if (!ch) return null;
                        const disp = ch.display_status || ch.delivery_status || 'INGESTED';
                        const dispLabel = ch.provider_display_status || (
                          disp === 'ACCEPTED'
                            ? (label === 'Email' ? 'SMTP Accepted' : label === 'WhatsApp' ? 'Meta Accepted' : 'Accepted')
                            : disp
                        );
                        const chColor =
                          disp === 'DELIVERED' || disp === 'READ'
                            ? colors.success.main
                            : disp === 'ACCEPTED'
                            ? '#34d399'
                            : disp === 'FAILED'
                            ? colors.error.light
                            : disp === 'AWAITING_PERMISSION' || disp === 'SUPPRESSED' || disp === 'OPTED_OUT'
                            ? colors.warning.main
                            : colors.info.main;
                        return (
                          <Box key={label} sx={{ p: 0.6, borderRadius: 1, bgcolor: 'rgba(0,0,0,0.2)' }}>
                            <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                              <Typography variant="caption" sx={{ fontSize: '0.6rem', fontWeight: 700, color: colors.textPrimary }}>
                                {label}
                              </Typography>
                              <Typography variant="caption" sx={{ fontSize: '0.58rem', fontWeight: 800, fontFamily: 'monospace', color: chColor }}>
                                {dispLabel}{ch.awaiting_delivery_confirmation ? ' • Awaiting delivery confirmation' : ''}
                              </Typography>
                            </Box>
                            <Typography variant="caption" sx={{ display: 'block', fontSize: '0.58rem', color: colors.textMuted }}>
                              {[
                                ch.queued_at ? `Queued: ${fmtDateTime(ch.queued_at)}` : null,
                                ch.accepted_at ? `Accepted: ${fmtDateTime(ch.accepted_at)}` : null,
                                ch.delivered_at ? `Delivered: ${fmtDateTime(ch.delivered_at)}` : null,
                                typeof ch.dispatch_latency_seconds === 'number' ? `Dispatch: ${ch.dispatch_latency_seconds}s` : null,
                                ch.attempt_count > 0 ? `Retries: ${ch.attempt_count}` : null,
                              ].filter(Boolean).join(' • ') || 'No dispatch timestamps yet'}
                            </Typography>
                            {(ch.actionable_reason || ch.failure_reason || ch.suppression_reason) && (
                              <Typography variant="caption" sx={{ display: 'block', fontSize: '0.58rem', color: disp === 'FAILED' ? colors.error.light : colors.warning.main }}>
                                {ch.actionable_reason || (
                                  disp === 'AWAITING_PERMISSION'
                                    ? `Awaiting permission: ${ch.suppression_reason || ch.failure_reason}`
                                    : (ch.failure_reason || ch.suppression_reason)
                                )}
                              </Typography>
                            )}
                          </Box>
                        );
                      })}
                    </Box>
                  )}
                </Box>
              )}
              {Array.isArray(workflowStatus.followups) && workflowStatus.followups.length > 0 ? (
                <Box sx={{ display: 'flex', flexDirection: 'column', gap: 0.9 }}>
                  {workflowStatus.followups.map((fu) => {
                    const fuStatus = String(fu.status || 'PENDING').toUpperCase();
                    const fuColor =
                      fuStatus === 'SENT' || fuStatus === 'DELIVERED' || fuStatus === 'COMPLETED'
                        ? colors.success.main
                        : fuStatus === 'FAILED'
                        ? colors.error.light
                        : fuStatus === 'CANCELLED' || fuStatus === 'SKIPPED'
                        ? colors.textMuted
                        : colors.warning.main;
                    return (
                      <Box
                        key={fu.id || fu.followup_type}
                        sx={{ p: 0.9, borderRadius: 1.5, bgcolor: 'rgba(255,255,255,0.03)', border: `1px solid ${colors.borderGlow}` }}
                      >
                        <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                          <Typography variant="caption" sx={{ fontWeight: 700, color: colors.textPrimary, fontFamily: 'monospace', fontSize: '0.66rem' }}>
                            {fu.followup_type}
                          </Typography>
                          <Chip
                            size="small"
                            label={fuStatus}
                            sx={{ height: 18, fontSize: '0.6rem', fontWeight: 800, color: fuColor, bgcolor: 'rgba(0,0,0,0.3)' }}
                          />
                        </Box>
                        {fu.scheduled_at && (
                          <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mt: 0.3 }}>
                            Scheduled: {fmtDateTime(fu.scheduled_at)}
                          </Typography>
                        )}
                        {fu.sent_at && (
                          <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.success.main, mt: 0.15 }}>
                            Sent: {fmtDateTime(fu.sent_at)}
                          </Typography>
                        )}
                        {typeof fu.attempt_count === 'number' && fu.attempt_count > 0 && (
                          <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mt: 0.15 }}>
                            Attempts: {fu.attempt_count}
                          </Typography>
                        )}
                        {(fu.cancel_reason || fu.last_error) && (
                          <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: fuStatus === 'FAILED' ? colors.error.light : colors.textSecondary, mt: 0.15 }}>
                            {fu.cancel_reason || fu.last_error}
                          </Typography>
                        )}
                      </Box>
                    );
                  })}
                </Box>
              ) : (
                <Typography variant="caption" sx={{ color: colors.textMuted, fontSize: '0.68rem' }}>
                  No follow-ups scheduled yet. Initial follow-ups (5m, 30m, 1h, 6h) are scheduled automatically after the WhatsApp greeting is delivered.
                </Typography>
              )}
            </GlassCard>
          )}

          {/* Source-Aware Channel Eligibility & Permission Evidence (Read-Only) */}
          {consentStatus && (
            <GlassCard sx={{ mt: 3 }} data-testid="channel-eligibility-summary">
              <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 1.5, gap: 1 }}>
                <Typography variant="caption" sx={{ fontWeight: 800, color: colors.textMuted, letterSpacing: '0.08em', textTransform: 'uppercase', display: 'block' }}>
                  CHANNEL ELIGIBILITY & EVIDENCE
                </Typography>
                {!lead?.historical_import && (
                  consentStatus?.email?.awaiting_permission ||
                  consentStatus?.whatsapp?.awaiting_permission
                ) && (
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => openPermissionImportDialog(consentStatus?.whatsapp?.awaiting_permission ? 'whatsapp' : 'email')}
                    sx={{ height: 22, fontSize: '0.62rem', fontWeight: 700, px: 1, borderColor: colors.borderGlow, color: colors.primary.light, textTransform: 'none' }}
                  >
                    Record Missing Evidence
                  </Button>
                )}
              </Box>
              {['email', 'whatsapp'].map((ch) => {
                const info = consentStatus[ch] || {};
                const granted = Boolean(info.granted);
                const stateText = granted ? 'ELIGIBLE' : (info.channel_state || info.status || 'SUPPRESSED');
                const badgeColor = granted ? colors.success.main : colors.warning.main;
                const evMeta = consentStatus?.permission_evidence?.channels?.[ch] || {};
                const classification = info.classification || evMeta.classification;
                const selection = info.selection ?? evMeta.selection;
                const permText = info.permission_text || evMeta.permission_text;
                const scope = info.permission_scope || evMeta.scope;
                const source = info.consent_source || evMeta.source;
                const timestamp = info.consent_timestamp || evMeta.timestamp;
                const evidenceRef = info.evidence_ref || evMeta.evidence_ref;
                const evidenceNotes = info.evidence_notes || evMeta.evidence_notes;
                const revokedAt = info.revoked_at || evMeta.revoked_at;
                return (
                  <Box key={ch} sx={{ mb: 1.2, p: 1, borderRadius: 1.5, bgcolor: 'rgba(255,255,255,0.03)', border: `1px solid ${colors.borderGlow}` }}>
                    <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                      <Typography variant="caption" sx={{ fontWeight: 700, color: colors.textPrimary, textTransform: 'uppercase' }}>
                        {ch} Eligibility
                      </Typography>
                      <Chip
                        size="small"
                        label={stateText}
                        sx={{ height: 18, fontSize: '0.62rem', fontWeight: 800, color: badgeColor, bgcolor: 'rgba(0,0,0,0.3)' }}
                      />
                    </Box>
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
                    {scope && (
                      <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mt: 0.2 }}>
                        Scope: {scope}
                      </Typography>
                    )}
                    {source && (
                      <Typography variant="caption" sx={{ display: 'block', fontSize: '0.64rem', color: colors.textMuted, mt: 0.2 }}>
                        Evidence Source: {source}
                      </Typography>
                    )}
                    {timestamp && (
                      <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textMuted, mt: 0.2 }}>
                        Timestamp: {fmtDateTime(timestamp)}
                      </Typography>
                    )}
                    {evidenceRef && (
                      <Typography variant="caption" sx={{ display: 'block', fontFamily: 'monospace', fontSize: '0.62rem', color: colors.textMuted, mt: 0.2 }}>
                        Evidence Ref: {evidenceRef}
                      </Typography>
                    )}
                    {evidenceNotes && (
                      <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.textSecondary, mt: 0.2 }}>
                        Notes: {evidenceNotes}
                      </Typography>
                    )}
                    {revokedAt && (
                      <Typography variant="caption" sx={{ display: 'block', fontSize: '0.62rem', color: colors.error.light, mt: 0.2 }}>
                        Revoked At: {fmtDateTime(revokedAt)}
                      </Typography>
                    )}
                  </Box>
                );
              })}
            </GlassCard>
          )}
        </Grid>

        {/* Right Side Timeline & AI Chat */}
        <Grid item xs={12} md={8}>
          <GlassCard sx={{ minHeight: 500, display: 'flex', flexDirection: 'column' }}>
            <Typography variant="h6" sx={{ fontWeight: 800, color: colors.textPrimary, mb: 2 }}>
              Communication Timeline ({timeline.length} events)
            </Typography>

            <Box sx={{ flex: 1, overflowY: 'auto', pr: 1 }}>
              {timeline.length === 0 ? (
                <Typography variant="body2" sx={{ color: colors.textMuted, textAlign: 'center', py: 6 }}>
                  No communication events recorded for this lead yet.
                </Typography>
              ) : (
                Object.entries(grouped).map(([date, items]) => (
                  <Box key={date}>
                    <Typography variant="caption" sx={{ display: 'block', textAlign: 'center', color: colors.textMuted, my: 1, fontWeight: 700 }}>
                      — {date} —
                    </Typography>
                    {items.map((item, idx) => (
                      <TimelineItem
                        key={`${item.id || idx}-${idx}`}
                        item={item}
                        onClick={() => setSelectedItem(item)}
                      />
                    ))}
                  </Box>
                ))
              )}
              <div ref={bottomRef} />
            </Box>

            {/* AI Chat Box */}
            {lead?.phone && (
              <Box sx={{ display: 'flex', gap: 1.5, pt: 2, mt: 2, borderTop: `1px solid ${colors.borderGlow}` }}>
                <TextField
                  fullWidth
                  multiline
                  rows={2}
                  placeholder="Type message... AI will generate response & send via WhatsApp"
                  value={newMessage}
                  onChange={(e) => setNewMessage(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && !e.shiftKey) {
                      e.preventDefault();
                      handleSend();
                    }
                  }}
                  disabled={sending}
                  sx={{ bgcolor: 'rgba(0,0,0,0.3)', borderRadius: 2 }}
                />
                <Button variant="contained" color="primary" onClick={handleSend} disabled={sending || !newMessage.trim()} sx={{ px: 3 }}>
                  <SendIcon />
                </Button>
              </Box>
            )}
          </GlassCard>
        </Grid>
      </Grid>

      {/* Full Message Viewer Modal */}
      <MessageDetailModal
        item={selectedItem}
        open={Boolean(selectedItem)}
        onClose={() => setSelectedItem(null)}
        lead={lead}
        onResend={handleResendGreeting}
        resending={resendingGreeting}
        onCooldownExpired={loadLead}
      />

      {/* Operational Verified Permission Evidence Import Dialog */}
      <Dialog open={permDialogOpen} onClose={() => !permSaving && setPermDialogOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle sx={{ fontWeight: 800 }}>Import Verified Permission Evidence</DialogTitle>
        <DialogContent sx={{ display: 'flex', flexDirection: 'column', gap: 1.5, pt: 1 }}>
          <Typography variant="caption" sx={{ color: colors.textSecondary, lineHeight: 1.5 }}>
            Record genuine, documented opt-in or denial evidence from the lead capture source. Active opt-outs and newer revocations are always enforced. Never infer or fabricate permission.
          </Typography>
          {permError && (
            <Typography variant="caption" sx={{ color: colors.error.main, fontWeight: 700 }}>
              {permError}
            </Typography>
          )}
          <Select
            size="small"
            value={permChannel}
            onChange={(e) => setPermChannel(e.target.value)}
            fullWidth
          >
            <MenuItem value="email">Email Channel (marketing_email)</MenuItem>
            <MenuItem value="whatsapp">WhatsApp Channel (marketing_whatsapp)</MenuItem>
          </Select>
          <Select
            size="small"
            displayEmpty
            value={permForm.selection}
            onChange={(e) => setPermForm({ ...permForm, selection: e.target.value })}
            fullWidth
          >
            <MenuItem value="">Select documented decision...</MenuItem>
            <MenuItem value="granted">Explicit Opt-In (Yes, I agree)</MenuItem>
            <MenuItem value="denied">Explicit Denial (No)</MenuItem>
          </Select>
          <TextField
            size="small"
            label="Capture Source (e.g. web_consent_portal, facebook_lead_form:123)"
            value={permForm.source}
            onChange={(e) => setPermForm({ ...permForm, source: e.target.value })}
            fullWidth
          />
          <TextField
            size="small"
            label="Permission Timestamp (ISO-8601, e.g. 2026-12-30T05:00:00Z)"
            value={permForm.timestamp}
            onChange={(e) => setPermForm({ ...permForm, timestamp: e.target.value })}
            fullWidth
          />
          <TextField
            size="small"
            label="Verifiable Evidence Reference (form/ticket/recording ID)"
            value={permForm.evidence_ref}
            onChange={(e) => setPermForm({ ...permForm, evidence_ref: e.target.value })}
            fullWidth
          />
          <TextField
            size="small"
            multiline
            rows={2}
            label="Exact Permission Wording Shown to Lead"
            value={permForm.permission_text}
            onChange={(e) => setPermForm({ ...permForm, permission_text: e.target.value })}
            fullWidth
          />
          <TextField
            size="small"
            label="Operator Notes (optional)"
            value={permForm.evidence_notes}
            onChange={(e) => setPermForm({ ...permForm, evidence_notes: e.target.value })}
            fullWidth
          />
          <TextField
            size="small"
            label="Recorded By (optional)"
            value={permForm.recorded_by}
            onChange={(e) => setPermForm({ ...permForm, recorded_by: e.target.value })}
            placeholder="manual_operator"
            fullWidth
          />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setPermDialogOpen(false)} disabled={permSaving}>Cancel</Button>
          <Button variant="contained" onClick={handleImportPermission} disabled={permSaving}>
            {permSaving ? 'Importing...' : 'Submit Evidence'}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}

export default function ConversationView() {
  return (
    <ErrorBoundary>
      <ConversationViewContent />
    </ErrorBoundary>
  );
}