import React from 'react';
import { Drawer, Box, Typography, IconButton, Card, CardContent, Button, Chip } from '@mui/material';
import CloseIcon from '@mui/icons-material/Close';
import AutoAwesomeIcon from '@mui/icons-material/AutoAwesome';
import TrendingUpIcon from '@mui/icons-material/TrendingUp';
import PriorityHighIcon from '@mui/icons-material/PriorityHigh';
import { colors } from '../../theme/colors';

export default function InsightPanel({ open, onClose }) {
  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={onClose}
      PaperProps={{
        sx: {
          width: { xs: '100%', sm: 380 },
          bgcolor: colors.surface,
          backgroundImage: 'none',
          borderLeft: `1px solid ${colors.borderHighlight}`,
          p: 2.5,
        },
      }}
    >
      <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 3 }}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
          <AutoAwesomeIcon sx={{ color: colors.secondary.main }} />
          <Typography variant="h6" sx={{ fontWeight: 800, color: colors.textPrimary }}>
            AI Assistant Insights
          </Typography>
        </Box>
        <IconButton onClick={onClose} size="small" sx={{ color: colors.textSecondary }}>
          <CloseIcon />
        </IconButton>
      </Box>

      <Typography variant="caption" sx={{ color: colors.textMuted, fontWeight: 700, letterSpacing: '0.05em', textTransform: 'uppercase', mb: 1, display: 'block' }}>
        Today's AI Recommendations
      </Typography>

      <Card sx={{ mb: 2, bgcolor: 'rgba(139, 92, 246, 0.08)', borderColor: colors.secondary.main }}>
        <CardContent sx={{ p: '14px !important' }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 1 }}>
            <TrendingUpIcon sx={{ color: colors.secondary.light, fontSize: 18 }} />
            <Typography variant="subtitle2" sx={{ fontWeight: 700, color: colors.textPrimary }}>
              High Intent Leads Flagged
            </Typography>
          </Box>
          <Typography variant="body2" sx={{ fontSize: '0.78rem', color: colors.textSecondary, mb: 1.5 }}>
            3 leads have asked product pricing questions in the last 2 hours. Consider prioritizing manual call follow-ups.
          </Typography>
          <Chip label="Action Suggested" size="small" sx={{ bgcolor: colors.secondary.main, color: '#fff', fontSize: '0.65rem', fontWeight: 800 }} />
        </CardContent>
      </Card>

      <Card sx={{ mb: 2, bgcolor: 'rgba(245, 158, 11, 0.08)', borderColor: colors.warning.main }}>
        <CardContent sx={{ p: '14px !important' }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 1 }}>
            <PriorityHighIcon sx={{ color: colors.warning.main, fontSize: 18 }} />
            <Typography variant="subtitle2" sx={{ fontWeight: 700, color: colors.textPrimary }}>
              Email Sequence Follow-up Queue
            </Typography>
          </Box>
          <Typography variant="body2" sx={{ fontSize: '0.78rem', color: colors.textSecondary }}>
            Stage 2 emails are scheduled for 14 leads tomorrow morning at 09:00 AM IST. All templates pre-rendered.
          </Typography>
        </CardContent>
      </Card>
    </Drawer>
  );
}
