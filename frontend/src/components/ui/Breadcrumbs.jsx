import React from 'react';
import { Breadcrumbs as MUIBreadcrumbs, Link, Typography } from '@mui/material';
import NavigateNextIcon from '@mui/icons-material/NavigateNext';
import HomeIcon from '@mui/icons-material/Home';
import { useNavigate } from 'react-router-dom';
import { colors } from '../../theme/colors';

export default function Breadcrumbs({ items = [] }) {
  const navigate = useNavigate();

  return (
    <MUIBreadcrumbs
      separator={<NavigateNextIcon fontSize="small" sx={{ color: colors.textMuted }} />}
      sx={{ mb: 1 }}
    >
      <Link
        underline="hover"
        sx={{ display: 'flex', alignItems: 'center', color: colors.textMuted, cursor: 'pointer', fontSize: '0.75rem', fontWeight: 600 }}
        onClick={() => navigate('/dashboard')}
      >
        <HomeIcon sx={{ mr: 0.5, fontSize: 14 }} />
        Dashboard
      </Link>
      {items.map((item, i) => {
        const isLast = i === items.length - 1;
        return isLast ? (
          <Typography key={i} sx={{ color: colors.textPrimary, fontSize: '0.75rem', fontWeight: 700 }}>
            {item.label}
          </Typography>
        ) : (
          <Link
            key={i}
            underline="hover"
            sx={{ color: colors.textMuted, cursor: 'pointer', fontSize: '0.75rem', fontWeight: 600 }}
            onClick={() => item.path && navigate(item.path)}
          >
            {item.label}
          </Link>
        );
      })}
    </MUIBreadcrumbs>
  );
}
