import React from 'react';
import { Box, Typography, Button } from '@mui/material';
import ErrorOutlineIcon from '@mui/icons-material/ErrorOutline';
import RefreshIcon from '@mui/icons-material/Refresh';
import { colors } from '../theme/colors';

export default class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false, error: null };
  }

  static getDerivedStateFromError(error) {
    return { hasError: true, error };
  }

  componentDidCatch(error, errorInfo) {
    const componentName = this.props.componentName || 'Unknown Component';
    console.error(`[ErrorBoundary] Render Error in ${componentName}:`, error, errorInfo);
  }

  handleRetry = () => {
    this.setState({ hasError: false, error: null });
    if (this.props.onReset) {
      this.props.onReset();
    } else {
      window.location.reload();
    }
  };

  render() {
    if (this.state.hasError) {
      const componentName = this.props.componentName || 'this view';
      return (
        <Box
          sx={{
            p: 4,
            m: 3,
            borderRadius: 3,
            bgcolor: 'rgba(239, 68, 68, 0.1)',
            border: '1px solid rgba(239, 68, 68, 0.3)',
            color: colors.textPrimary,
            textAlign: 'center',
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'center',
            justifyContent: 'center',
            minHeight: '400px',
          }}
        >
          <ErrorOutlineIcon sx={{ fontSize: 48, color: colors.error.main, mb: 2 }} />
          <Typography variant="h5" sx={{ fontWeight: 800, mb: 1 }}>
            Something went wrong while rendering {componentName}
          </Typography>
          <Typography variant="body2" sx={{ color: colors.textSecondary, mb: 3, maxWidth: 500 }}>
            {this.state.error?.message || 'An unexpected runtime error occurred.'}
          </Typography>
          <Button
            variant="contained"
            color="primary"
            startIcon={<RefreshIcon />}
            onClick={this.handleRetry}
            sx={{
              background: colors.primary.gradient,
              fontWeight: 700,
            }}
          >
            Retry View
          </Button>
        </Box>
      );
    }

    return this.props.children;
  }
}
