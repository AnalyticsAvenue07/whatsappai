import React from 'react';
import { Box, Skeleton, Grid } from '@mui/material';
import GlassCard from './GlassCard';

export default function LoadingSkeleton({ type = 'cards', count = 4 }) {
  if (type === 'cards') {
    return (
      <Grid container spacing={3}>
        {Array.from({ length: count }).map((_, i) => (
          <Grid item xs={12} sm={6} md={12 / count} key={i}>
            <GlassCard>
              <Skeleton variant="text" width="60%" height={24} sx={{ bgcolor: 'rgba(255,255,255,0.06)' }} />
              <Skeleton variant="rectangular" width="40%" height={40} sx={{ bgcolor: 'rgba(255,255,255,0.06)', my: 1, borderRadius: 1 }} />
              <Skeleton variant="text" width="80%" height={18} sx={{ bgcolor: 'rgba(255,255,255,0.06)' }} />
            </GlassCard>
          </Grid>
        ))}
      </Grid>
    );
  }

  if (type === 'table') {
    return (
      <Box sx={{ width: '100%' }}>
        <Skeleton variant="rectangular" height={48} sx={{ bgcolor: 'rgba(255,255,255,0.08)', borderRadius: 2, mb: 1 }} />
        {Array.from({ length: count }).map((_, i) => (
          <Skeleton key={i} variant="rectangular" height={40} sx={{ bgcolor: 'rgba(255,255,255,0.03)', borderRadius: 1, mb: 1 }} />
        ))}
      </Box>
    );
  }

  if (type === 'chart') {
    return (
      <GlassCard sx={{ height: 340, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
        <Skeleton variant="rectangular" width="95%" height={280} sx={{ bgcolor: 'rgba(255,255,255,0.05)', borderRadius: 2 }} />
      </GlassCard>
    );
  }

  return (
    <Box sx={{ p: 2 }}>
      <Skeleton variant="circular" width={40} height={40} sx={{ bgcolor: 'rgba(255,255,255,0.06)', mb: 2 }} />
      <Skeleton variant="rectangular" height={100} sx={{ bgcolor: 'rgba(255,255,255,0.06)', borderRadius: 2 }} />
    </Box>
  );
}
