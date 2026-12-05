import React, { useState, useEffect, useCallback } from 'react';
import {
  Box,
  Typography,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TablePagination,
  Chip,
  IconButton,
  Tooltip,
  TextField,
  InputAdornment,
  CircularProgress,
  Alert,
  Collapse,
  Grid,
  Card,
  CardContent,
  Divider,
  Badge,
  Paper,
} from '@mui/material';
import SearchIcon from '@mui/icons-material/Search';
import RefreshIcon from '@mui/icons-material/Refresh';
import ExpandMoreIcon from '@mui/icons-material/ExpandMore';
import ExpandLessIcon from '@mui/icons-material/ExpandLess';
import CheckCircleIcon from '@mui/icons-material/CheckCircle';
import ScheduleIcon from '@mui/icons-material/Schedule';
import ReplyIcon from '@mui/icons-material/Reply';
import CancelIcon from '@mui/icons-material/Cancel';
import EmailIcon from '@mui/icons-material/Email';
import DoneAllIcon from '@mui/icons-material/DoneAll';
import { getAwarenessStatus, getAwarenessSchedulerStats } from '../services/api';
import { colors } from '../theme/colors';

// Modular UI Components
import GlassCard from './ui/GlassCard';
import Breadcrumbs from './ui/Breadcrumbs';

const STATUS_CONFIG = {
  pending: { label: 'Pending', color: colors.warning.main, bg: colors.warning.bg, icon: <ScheduleIcon sx={{ fontSize: 14 }} /> },
  active: { label: 'Active', color: colors.primary.light, bg: 'rgba(99, 102, 241, 0.12)', icon: <EmailIcon sx={{ fontSize: 14 }} /> },
  replied: { label: 'Replied ✓', color: colors.success.main, bg: colors.success.bg, icon: <ReplyIcon sx={{ fontSize: 14 }} /> },
  closed_no_response: { label: 'Closed – No Response', color: colors.textMuted, bg: 'rgba(255, 255, 255, 0.06)', icon: <CancelIcon sx={{ fontSize: 14 }} /> },
  completed: { label: 'Completed', color: colors.secondary.main, bg: 'rgba(139, 92, 246, 0.12)', icon: <DoneAllIcon sx={{ fontSize: 14 }} /> },
  no_sequence: { label: 'No Sequence', color: colors.textMuted, bg: 'rgba(255, 255, 255, 0.04)', icon: null },
};

const STAGE_STATUS_CONFIG = {
  pending: { label: 'Pending', color: colors.warning.main },
  sent: { label: 'Sent', color: colors.primary.light },
  skipped_replied: { label: 'Skipped (Replied)', color: colors.success.main },
  closed_no_response: { label: 'Final Sent', color: colors.textMuted },
  skipped_no_email: { label: 'Skipped (No Email)', color: colors.error.main },
};

function formatDate(dt) {
  if (!dt) return '—';
  return (
    new Date(dt).toLocaleString('en-IN', {
      day: '2-digit',
      month: 'short',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      timeZone: 'Asia/Kolkata',
    }) + ' IST'
  );
}

function SequenceStatusChip({ status }) {
  const cfg = STATUS_CONFIG[status] || STATUS_CONFIG.no_sequence;
  return (
    <Chip
      icon={cfg.icon || undefined}
      label={cfg.label}
      size="small"
      sx={{
        bgcolor: cfg.bg,
        color: cfg.color,
        fontWeight: 700,
        fontSize: '0.72rem',
        px: 0.5,
        '& .MuiChip-icon': { color: cfg.color },
      }}
    />
  );
}

function StageStatusChip({ status }) {
  const cfg = STAGE_STATUS_CONFIG[status] || { label: status, color: colors.textMuted };
  return (
    <Chip
      label={cfg.label}
      size="small"
      variant="outlined"
      sx={{ borderColor: cfg.color, color: cfg.color, fontWeight: 600, fontSize: '0.68rem' }}
    />
  );
}

function StageTimeline({ stages }) {
  return (
    <Box sx={{ p: 2.5, bgcolor: 'rgba(15, 23, 42, 0.8)', borderRadius: 3, my: 1, border: `1px solid ${colors.borderGlow}` }}>
      <Typography variant="caption" sx={{ fontWeight: 800, color: colors.primary.light, mb: 1.5, display: 'block', letterSpacing: '0.08em' }}>
        5-STAGE EMAIL NURTURING PIPELINE
      </Typography>
      <Grid container spacing={1.5}>
        {stages.map((s) => (
          <Grid item xs={12} sm={6} md={2.4} key={s.stage}>
            <Card
              variant="outlined"
              sx={{
                borderLeft: `4px solid ${STAGE_STATUS_CONFIG[s.status]?.color || colors.borderGlow}`,
                bgcolor: colors.surface,
                borderRadius: 2,
              }}
            >
              <CardContent sx={{ p: '10px !important' }}>
                <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 0.5 }}>
                  <Typography variant="caption" sx={{ fontWeight: 800, color: colors.textPrimary, fontSize: '0.75rem' }}>
                    Stage {s.stage}
                  </Typography>
                  <StageStatusChip status={s.status} />
                </Box>
                <Typography variant="body2" sx={{ fontSize: '0.72rem', color: colors.textSecondary, mb: 0.5, lineHeight: 1.3 }}>
                  {s.template_name}
                </Typography>
                <Divider sx={{ my: 0.5, borderColor: colors.borderGlow }} />
                <Typography variant="caption" sx={{ display: 'block', color: colors.textMuted, fontSize: '0.67rem' }}>
                  📅 Scheduled: {formatDate(s.scheduled_at)}
                </Typography>
                {s.sent_at && (
                  <Typography variant="caption" sx={{ display: 'block', color: colors.info.main, fontSize: '0.67rem' }}>
                    ✉️ Sent: {formatDate(s.sent_at)}
                  </Typography>
                )}
                {s.replied && (
                  <Typography variant="caption" sx={{ display: 'block', color: colors.success.main, fontSize: '0.67rem' }}>
                    💬 Replied: {formatDate(s.replied_at)}
                  </Typography>
                )}
              </CardContent>
            </Card>
          </Grid>
        ))}
      </Grid>
    </Box>
  );
}

function AwarenessRow({ row }) {
  const [open, setOpen] = useState(false);

  return (
    <>
      <TableRow hover sx={{ '& td': { py: 1.25 }, cursor: 'pointer' }} onClick={() => setOpen((o) => !o)}>
        <TableCell>
          <IconButton size="small" sx={{ color: colors.textSecondary }}>
            {open ? <ExpandLessIcon fontSize="small" /> : <ExpandMoreIcon fontSize="small" />}
          </IconButton>
        </TableCell>
        <TableCell>
          <Typography variant="body2" sx={{ fontWeight: 700, color: colors.textPrimary }}>
            {row.lead_name || '—'}
          </Typography>
          <Typography variant="caption" sx={{ color: colors.textMuted }}>ID: {row.lead_id}</Typography>
        </TableCell>
        <TableCell>
          <Typography variant="body2" sx={{ color: colors.primary.light, fontSize: '0.82rem' }}>
            {row.lead_email || '—'}
          </Typography>
        </TableCell>
        <TableCell align="center">
          <Badge
            badgeContent={row.current_stage === -1 ? '—' : `S${row.current_stage}`}
            color="primary"
            sx={{ '& .MuiBadge-badge': { fontSize: '0.7rem', fontWeight: 800 } }}
          >
            <EmailIcon sx={{ fontSize: 22, color: colors.textMuted }} />
          </Badge>
        </TableCell>
        <TableCell>
          <Typography variant="body2" sx={{ fontSize: '0.8rem', color: colors.textSecondary }}>
            {row.last_sent_template || '—'}
          </Typography>
          <Typography variant="caption" sx={{ color: colors.textMuted, display: 'block' }}>
            {formatDate(row.last_sent_at)}
          </Typography>
        </TableCell>
        <TableCell align="center">
          {row.replied ? (
            <CheckCircleIcon sx={{ color: colors.success.main, fontSize: 20 }} />
          ) : (
            <Box sx={{ width: 16, height: 16, borderRadius: '50%', bgcolor: 'rgba(255,255,255,0.1)', mx: 'auto' }} />
          )}
        </TableCell>
        <TableCell>
          <Typography variant="caption" sx={{ color: colors.textSecondary, fontSize: '0.75rem' }}>
            {row.next_scheduled_template ? (
              <>
                <ScheduleIcon sx={{ fontSize: 12, mr: 0.5, verticalAlign: 'middle', color: colors.warning.main }} />
                {row.next_scheduled_template}<br />
                <span style={{ color: colors.textMuted }}>{formatDate(row.next_scheduled_at)}</span>
              </>
            ) : (
              '—'
            )}
          </Typography>
        </TableCell>
        <TableCell>
          <SequenceStatusChip status={row.sequence_status} />
        </TableCell>
        <TableCell>
          <Chip
            label={row.lead_status || 'Unknown'}
            size="small"
            sx={{ fontSize: '0.7rem', bgcolor: 'rgba(255,255,255,0.06)', color: colors.textSecondary }}
          />
        </TableCell>
      </TableRow>
      <TableRow>
        <TableCell colSpan={9} sx={{ py: 0, px: 0, border: 0 }}>
          <Collapse in={open} timeout="auto" unmountOnExit>
            <StageTimeline stages={row.stages || []} />
          </Collapse>
        </TableCell>
      </TableRow>
    </>
  );
}

import AnimatedCounter from './ui/AnimatedCounter';

function SummaryStats({ rows }) {
  const total = rows.length;
  const active = rows.filter((r) => r.sequence_status === 'active').length;
  const replied = rows.filter((r) => r.sequence_status === 'replied').length;
  const closed = rows.filter((r) => r.sequence_status === 'closed_no_response').length;
  const pending = rows.filter((r) => r.sequence_status === 'pending').length;

  const stats = [
    { label: 'Total Sequences', value: total, color: colors.primary.light, bg: 'rgba(99, 102, 241, 0.12)' },
    { label: 'Active Sequences', value: active, color: colors.info.main, bg: colors.info.bg },
    { label: 'Pending Window', value: pending, color: colors.warning.main, bg: colors.warning.bg },
    { label: 'Replied Deals', value: replied, color: colors.success.main, bg: colors.success.bg },
    { label: 'Closed / Exhausted', value: closed, color: colors.textMuted, bg: 'rgba(255, 255, 255, 0.05)' },
  ];

  return (
    <Grid container spacing={2} sx={{ mb: 3 }}>
      {stats.map((s) => (
        <Grid item xs={6} sm={4} md key={s.label}>
          <GlassCard hoverGlow={false} sx={{ bgcolor: s.bg, borderLeft: `3px solid ${s.color}` }}>
            <AnimatedCounter
              value={s.value}
              variant="h4"
              sx={{ fontWeight: 800, color: s.color, lineHeight: 1 }}
            />
            <Typography variant="caption" sx={{ color: s.color, fontWeight: 700, mt: 0.5, display: 'block' }}>
              {s.label}
            </Typography>
          </GlassCard>
        </Grid>
      ))}
    </Grid>
  );
}

export default function AwarenessStatus() {
  const [rows, setRows] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(0);
  const [rowsPerPage] = useState(25);
  const [schedulerStats, setSchedulerStats] = useState(null);

  const fetchData = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const [statusData, statsData] = await Promise.all([
        getAwarenessStatus(0, 5000),
        getAwarenessSchedulerStats(),
      ]);
      setRows(statusData);
      setSchedulerStats(statsData);
    } catch (err) {
      console.error('Error fetching awareness data:', err);
      setError(err.message || 'Failed to load awareness sequence data');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchData();
  }, [fetchData]);

  const filtered = rows.filter(
    (r) =>
      !search ||
      (r.lead_name || '').toLowerCase().includes(search.toLowerCase()) ||
      (r.lead_email || '').toLowerCase().includes(search.toLowerCase())
  );

  const paginated = filtered.slice(page * rowsPerPage, page * rowsPerPage + rowsPerPage);

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
      {/* Header */}
      <Box sx={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', flexWrap: 'wrap', gap: 2 }}>
        <Box>
          <Breadcrumbs items={[{ label: 'Email Nurturing Sequences' }]} />
          <Typography variant="h4" sx={{ fontWeight: 800, color: colors.textPrimary, letterSpacing: '-0.02em' }}>
            Awareness Email Sequences
          </Typography>
          <Typography variant="body2" sx={{ color: colors.textSecondary, mt: 0.5 }}>
            Automated 5-stage nurturing sequence • IST send window: 9:00 AM – 9:00 PM
          </Typography>
        </Box>
        <Tooltip title="Refresh sequence status">
          <IconButton onClick={fetchData} disabled={loading} sx={{ bgcolor: colors.glassPaper, border: `1px solid ${colors.borderGlow}` }}>
            {loading ? <CircularProgress size={18} /> : <RefreshIcon />}
          </IconButton>
        </Tooltip>
      </Box>

      {/* Scheduler Health Status Bar */}
      {schedulerStats && (
        <Alert
          severity={schedulerStats.running ? 'success' : 'warning'}
          icon={schedulerStats.in_send_window ? <CheckCircleIcon /> : <ScheduleIcon />}
          sx={{
            bgcolor: schedulerStats.running ? colors.success.bg : colors.warning.bg,
            color: schedulerStats.running ? colors.success.main : colors.warning.main,
            borderRadius: 2.5,
            border: `1px solid ${schedulerStats.running ? colors.success.border : colors.warning.border}`,
            fontSize: '0.82rem',
          }}
        >
          <strong>Scheduler Engine:</strong> {schedulerStats.running ? '🟢 Running' : '🔴 Stopped'} • IST Send Window: {schedulerStats.send_window_ist} • Current IST: {schedulerStats.current_ist_time} • {schedulerStats.in_send_window ? 'Within active send window — emails processing' : 'Outside send window — emails queued'} • Total sent: {schedulerStats.total_sent}
        </Alert>
      )}

      {!loading && !error && <SummaryStats rows={rows} />}

      {/* Search Bar */}
      <Box>
        <TextField
          size="small"
          placeholder="Search sequence by lead name or email address..."
          value={search}
          onChange={(e) => {
            setSearch(e.target.value);
            setPage(0);
          }}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <SearchIcon sx={{ color: colors.textMuted, fontSize: 18 }} />
              </InputAdornment>
            ),
          }}
          sx={{ bgcolor: colors.glassPaper, borderRadius: 2, minWidth: 320 }}
        />
      </Box>

      {error && <Alert severity="error">{error}</Alert>}

      {loading && (
        <Box sx={{ display: 'flex', justifyContent: 'center', py: 8 }}>
          <CircularProgress />
        </Box>
      )}

      {/* Sequence Data Table */}
      {!loading && !error && (
        <Paper elevation={0} sx={{ borderRadius: 3, overflow: 'hidden', border: `1px solid ${colors.borderGlow}`, bgcolor: colors.glassPaper }}>
          <TableContainer>
            <Table stickyHeader size="small">
              <TableHead>
                <TableRow sx={{ '& th': { bgcolor: 'rgba(15, 23, 42, 0.95)', color: colors.textSecondary, fontWeight: 700 } }}>
                  <TableCell width={40}></TableCell>
                  <TableCell>Lead Name</TableCell>
                  <TableCell>Email Address</TableCell>
                  <TableCell align="center">Current Stage</TableCell>
                  <TableCell>Last Sent</TableCell>
                  <TableCell align="center">Replied</TableCell>
                  <TableCell>Next Scheduled</TableCell>
                  <TableCell>Sequence Status</TableCell>
                  <TableCell>CRM Status</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {paginated.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={9} align="center" sx={{ py: 6, color: colors.textMuted }}>
                      {search ? 'No results match your search term.' : 'No active awareness email sequences found. New leads will automatically trigger sequences.'}
                    </TableCell>
                  </TableRow>
                ) : (
                  paginated.map((row) => <AwarenessRow key={row.lead_id} row={row} />)
                )}
              </TableBody>
            </Table>
          </TableContainer>
          <TablePagination
            rowsPerPageOptions={[25]}
            component="div"
            count={filtered.length}
            rowsPerPage={rowsPerPage}
            page={page}
            onPageChange={(_, newPage) => setPage(newPage)}
            sx={{ color: colors.textSecondary }}
          />
        </Paper>
      )}
    </Box>
  );
}
