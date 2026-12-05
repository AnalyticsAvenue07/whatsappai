import React, { useState, useEffect } from 'react';
import { Typography } from '@mui/material';

export default function AnimatedCounter({
  value,
  duration = 900,
  prefix = '',
  suffix = '',
  decimals = 0,
  ...typographyProps
}) {
  const [displayValue, setDisplayValue] = useState(0);

  useEffect(() => {
    let startTimestamp = null;
    const target = typeof value === 'number' ? value : parseFloat(value) || 0;
    const startVal = displayValue;
    const diff = target - startVal;

    if (diff === 0) return;

    let animFrameId;
    const easeOutCubic = (t) => 1 - Math.pow(1 - t, 3);

    const step = (timestamp) => {
      if (!startTimestamp) startTimestamp = timestamp;
      const elapsed = timestamp - startTimestamp;
      const progress = Math.min(elapsed / duration, 1);
      const easedProgress = easeOutCubic(progress);
      const current = startVal + diff * easedProgress;

      setDisplayValue(current);

      if (progress < 1) {
        animFrameId = window.requestAnimationFrame(step);
      } else {
        setDisplayValue(target);
      }
    };

    animFrameId = window.requestAnimationFrame(step);
    return () => {
      if (animFrameId) window.cancelAnimationFrame(animFrameId);
    };
  }, [value, duration]);

  const formatted = decimals > 0
    ? displayValue.toFixed(decimals)
    : Math.round(displayValue).toLocaleString();

  return (
    <Typography
      className="tabular-nums"
      sx={{
        fontVariantNumeric: 'tabular-nums',
        letterSpacing: '-0.02em',
        ...typographyProps.sx,
      }}
      {...typographyProps}
    >
      {prefix}{formatted}{suffix}
    </Typography>
  );
}
