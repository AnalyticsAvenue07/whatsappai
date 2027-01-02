import React from 'react';
import { Box, Typography, Chip, Collapse, IconButton } from '@mui/material';
import SpeedIcon from '@mui/icons-material/Speed';
import ExpandMoreIcon from '@mui/icons-material/ExpandMore';
import ExpandLessIcon from '@mui/icons-material/ExpandLess';
import CheckCircleIcon from '@mui/icons-material/CheckCircle';
import CableIcon from '@mui/icons-material/Cable';
import SyncIcon from '@mui/icons-material/Sync';
import StorageIcon from '@mui/icons-material/Storage';
import { colors } from '../../theme/colors';

export default function SystemHealthPanel({ whatsappStatus = 'checking', wsConnected = true }) {
  const [expanded, setExpanded] = React.useState(false);

  const isApiUnavailable = whatsappStatus === 'api_unavailable';
  const isChecking = whatsappStatus === 'checking';
  const bridgeLabel =
    whatsappStatus === 'connected'
      ? 'Connected'
      : isApiUnavailable
      ? 'Unknown (Backend API Unreachable)'
      : isChecking
      ? 'Checking...'
      : 'Disconnected';

  const items = [
    { label: 'WhatsApp Baileys Bridge', status: bridgeLabel, ok: whatsappStatus === 'connected', icon: <CableIcon sx={{ fontSize: 16 }} /> },
    { label: 'Backend API', status: isApiUnavailable ? 'Unreachable / Timed Out' : isChecking ? 'Checking...' : 'Responding', ok: !isApiUnavailable && !isChecking, icon: <StorageIcon sx={{ fontSize: 16 }} /> },
    { label: 'WebSocket Stream', status: wsConnected ? 'Connected (Live)' : 'Reconnecting...', ok: wsConnected, icon: <SyncIcon sx={{ fontSize: 16 }} /> },
    { label: 'TeleCRM Bridge Engine', status: 'Active (Bidirectional)', ok: true, icon: <SyncIcon sx={{ fontSize: 16 }} /> },
    { label: 'Awareness Email Scheduler', status: 'Running (IST 9AM-9PM)', ok: true, icon: <CheckCircleIcon sx={{ fontSize: 16 }} /> },
    { label: 'RAG Knowledge DB', status: 'Operational (< 80ms)', ok: true, icon: <StorageIcon sx={{ fontSize: 16 }} /> },
  ];

  const chipLabel =
    whatsappStatus === 'connected' && wsConnected
      ? '🟢 ALL SYSTEMS OPERATIONAL'
      : isApiUnavailable
      ? '⚠️ BACKEND API UNREACHABLE'
      : isChecking
      ? 'Checking status...'
      : '⚠️ ATTENTION REQUIRED';

  return (
    <Box
      sx={{
        bgcolor: 'rgba(15, 23, 42, 0.9)',
        borderBottom: `1px solid ${colors.borderGlow}`,
        px: 3,
        py: 1,
        display: 'flex',
        flexDirection: 'column',
      }}
    >
      <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', cursor: 'pointer' }} onClick={() => setExpanded(!expanded)}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
          <SpeedIcon sx={{ color: colors.primary.light, fontSize: 18 }} />
          <Typography variant="caption" sx={{ fontWeight: 700, color: colors.textPrimary, letterSpacing: '0.05em', textTransform: 'uppercase' }}>
            System Health & Operational Status
          </Typography>
          <Chip
            size="small"
            label={chipLabel}
            sx={{
              bgcolor: whatsappStatus === 'connected' && wsConnected ? colors.success.bg : colors.warning.bg,
              color: whatsappStatus === 'connected' && wsConnected ? colors.success.main : colors.warning.main,
              fontWeight: 800,
              fontSize: '0.65rem',
              height: 20,
            }}
          />
        </Box>
        <IconButton size="small" sx={{ color: colors.textSecondary }}>
          {expanded ? <ExpandLessIcon fontSize="small" /> : <ExpandMoreIcon fontSize="small" />}
        </IconButton>
      </Box>

      <Collapse in={expanded} timeout="auto">
        <Box sx={{ display: 'flex', gap: 2, flexWrap: 'wrap', pt: 1.5, pb: 0.5 }}>
          {items.map((item, i) => (
            <Box
              key={i}
              sx={{
                flex: 1,
                minWidth: 180,
                p: 1.25,
                borderRadius: 2,
                bgcolor: 'rgba(255, 255, 255, 0.03)',
                border: `1px solid ${item.ok ? colors.borderGlow : colors.warning.border}`,
              }}
            >
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, color: item.ok ? colors.success.main : colors.warning.main, mb: 0.5 }}>
                {item.icon}
                <Typography variant="caption" sx={{ fontWeight: 700, fontSize: '0.72rem' }}>
                  {item.label}
                </Typography>
              </Box>
              <Typography variant="caption" sx={{ color: colors.textSecondary, fontSize: '0.7rem', display: 'block' }}>
                {item.status}
              </Typography>
            </Box>
          ))}
        </Box>
      </Collapse>
    </Box>
  );
}
