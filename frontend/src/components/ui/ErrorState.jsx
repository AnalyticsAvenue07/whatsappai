import React from 'react';
import { Box, Typography, Button, Alert } from '@mui/material';
import ErrorOutlineIcon from '@mui/icons-material/ErrorOutline';
import RefreshIcon from '@mui/icons-material/Refresh';
import { colors } from '../../theme/colors';

export default function ErrorState({
  title = 'Failed to load data',
  message = 'An unexpected error occurred while communicating with the server.',
  onRetry,
}) {
  return (
    <Box
      sx={{
        p: 3,
        borderRadius: 3,
        bgcolor: colors.error.bg,
        border: `1px solid ${colors.error.border}`,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'space-between',
        flexWrap: 'wrap',
        gap: 2,
        my: 2,
      }}
    >
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 2 }}>
        <ErrorOutlineIcon sx={{ color: colors.error.main, fontSize: 32 }} />
        <Box>
          <Typography variant="subtitle1" sx={{ color: colors.textPrimary, fontWeight: 700 }}>
            {title}
          </Typography>
          <Typography variant="body2" sx={{ color: colors.textSecondary, fontSize: '0.82rem' }}>
            {message}
          </Typography>
        </Box>
      </Box>

      {onRetry && (
        <Button
          variant="outlined"
          color="error"
          size="small"
          startIcon={<RefreshIcon />}
          onClick={onRetry}
          sx={{ borderColor: colors.error.main, color: colors.error.light }}
        >
          Retry Connection
        </Button>
      )}
    </Box>
  );
}
