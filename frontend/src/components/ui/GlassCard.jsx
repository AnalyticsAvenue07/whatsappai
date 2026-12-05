import React from 'react';
import { Card, Box } from '@mui/material';
import { colors } from '../../theme/colors';

export default function GlassCard({ children, sx = {}, hoverGlow = true, onClick, ...props }) {
  return (
    <Card
      onClick={onClick}
      sx={{
        background: colors.glassPaper,
        backdropFilter: 'blur(16px)',
        border: `1px solid ${colors.borderGlow}`,
        borderRadius: 3,
        p: 2.5,
        cursor: onClick ? 'pointer' : 'default',
        transition: 'transform 250ms ease, box-shadow 250ms ease, border-color 250ms ease',
        ...(hoverGlow && {
          '&:hover': {
            borderColor: colors.borderHighlight,
            boxShadow: '0 12px 28px -4px rgba(99, 102, 241, 0.2)',
            transform: 'translateY(-2px)',
          },
        }),
        ...sx,
      }}
      {...props}
    >
      {children}
    </Card>
  );
}
