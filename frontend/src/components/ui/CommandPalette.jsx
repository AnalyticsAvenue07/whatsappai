import React, { useState, useEffect } from 'react';
import {
  Dialog,
  Box,
  TextField,
  InputAdornment,
  List,
  ListItem,
  ListItemIcon,
  ListItemText,
  Typography,
  Chip,
} from '@mui/material';
import SearchIcon from '@mui/icons-material/Search';
import DashboardIcon from '@mui/icons-material/Dashboard';
import PeopleIcon from '@mui/icons-material/People';
import ChatIcon from '@mui/icons-material/Chat';
import EmailIcon from '@mui/icons-material/Email';
import SpeedIcon from '@mui/icons-material/Speed';
import { useNavigate } from 'react-router-dom';
import { colors } from '../../theme/colors';

const COMMANDS = [
  { id: 'nav-dash', label: 'Go to Dashboard', category: 'Navigation', icon: <DashboardIcon />, path: '/dashboard' },
  { id: 'nav-leads', label: 'Go to Lead Management', category: 'Navigation', icon: <PeopleIcon />, path: '/leads' },
  { id: 'nav-wa', label: 'Go to WhatsApp Communication', category: 'Navigation', icon: <ChatIcon />, path: '/whatsapp' },
  { id: 'nav-awareness', label: 'Go to Email Awareness Sequences', category: 'Navigation', icon: <EmailIcon />, path: '/awareness' },
  { id: 'act-broadcast', label: 'Send WhatsApp Group Broadcast', category: 'Actions', icon: <ChatIcon />, path: '/whatsapp' },
  { id: 'act-health', label: 'Check System Health & Latency', category: 'System', icon: <SpeedIcon />, path: '/dashboard' },
];

export default function CommandPalette({ open, onClose }) {
  const [query, setQuery] = useState('');
  const navigate = useNavigate();

  useEffect(() => {
    if (open) setQuery('');
  }, [open]);

  const filtered = COMMANDS.filter(cmd =>
    cmd.label.toLowerCase().includes(query.toLowerCase()) ||
    cmd.category.toLowerCase().includes(query.toLowerCase())
  );

  const handleSelect = (cmd) => {
    onClose();
    if (cmd.path) {
      navigate(cmd.path);
    }
  };

  return (
    <Dialog
      open={open}
      onClose={onClose}
      fullWidth
      maxWidth="sm"
      PaperProps={{
        sx: {
          bgcolor: colors.surface,
          backgroundImage: 'none',
          border: `1px solid ${colors.borderHighlight}`,
          borderRadius: 4,
          boxShadow: '0 24px 48px -12px rgba(0, 0, 0, 0.8)',
          overflow: 'hidden',
        },
      }}
    >
      <Box sx={{ p: 2, borderBottom: `1px solid ${colors.borderGlow}` }}>
        <TextField
          autoFocus
          fullWidth
          variant="standard"
          placeholder="Type a command or search (e.g. Dashboard, WhatsApp, Leads)..."
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          InputProps={{
            disableUnderline: true,
            startAdornment: (
              <InputAdornment position="start">
                <SearchIcon sx={{ color: colors.primary.light }} />
              </InputAdornment>
            ),
            endAdornment: (
              <InputAdornment position="end">
                <Chip label="ESC" size="small" sx={{ bgcolor: 'rgba(255,255,255,0.08)', color: colors.textSecondary, fontSize: '0.65rem' }} />
              </InputAdornment>
            ),
            sx: { color: colors.textPrimary, fontSize: '1rem' }
          }}
        />
      </Box>

      <List sx={{ maxH: 360, overflowY: 'auto', p: 1 }}>
        {filtered.length === 0 ? (
          <Box sx={{ p: 3, textAlign: 'center', color: colors.textMuted }}>
            <Typography variant="body2">No matching commands found</Typography>
          </Box>
        ) : (
          filtered.map((cmd) => (
            <ListItem
              button
              key={cmd.id}
              onClick={() => handleSelect(cmd)}
              sx={{
                borderRadius: 2,
                mb: 0.5,
                '&:hover': {
                  bgcolor: 'rgba(99, 102, 241, 0.15)',
                },
              }}
            >
              <ListItemIcon sx={{ color: colors.primary.light, minWidth: 36 }}>
                {cmd.icon}
              </ListItemIcon>
              <ListItemText
                primary={cmd.label}
                primaryTypographyProps={{ fontSize: '0.875rem', fontWeight: 600, color: colors.textPrimary }}
              />
              <Chip label={cmd.category} size="small" variant="outlined" sx={{ borderColor: colors.borderGlow, color: colors.textMuted, fontSize: '0.65rem' }} />
            </ListItem>
          ))
        )}
      </List>
    </Dialog>
  );
}
