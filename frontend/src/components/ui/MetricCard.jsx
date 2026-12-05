import React from 'react';
import { Box, Typography, Avatar } from '@mui/material';
import GlassCard from './GlassCard';
import AnimatedCounter from './AnimatedCounter';
import { colors } from '../../theme/colors';

export default function MetricCard({
  title,
  value,
  icon: Icon,
  trend,
  trendLabel = 'vs last period',
  accentColor = colors.primary.main,
  accentBg = 'rgba(99, 102, 241, 0.12)',
  liveBadge = false,
}) {
  const isPositive = trend > 0;
  const isNegative = trend < 0;

  return (
    <GlassCard
      sx={{
        position: 'relative',
        overflow: 'hidden',
        borderLeft: `4px solid ${accentColor}`,
        background: `linear-gradient(135deg, ${accentBg} 0%, rgba(15, 23, 42, 0.75) 100%)`,
        transition: 'all 250ms cubic-bezier(0.4, 0, 0.2, 1)',
        '&:hover': {
          transform: 'translateY(-3px)',
          boxShadow: `0 12px 28px -6px ${accentColor}33`,
          borderColor: accentColor,
        },
      }}
    >
      {/* Top subtle glow line */}
      <Box
        sx={{
          position: 'absolute',
          top: 0,
          left: 0,
          right: 0,
          height: '2px',
          background: `linear-gradient(90deg, ${accentColor} 0%, transparent 100%)`,
        }}
      />

      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
        <Box>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <Typography
              variant="caption"
              sx={{
                color: colors.textSecondary,
                fontWeight: 800,
                letterSpacing: '0.07em',
                textTransform: 'uppercase',
                fontSize: '0.73rem',
              }}
            >
              {title}
            </Typography>
            {liveBadge && (
              <Box
                sx={{
                  width: 6,
                  height: 6,
                  borderRadius: '50%',
                  bgcolor: colors.success.main,
                  boxShadow: `0 0 8px ${colors.success.main}`,
                }}
              />
            )}
          </Box>
          <AnimatedCounter
            value={value}
            variant="h3"
            sx={{
              fontWeight: 800,
              color: colors.textPrimary,
              mt: 0.75,
              lineHeight: 1,
              fontSize: { xs: '1.75rem', sm: '2.1rem' },
              letterSpacing: '-0.03em',
            }}
          />
        </Box>
        {Icon && (
          <Avatar
            sx={{
              bgcolor: accentBg,
              color: accentColor,
              width: 46,
              height: 46,
              borderRadius: 2.5,
              border: `1px solid ${accentColor}40`,
              boxShadow: `0 4px 12px ${accentColor}25`,
            }}
          >
            <Icon fontSize="medium" />
          </Avatar>
        )}
      </Box>

      {trend !== undefined && (
        <Box sx={{ display: 'flex', alignItems: 'center', mt: 2.2, gap: 1 }}>
          <Box
            sx={{
              px: 1.1,
              py: 0.3,
              borderRadius: 1.5,
              fontSize: '0.72rem',
              fontWeight: 800,
              bgcolor: isPositive ? colors.success.bg : isNegative ? colors.error.bg : 'rgba(255,255,255,0.06)',
              color: isPositive ? colors.success.main : isNegative ? colors.error.main : colors.textSecondary,
              border: `1px solid ${isPositive ? colors.success.border : isNegative ? colors.error.border : colors.borderGlow}`,
              display: 'inline-flex',
              alignItems: 'center',
            }}
          >
            {isPositive ? '↑ +' : isNegative ? '↓ ' : ''}{trend}%
          </Box>
          <Typography variant="caption" sx={{ color: colors.textMuted, fontSize: '0.72rem', fontWeight: 600 }}>
            {trendLabel}
          </Typography>
        </Box>
      )}
    </GlassCard>
  );
}
