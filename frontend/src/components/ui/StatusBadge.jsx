import React from 'react';
import { Chip, Box } from '@mui/material';
import CheckCircleIcon from '@mui/icons-material/CheckCircle';
import CancelIcon from '@mui/icons-material/Cancel';
import ScheduleIcon from '@mui/icons-material/Schedule';
import { colors } from '../../theme/colors';

const STATUS_MAP = {
  fresh: { label: 'Fresh', color: colors.status.fresh, bg: 'rgba(6, 182, 212, 0.12)', pulse: true },
  freshlead: { label: 'Fresh Lead', color: colors.status.fresh, bg: 'rgba(6, 182, 212, 0.12)', pulse: true },
  new: { label: 'New', color: colors.status.fresh, bg: 'rgba(6, 182, 212, 0.12)', pulse: true },
  contacted: { label: 'Contacted', color: colors.status.contacted, bg: 'rgba(59, 130, 246, 0.12)' },
  qualified: { label: 'Qualified', color: colors.status.qualified, bg: 'rgba(139, 92, 246, 0.12)' },
  converted: { label: 'Converted ✓', color: colors.status.converted, bg: 'rgba(16, 185, 129, 0.12)', icon: <CheckCircleIcon sx={{ fontSize: '14px !important' }} /> },
  won: { label: 'Won ✓', color: colors.status.won, bg: 'rgba(16, 185, 129, 0.12)', icon: <CheckCircleIcon sx={{ fontSize: '14px !important' }} /> },
  lost: { label: 'Lost ✗', color: colors.status.lost, bg: 'rgba(239, 68, 68, 0.12)', icon: <CancelIcon sx={{ fontSize: '14px !important' }} /> },
  pending: { label: 'Pending', color: colors.warning.main, bg: colors.warning.bg, icon: <ScheduleIcon sx={{ fontSize: '14px !important' }} /> },
  active: { label: 'Active', color: colors.primary.light, bg: 'rgba(99, 102, 241, 0.12)' },
  replied: { label: 'Replied ✓', color: colors.success.main, bg: colors.success.bg, icon: <CheckCircleIcon sx={{ fontSize: '14px !important' }} /> },
  needshumanfollowup: { label: 'Needs Follow-up', color: colors.warning.main, bg: colors.warning.bg },
  humanhandoff: { label: 'Human Handoff', color: colors.error.main, bg: colors.error.bg },
  callnotpicked: { label: 'Call Not Picked', color: '#fb7185', bg: 'rgba(251, 113, 133, 0.12)' },
  presentationscheduled: { label: 'Presentation Scheduled', color: '#a855f7', bg: 'rgba(168, 85, 247, 0.12)' },
  presentationdone: { label: 'Presentation Done', color: '#c084fc', bg: 'rgba(192, 132, 252, 0.12)' },
  followuppending: { label: 'Follow-up Pending', color: '#f59e0b', bg: 'rgba(245, 158, 11, 0.12)' },
  interested: { label: 'Interested 🔥', color: colors.success.main, bg: colors.success.bg },
  hot: { label: 'Hot Lead 🔥', color: '#f97316', bg: 'rgba(249, 115, 22, 0.12)' },
};

export default function StatusBadge({ status = 'fresh', customLabel, size = 'small' }) {
  const normKey = (status || '').toLowerCase().replace(/\s+/g, '');
  const cfg = STATUS_MAP[normKey] || {
    label: customLabel || status,
    color: colors.textSecondary,
    bg: 'rgba(255, 255, 255, 0.08)',
  };

  return (
    <Chip
      size={size}
      icon={
        cfg.pulse ? (
          <Box
            className="pulse-dot"
            sx={{
              bgcolor: cfg.color,
              ml: '6px !important',
              boxShadow: `0 0 8px ${cfg.color}`,
            }}
          />
        ) : cfg.icon ? (
          cfg.icon
        ) : undefined
      }
      label={customLabel || cfg.label}
      sx={{
        bgcolor: cfg.bg,
        color: cfg.color,
        border: `1px solid ${cfg.color}33`,
        fontWeight: 700,
        fontSize: '0.72rem',
        px: 0.5,
        '& .MuiChip-icon': {
          color: cfg.color,
        },
      }}
    />
  );
}
