import React, { useState } from 'react';
import { SpeedDial, SpeedDialIcon, SpeedDialAction } from '@mui/material';
import ChatIcon from '@mui/icons-material/Chat';
import EmailIcon from '@mui/icons-material/Email';
import AddIcon from '@mui/icons-material/Add';
import RefreshIcon from '@mui/icons-material/Refresh';
import { useNavigate } from 'react-router-dom';
import { colors } from '../../theme/colors';

export default function FloatingActionMenu({ onRefresh }) {
  const [open, setOpen] = useState(false);
  const navigate = useNavigate();

  const actions = [
    { icon: <ChatIcon />, name: 'Quick WhatsApp Message', action: () => navigate('/whatsapp') },
    { icon: <EmailIcon />, name: 'Email Sequences', action: () => navigate('/awareness') },
    { icon: <AddIcon />, name: 'View Lead Roster', action: () => navigate('/leads') },
    { icon: <RefreshIcon />, name: 'Refresh Dashboard', action: () => onRefresh && onRefresh() },
  ];

  return (
    <SpeedDial
      ariaLabel="Quick Action SpeedDial"
      sx={{
        position: 'fixed',
        bottom: 24,
        right: 24,
        '& .MuiFab-primary': {
          bgcolor: colors.primary.main,
          background: colors.primary.gradient,
          boxShadow: '0 8px 24px rgba(99, 102, 241, 0.4)',
          '&:hover': {
            filter: 'brightness(1.1)',
          },
        },
      }}
      icon={<SpeedDialIcon />}
      onClose={() => setOpen(false)}
      onOpen={() => setOpen(true)}
      open={open}
    >
      {actions.map((act) => (
        <SpeedDialAction
          key={act.name}
          icon={act.icon}
          tooltipTitle={act.name}
          onClick={() => {
            setOpen(false);
            act.action();
          }}
          FabProps={{
            sx: {
              bgcolor: colors.surface,
              color: colors.textPrimary,
              border: `1px solid ${colors.borderGlow}`,
              '&:hover': { bgcolor: colors.surfaceLight },
            },
          }}
        />
      ))}
    </SpeedDial>
  );
}
