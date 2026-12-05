import React, { useState } from 'react';
import {
  Drawer,
  Box,
  Typography,
  IconButton,
  Tabs,
  Tab,
  List,
  ListItem,
  ListItemText,
  ListItemIcon,
  Chip,
  Button,
} from '@mui/material';
import CloseIcon from '@mui/icons-material/Close';
import NotificationsIcon from '@mui/icons-material/Notifications';
import CheckCircleIcon from '@mui/icons-material/CheckCircle';
import ErrorIcon from '@mui/icons-material/Error';
import InfoIcon from '@mui/icons-material/Info';
import { colors } from '../../theme/colors';

export default function NotificationCenter({ open, onClose, notifications = [] }) {
  const [tab, setTab] = useState(0);

  const filtered = notifications.filter(n => {
    if (tab === 1) return n.severity === 'success';
    if (tab === 2) return n.severity === 'error' || n.severity === 'warning';
    return true;
  });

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
          borderLeft: `1px solid ${colors.borderGlow}`,
          p: 2.5,
        },
      }}
    >
      <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 2 }}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
          <NotificationsIcon sx={{ color: colors.primary.light }} />
          <Typography variant="h6" sx={{ fontWeight: 800, color: colors.textPrimary }}>
            Notification Center
          </Typography>
        </Box>
        <IconButton onClick={onClose} size="small" sx={{ color: colors.textSecondary }}>
          <CloseIcon />
        </IconButton>
      </Box>

      <Tabs
        value={tab}
        onChange={(_, v) => setTab(v)}
        sx={{
          minHeight: 36,
          mb: 2,
          '& .MuiTab-root': { textTransform: 'none', fontSize: '0.75rem', minHeight: 36, py: 0 },
        }}
      >
        <Tab label={`All (${notifications.length})`} />
        <Tab label="Success" />
        <Tab label="Alerts" />
      </Tabs>

      <List sx={{ flex: 1, overflowY: 'auto' }}>
        {filtered.length === 0 ? (
          <Box sx={{ py: 6, textAlign: 'center', color: colors.textMuted }}>
            <NotificationsIcon sx={{ fontSize: 40, opacity: 0.3, mb: 1 }} />
            <Typography variant="body2">No notifications in this view</Typography>
          </Box>
        ) : (
          filtered.map((n, i) => (
            <ListItem
              key={i}
              sx={{
                borderRadius: 2,
                mb: 1.5,
                bgcolor: 'rgba(15, 23, 42, 0.6)',
                border: `1px solid ${n.severity === 'error' ? colors.error.border : colors.borderGlow}`,
              }}
            >
              <ListItemIcon sx={{ minWidth: 32 }}>
                {n.severity === 'error' ? (
                  <ErrorIcon sx={{ color: colors.error.main, fontSize: 20 }} />
                ) : n.severity === 'success' ? (
                  <CheckCircleIcon sx={{ color: colors.success.main, fontSize: 20 }} />
                ) : (
                  <InfoIcon sx={{ color: colors.info.main, fontSize: 20 }} />
                )}
              </ListItemIcon>
              <ListItemText
                primary={n.message}
                secondary={n.time ? new Date(n.time).toLocaleTimeString() : 'Just now'}
                primaryTypographyProps={{ fontSize: '0.82rem', fontWeight: 600, color: colors.textPrimary }}
                secondaryTypographyProps={{ fontSize: '0.7rem', color: colors.textMuted, mt: 0.5 }}
              />
            </ListItem>
          ))
        )}
      </List>
    </Drawer>
  );
}
