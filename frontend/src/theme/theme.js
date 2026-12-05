import { createTheme } from '@mui/material/styles';
import { colors } from './colors';
import { typography } from './typography';
import { radius } from './radius';
import { shadows } from './shadows';

export const theme = createTheme({
  palette: {
    mode: 'dark',
    background: {
      default: colors.canvas,
      paper: colors.surface,
    },
    primary: colors.primary,
    secondary: colors.secondary,
    success: colors.success,
    warning: colors.warning,
    error: colors.error,
    info: colors.info,
    text: {
      primary: colors.textPrimary,
      secondary: colors.textSecondary,
      disabled: colors.textMuted,
    },
    divider: colors.borderGlow,
  },
  typography: {
    fontFamily: typography.fontFamily,
    h1: { fontWeight: 800, fontSize: typography.fontSize.h1 },
    h2: { fontWeight: 800, fontSize: typography.fontSize.h2 },
    h3: { fontWeight: 700, fontSize: typography.fontSize.h3 },
    h4: { fontWeight: 700, fontSize: typography.fontSize.xl },
    h5: { fontWeight: 600, fontSize: typography.fontSize.lg },
    h6: { fontWeight: 600, fontSize: typography.fontSize.base },
    button: { textTransform: 'none', fontWeight: 600 },
  },
  shape: {
    borderRadius: 12,
  },
  components: {
    MuiCssBaseline: {
      styleOverrides: {
        body: {
          backgroundColor: colors.canvas,
          color: colors.textPrimary,
          fontFamily: typography.fontFamily,
          overflowX: 'hidden',
        },
      },
    },
    MuiCard: {
      styleOverrides: {
        root: {
          backgroundColor: colors.glassPaper,
          backdropFilter: 'blur(16px)',
          border: `1px solid ${colors.borderGlow}`,
          borderRadius: radius.lg,
          boxShadow: shadows.card,
          transition: 'transform 250ms ease, box-shadow 250ms ease, border-color 250ms ease',
          '&:hover': {
            borderColor: colors.borderHighlight,
            boxShadow: shadows.cardHover,
          },
        },
      },
    },
    MuiPaper: {
      styleOverrides: {
        root: {
          backgroundColor: colors.glassPaper,
          backdropFilter: 'blur(16px)',
          border: `1px solid ${colors.borderGlow}`,
          borderRadius: radius.md,
        },
      },
    },
    MuiButton: {
      styleOverrides: {
        root: {
          borderRadius: radius.sm,
          padding: '8px 16px',
          fontWeight: 600,
          boxShadow: 'none',
          transition: 'all 200ms ease',
          '&:focus-visible': {
            outline: `2px solid ${colors.primary.main}`,
            outlineOffset: '2px',
          },
        },
        containedPrimary: {
          background: colors.primary.gradient,
          '&:hover': {
            boxShadow: shadows.glowPrimary,
            filter: 'brightness(1.1)',
          },
        },
      },
    },
    MuiChip: {
      styleOverrides: {
        root: {
          borderRadius: radius.full,
          fontWeight: 600,
          fontSize: '0.75rem',
        },
      },
    },
    MuiTableCell: {
      styleOverrides: {
        root: {
          borderBottom: `1px solid ${colors.borderGlow}`,
          padding: '12px 16px',
        },
        head: {
          backgroundColor: 'rgba(15, 23, 42, 0.95)',
          color: colors.textSecondary,
          fontWeight: 700,
          fontSize: '0.75rem',
          textTransform: 'uppercase',
          letterSpacing: '0.05em',
        },
      },
    },
  },
});

export default theme;
