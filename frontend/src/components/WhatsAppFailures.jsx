import React, { useState, useEffect, useCallback } from 'react';
import {
  Box,
  Typography,
  TextField,
  InputAdornment,
  IconButton,
  Avatar,
  Button,
  Chip,
  Tooltip,
  Paper,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TablePagination,
  ToggleButtonGroup,
  ToggleButton,
  MenuItem,
  Select,
  FormControl,
  InputLabel,
  CircularProgress,
  Alert,
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Divider,
} from '@mui/material';
import SearchIcon from '@mui/icons-material/Search';
import ClearIcon from '@mui/icons-material/Clear';
import RefreshIcon from '@mui/icons-material/Refresh';
import ErrorOutlineIcon from '@mui/icons-material/ErrorOutline';
import PeopleIcon from '@mui/icons-material/People';
import ChatIcon from '@mui/icons-material/Chat';
import InfoOutlinedIcon from '@mui/icons-material/InfoOutlined';
import VisibilityIcon from '@mui/icons-material/Visibility';
import WarningAmberIcon from '@mui/icons-material/WarningAmber';
import BlockIcon from '@mui/icons-material/Block';
import SmsFailedIcon from '@mui/icons-material/SmsFailed';
import TodayIcon from '@mui/icons-material/Today';
import AccessTimeIcon from '@mui/icons-material/AccessTime';

import {
  getWhatsAppFailureSummary,
  getWhatsAppFailedLeads,
  getWhatsAppFailedMessages,
  getWhatsAppFailureDetail,
} from '../services/api';
import { useNavigate } from 'react-router-dom';
import { colors } from '../theme/colors';
import Breadcrumbs from './ui/Breadcrumbs';
import EmptyState from './ui/EmptyState';
import LoadingSkeleton from './ui/LoadingSkeleton';

// ── Failure category chip colours ─────────────────────────────────────────

const CATEGORY_STYLES = {
  RECIPIENT_ERROR: {
    label: 'Recipient Unreachable',
    bg: 'rgba(239, 68, 68, 0.15)',
    color: colors.error.light,
    border: colors.error.border,
  },
  POLICY_RESTRICTION: {
    label: 'Policy / Window',
    bg: 'rgba(245, 158, 11, 0.15)',
    color: colors.warning.light,
    border: colors.warning.border,
  },
  TEMPLATE_ERROR: {
    label: 'Template Rejected',
    bg: 'rgba(139, 92, 246, 0.15)',
    color: colors.secondary.light,
    border: 'rgba(139, 92, 246, 0.3)',
  },
  AUTH_ERROR: {
    label: 'Auth / Account Error',
    bg: 'rgba(239, 68, 68, 0.12)',
    color: '#f87171',
    border: 'rgba(239, 68, 68, 0.25)',
  },
  RATE_LIMIT: {
    label: 'Rate Limit',
    bg: 'rgba(6, 182, 212, 0.12)',
    color: colors.info.light,
    border: colors.info.border,
  },
  TRANSIENT_ERROR: {
    label: 'Transient Error',
    bg: 'rgba(100, 116, 139, 0.15)',
    color: colors.textSecondary,
    border: 'rgba(100, 116, 139, 0.3)',
  },
  UNKNOWN_FAILURE: {
    label: 'Unknown',
    bg: 'rgba(100, 116, 139, 0.10)',
    color: colors.textMuted,
    border: 'rgba(100, 116, 139, 0.2)',
  },
};

function FailureCategoryChip({ category }) {
  const style = CATEGORY_STYLES[category] || CATEGORY_STYLES.UNKNOWN_FAILURE;
  return (
    <Chip
      label={style.label}
      size="small"
      sx={{
        bgcolor: style.bg,
        color: style.color,
        border: `1px solid ${style.border}`,
        fontWeight: 700,
        fontSize: '0.67rem',
        height: 20,
      }}
    />
  );
}

// ── Summary card component ─────────────────────────────────────────────────

function SummaryCard({ icon, title, value, subtitle, color, loading }) {
  return (
    <Paper
      elevation={0}
      sx={{
        flex: '1 1 200px',
        p: 2.5,
        borderRadius: 3,
        border: `1px solid ${colors.borderGlow}`,
        bgcolor: colors.glassPaper,
        display: 'flex',
        alignItems: 'flex-start',
        gap: 2,
      }}
    >
      <Box
        sx={{
          width: 44,
          height: 44,
          borderRadius: 2.5,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          bgcolor: color ? `${color}20` : 'rgba(239, 68, 68, 0.12)',
          border: `1px solid ${color ? `${color}40` : 'rgba(239, 68, 68, 0.25)'}`,
          flexShrink: 0,
        }}
      >
        {React.cloneElement(icon, {
          sx: { color: color || colors.error.main, fontSize: 22 },
        })}
      </Box>
      <Box>
        <Typography variant="caption" sx={{ color: colors.textMuted, fontWeight: 600, fontSize: '0.75rem', textTransform: 'uppercase', letterSpacing: '0.04em' }}>
          {title}
        </Typography>
        {loading ? (
          <Box sx={{ mt: 0.5 }}><CircularProgress size={16} sx={{ color: colors.textMuted }} /></Box>
        ) : (
          <Typography variant="h5" sx={{ fontWeight: 800, color: colors.textPrimary, lineHeight: 1.2, mt: 0.25 }}>
            {value ?? '—'}
          </Typography>
        )}
        {subtitle && (
          <Typography variant="caption" sx={{ color: colors.textSecondary, fontSize: '0.72rem', display: 'block', mt: 0.25 }}>
            {subtitle}
          </Typography>
        )}
      </Box>
    </Paper>
  );
}

// ── Message Detail Dialog ──────────────────────────────────────────────────

function MessageDetailDialog({ open, messageId, onClose }) {
  const [detail, setDetail] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!open || !messageId) return;
    setLoading(true);
    setDetail(null);
    setError(null);
    getWhatsAppFailureDetail(messageId)
      .then(setDetail)
      .catch((err) => setError(err?.response?.data?.detail || 'Failed to load details'))
      .finally(() => setLoading(false));
  }, [open, messageId]);

  const labelSx = { color: colors.textMuted, fontSize: '0.75rem', fontWeight: 600, mb: 0.25 };
  const valueSx = { color: colors.textPrimary, fontSize: '0.87rem', wordBreak: 'break-word' };

  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth="sm"
      fullWidth
      PaperProps={{
        sx: {
          bgcolor: colors.surface,
          border: `1px solid ${colors.borderGlow}`,
          borderRadius: 3,
        },
      }}
    >
      <DialogTitle sx={{ color: colors.textPrimary, fontWeight: 800, pb: 1 }}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
          <SmsFailedIcon sx={{ color: colors.error.main }} />
          Message Failure Details
        </Box>
      </DialogTitle>
      <Divider sx={{ borderColor: colors.borderGlow }} />
      <DialogContent sx={{ pt: 2.5 }}>
        {loading && <Box sx={{ textAlign: 'center', py: 3 }}><CircularProgress sx={{ color: colors.primary.main }} /></Box>}
        {error && <Alert severity="error" sx={{ bgcolor: colors.error.bg }}>{error}</Alert>}
        {detail && (
          <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
            {/* Lead info */}
            <Paper elevation={0} sx={{ p: 2, borderRadius: 2, bgcolor: 'rgba(255,255,255,0.03)', border: `1px solid ${colors.borderGlow}` }}>
              <Typography variant="caption" sx={{ ...labelSx, mb: 1 }}>LEAD INFORMATION</Typography>
              <Box sx={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 1 }}>
                <Box><Typography sx={labelSx}>Name</Typography><Typography sx={valueSx}>{detail.lead_name}</Typography></Box>
                <Box><Typography sx={labelSx}>Phone</Typography><Typography sx={{ ...valueSx, fontFamily: 'monospace', color: colors.primary.light }}>{detail.phone || '—'}</Typography></Box>
                <Box><Typography sx={labelSx}>Email</Typography><Typography sx={valueSx}>{detail.email || '—'}</Typography></Box>
                <Box><Typography sx={labelSx}>Lead Status</Typography><Typography sx={valueSx}>{detail.lead_status || '—'}</Typography></Box>
              </Box>
            </Paper>

            {/* Failure info */}
            <Paper elevation={0} sx={{ p: 2, borderRadius: 2, bgcolor: 'rgba(239, 68, 68, 0.05)', border: `1px solid ${colors.error.border}` }}>
              <Typography variant="caption" sx={{ ...labelSx, mb: 1 }}>FAILURE DETAILS</Typography>
              <Box sx={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 1 }}>
                <Box><Typography sx={labelSx}>Error Code</Typography><Typography sx={{ ...valueSx, fontFamily: 'monospace', color: colors.error.light, fontWeight: 800 }}>{detail.provider_error_code ?? '—'}</Typography></Box>
                <Box><Typography sx={labelSx}>Category</Typography><FailureCategoryChip category={detail.failure_category} /></Box>
                <Box sx={{ gridColumn: '1/-1' }}><Typography sx={labelSx}>Error Title</Typography><Typography sx={valueSx}>{detail.provider_error_title || '—'}</Typography></Box>
                <Box sx={{ gridColumn: '1/-1' }}><Typography sx={labelSx}>Error Message</Typography><Typography sx={valueSx}>{detail.provider_error_message || '—'}</Typography></Box>
                <Box sx={{ gridColumn: '1/-1' }}><Typography sx={labelSx}>Details</Typography><Typography sx={valueSx}>{detail.provider_error_details || '—'}</Typography></Box>
                <Box sx={{ gridColumn: '1/-1' }}><Typography sx={labelSx}>Failure Reason (Stored)</Typography><Typography sx={valueSx}>{detail.failure_reason || '—'}</Typography></Box>
              </Box>
            </Paper>

            {/* Message info */}
            <Paper elevation={0} sx={{ p: 2, borderRadius: 2, bgcolor: 'rgba(255,255,255,0.02)', border: `1px solid ${colors.borderGlow}` }}>
              <Typography variant="caption" sx={{ ...labelSx, mb: 1 }}>MESSAGE INFORMATION</Typography>
              <Box sx={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 1 }}>
                <Box><Typography sx={labelSx}>Message Type</Typography><Typography sx={valueSx}>{detail.message_type || '—'}</Typography></Box>
                <Box><Typography sx={labelSx}>Template</Typography><Typography sx={valueSx}>{detail.template_name || '—'}</Typography></Box>
                <Box sx={{ gridColumn: '1/-1' }}><Typography sx={labelSx}>WAMID</Typography><Typography sx={{ ...valueSx, fontFamily: 'monospace', fontSize: '0.78rem', color: colors.textSecondary }}>{detail.wamid || '—'}</Typography></Box>
                <Box><Typography sx={labelSx}>Delivery Status</Typography><Typography sx={valueSx}>{detail.delivery_status || '—'}</Typography></Box>
                <Box><Typography sx={labelSx}>Provider Status</Typography><Typography sx={valueSx}>{detail.provider_status || '—'}</Typography></Box>
                <Box><Typography sx={labelSx}>Failed At</Typography><Typography sx={valueSx}>{detail.failed_at ? new Date(detail.failed_at).toLocaleString('en-IN') : '—'}</Typography></Box>
                <Box><Typography sx={labelSx}>Retry Count</Typography><Typography sx={valueSx}>{detail.retry_count ?? 0}</Typography></Box>
              </Box>
            </Paper>
          </Box>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, py: 2 }}>
        <Button onClick={onClose} variant="outlined" sx={{ borderColor: colors.borderGlow, color: colors.textSecondary }}>
          Close
        </Button>
      </DialogActions>
    </Dialog>
  );
}

// ── Main WhatsAppFailures component ───────────────────────────────────────

const FAILURE_CATEGORIES = [
  { value: '', label: 'All Categories' },
  { value: 'RECIPIENT_ERROR', label: 'Recipient Unreachable' },
  { value: 'POLICY_RESTRICTION', label: 'Policy / Window Restriction' },
  { value: 'TEMPLATE_ERROR', label: 'Template Rejected' },
  { value: 'AUTH_ERROR', label: 'Auth / Account Error' },
  { value: 'RATE_LIMIT', label: 'Rate Limit' },
];

export default function WhatsAppFailures() {
  const navigate = useNavigate();

  // View mode: 'leads' (one row per lead) or 'messages' (one row per message)
  const [viewMode, setViewMode] = useState('leads');

  // Summary
  const [summary, setSummary] = useState(null);
  const [summaryLoading, setSummaryLoading] = useState(true);

  // Table data
  const [records, setRecords] = useState([]);
  const [total, setTotal] = useState(0);
  const [totalPages, setTotalPages] = useState(1);
  const [tableLoading, setTableLoading] = useState(true);
  const [tableError, setTableError] = useState(null);

  // Pagination (0-indexed for MUI TablePagination)
  const [page, setPage] = useState(0);
  const [rowsPerPage, setRowsPerPage] = useState(10);

  // Filters
  const [search, setSearch] = useState('');
  const [failureCategory, setFailureCategory] = useState('');
  const [messageType, setMessageType] = useState('');
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');

  // Detail dialog
  const [detailOpen, setDetailOpen] = useState(false);
  const [selectedMessageId, setSelectedMessageId] = useState(null);

  // Refreshing flag
  const [refreshing, setRefreshing] = useState(false);

  // ── Fetch summary ────────────────────────────────────────────────────────
  const fetchSummary = useCallback(async () => {
    setSummaryLoading(true);
    try {
      const data = await getWhatsAppFailureSummary();
      setSummary(data);
    } catch (err) {
      console.error('Error loading failure summary:', err);
    } finally {
      setSummaryLoading(false);
    }
  }, []);

  // ── Fetch table data ─────────────────────────────────────────────────────
  const fetchTableData = useCallback(async (silent = false) => {
    if (!silent) setTableLoading(true);
    setTableError(null);
    try {
      const params = {
        page: page + 1, // API is 1-indexed
        page_size: rowsPerPage,
        search: search.trim(),
        failure_category: failureCategory,
        message_type: messageType.trim(),
        start_date: startDate,
        end_date: endDate,
        sort_by: 'failed_at',
        sort_order: 'desc',
      };
      const fetcher = viewMode === 'leads' ? getWhatsAppFailedLeads : getWhatsAppFailedMessages;
      const data = await fetcher(params);
      setRecords(data.records || []);
      setTotal(data.total || 0);
      setTotalPages(data.total_pages || 1);
    } catch (err) {
      console.error('Error loading failure data:', err);
      setTableError(err?.response?.data?.detail || 'Failed to load failure data. Please try again.');
    } finally {
      setTableLoading(false);
      setRefreshing(false);
    }
  }, [page, rowsPerPage, search, failureCategory, messageType, startDate, endDate, viewMode]);

  // Initial load
  useEffect(() => {
    fetchSummary();
  }, [fetchSummary]);

  useEffect(() => {
    fetchTableData();
  }, [fetchTableData]);

  // Reset page on filter/search changes
  const handleSearchChange = (value) => {
    setSearch(value);
    setPage(0);
  };
  const handleCategoryChange = (value) => {
    setFailureCategory(value);
    setPage(0);
  };
  const handleMessageTypeChange = (value) => {
    setMessageType(value);
    setPage(0);
  };
  const handleStartDateChange = (value) => {
    setStartDate(value);
    setPage(0);
  };
  const handleEndDateChange = (value) => {
    setEndDate(value);
    setPage(0);
  };
  const handleViewModeChange = (_, newMode) => {
    if (newMode) {
      setViewMode(newMode);
      setPage(0);
    }
  };

  const handleRefresh = () => {
    setRefreshing(true);
    fetchSummary();
    fetchTableData();
  };

  // ── Format timestamp ─────────────────────────────────────────────────────
  const formatDate = (iso) => {
    if (!iso) return '—';
    return new Date(iso).toLocaleString('en-IN', {
      day: '2-digit', month: 'short', year: 'numeric',
      hour: '2-digit', minute: '2-digit',
    });
  };

  const formatMostRecent = (iso) => {
    if (!iso) return 'None';
    return new Date(iso).toLocaleString('en-IN', {
      day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit',
    });
  };

  // ── Render ───────────────────────────────────────────────────────────────
  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
      {/* Header */}
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: 2 }}>
        <Box>
          <Breadcrumbs items={[{ label: 'WhatsApp Message Failures' }]} />
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, mt: 0.5 }}>
            <Typography variant="h4" sx={{ fontWeight: 800, color: colors.textPrimary, letterSpacing: '-0.025em' }}>
              WhatsApp Message Failures
            </Typography>
            {summary && summary.total_failed_messages > 0 && (
              <Chip
                icon={<ErrorOutlineIcon sx={{ fontSize: 14 }} />}
                label={`${summary.total_failed_messages} Failures`}
                size="small"
                sx={{
                  bgcolor: 'rgba(239, 68, 68, 0.15)',
                  color: colors.error.light,
                  border: `1px solid ${colors.error.border}`,
                  fontWeight: 800,
                  fontSize: '0.72rem',
                }}
              />
            )}
          </Box>
          <Typography variant="body2" sx={{ color: colors.textSecondary, mt: 0.5 }}>
            Monitor leads whose WhatsApp messages were rejected or blocked by Meta/WhatsApp and review the reasons for failure.
          </Typography>
        </Box>

        <Button
          variant="outlined"
          size="small"
          startIcon={
            <RefreshIcon
              sx={{
                animation: refreshing ? 'spin 1s linear infinite' : 'none',
                fontSize: 18,
              }}
            />
          }
          onClick={handleRefresh}
          disabled={refreshing}
          sx={{
            borderColor: colors.borderGlow,
            color: colors.textSecondary,
            bgcolor: 'rgba(255, 255, 255, 0.03)',
            borderRadius: 2,
            px: 2,
            py: 0.8,
            '&:hover': { borderColor: colors.primary.light, color: colors.textPrimary },
          }}
        >
          {refreshing ? 'Refreshing...' : 'Refresh'}
        </Button>
      </Box>

      {/* Summary Cards */}
      <Box sx={{ display: 'flex', gap: 2, flexWrap: 'wrap' }}>
        <SummaryCard
          icon={<PeopleIcon />}
          title="Total Failed Leads"
          value={summary?.total_failed_leads?.toLocaleString()}
          subtitle="Unique leads with Meta rejection"
          color={colors.error.main}
          loading={summaryLoading}
        />
        <SummaryCard
          icon={<SmsFailedIcon />}
          title="Failed Messages"
          value={summary?.total_failed_messages?.toLocaleString()}
          subtitle="Total rejected message attempts"
          color={colors.warning.main}
          loading={summaryLoading}
        />
        <SummaryCard
          icon={<TodayIcon />}
          title="Failures Today"
          value={summary?.failures_today?.toLocaleString()}
          subtitle="Rejections recorded today (IST)"
          color={colors.info.main}
          loading={summaryLoading}
        />
        <SummaryCard
          icon={<AccessTimeIcon />}
          title="Most Recent Failure"
          value={formatMostRecent(summary?.most_recent_failure)}
          subtitle={summary?.most_recent_failure ? 'Latest rejection timestamp' : 'No failures recorded'}
          color={colors.secondary.main}
          loading={summaryLoading}
        />
      </Box>

      {/* Filters & Controls */}
      <Paper
        elevation={0}
        sx={{
          p: 2,
          borderRadius: 3,
          border: `1px solid ${colors.borderGlow}`,
          bgcolor: colors.glassPaper,
        }}
      >
        <Box sx={{ display: 'flex', gap: 1.5, flexWrap: 'wrap', alignItems: 'center' }}>
          {/* Search */}
          <TextField
            size="small"
            placeholder="Search name, phone, error code..."
            value={search}
            onChange={(e) => handleSearchChange(e.target.value)}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <SearchIcon sx={{ color: colors.textMuted, fontSize: 18 }} />
                </InputAdornment>
              ),
              endAdornment: search ? (
                <InputAdornment position="end">
                  <IconButton size="small" onClick={() => handleSearchChange('')}>
                    <ClearIcon sx={{ fontSize: 16, color: colors.textMuted }} />
                  </IconButton>
                </InputAdornment>
              ) : null,
            }}
            sx={{
              bgcolor: colors.glassPaper,
              borderRadius: 2.5,
              minWidth: { xs: 200, md: 280 },
              '& .MuiOutlinedInput-root': { borderRadius: 2.5, borderColor: colors.borderGlow, fontSize: '0.85rem' },
            }}
          />

          {/* Failure Category */}
          <FormControl size="small" sx={{ minWidth: 180 }}>
            <InputLabel sx={{ color: colors.textMuted }}>Failure Category</InputLabel>
            <Select
              value={failureCategory}
              label="Failure Category"
              onChange={(e) => handleCategoryChange(e.target.value)}
              sx={{
                bgcolor: colors.glassPaper,
                borderRadius: 2.5,
                color: colors.textPrimary,
                '& .MuiOutlinedInput-notchedOutline': { borderColor: colors.borderGlow },
                fontSize: '0.85rem',
              }}
            >
              {FAILURE_CATEGORIES.map((c) => (
                <MenuItem key={c.value} value={c.value}>{c.label}</MenuItem>
              ))}
            </Select>
          </FormControl>

          {/* Date range */}
          <TextField
            size="small"
            type="date"
            label="From Date"
            value={startDate}
            onChange={(e) => handleStartDateChange(e.target.value)}
            InputLabelProps={{ shrink: true }}
            sx={{
              bgcolor: colors.glassPaper,
              borderRadius: 2.5,
              '& .MuiOutlinedInput-root': { borderRadius: 2.5, fontSize: '0.85rem' },
            }}
          />
          <TextField
            size="small"
            type="date"
            label="To Date"
            value={endDate}
            onChange={(e) => handleEndDateChange(e.target.value)}
            InputLabelProps={{ shrink: true }}
            sx={{
              bgcolor: colors.glassPaper,
              borderRadius: 2.5,
              '& .MuiOutlinedInput-root': { borderRadius: 2.5, fontSize: '0.85rem' },
            }}
          />

          {/* View toggle */}
          <Box sx={{ ml: 'auto' }}>
            <ToggleButtonGroup
              value={viewMode}
              exclusive
              onChange={handleViewModeChange}
              size="small"
              sx={{
                bgcolor: 'rgba(255,255,255,0.03)',
                border: `1px solid ${colors.borderGlow}`,
                borderRadius: 2,
                '& .MuiToggleButton-root': {
                  color: colors.textSecondary,
                  borderColor: 'transparent',
                  fontWeight: 700,
                  fontSize: '0.78rem',
                  px: 1.5,
                  py: 0.5,
                  '&.Mui-selected': {
                    bgcolor: 'rgba(99, 102, 241, 0.15)',
                    color: colors.primary.light,
                  },
                },
              }}
            >
              <ToggleButton value="leads">
                <PeopleIcon sx={{ fontSize: 16, mr: 0.5 }} />
                Lead View
              </ToggleButton>
              <ToggleButton value="messages">
                <ChatIcon sx={{ fontSize: 16, mr: 0.5 }} />
                Message View
              </ToggleButton>
            </ToggleButtonGroup>
          </Box>
        </Box>
      </Paper>

      {/* Table */}
      <Paper
        elevation={0}
        sx={{
          borderRadius: 3,
          overflow: 'hidden',
          border: `1px solid ${colors.borderGlow}`,
          bgcolor: colors.glassPaper,
        }}
      >
        {/* Table header with count */}
        <Box
          sx={{
            p: 2,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            borderBottom: `1px solid ${colors.borderGlow}`,
          }}
        >
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <ErrorOutlineIcon sx={{ color: colors.error.main, fontSize: 18 }} />
            <Typography variant="body2" sx={{ color: colors.textSecondary, fontWeight: 700 }}>
              {viewMode === 'leads' ? 'Failed Leads' : 'Failed Messages'}
            </Typography>
            {!tableLoading && (
              <Chip
                label={`${total} total`}
                size="small"
                sx={{ height: 18, fontSize: '0.65rem', bgcolor: 'rgba(239,68,68,0.12)', color: colors.error.light, fontWeight: 700 }}
              />
            )}
          </Box>
          <Tooltip title="Only messages with confirmed Meta/WhatsApp error codes are shown. Transient network errors and ambiguous failures are excluded.">
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, cursor: 'help' }}>
              <InfoOutlinedIcon sx={{ color: colors.textMuted, fontSize: 16 }} />
              <Typography variant="caption" sx={{ color: colors.textMuted, fontSize: '0.7rem' }}>
                Confirmed Meta rejections only
              </Typography>
            </Box>
          </Tooltip>
        </Box>

        {tableError && (
          <Alert severity="error" sx={{ m: 2, bgcolor: colors.error.bg }}>
            {tableError}
          </Alert>
        )}

        <TableContainer sx={{ maxHeight: 560 }}>
          <Table stickyHeader size="small">
            <TableHead>
              <TableRow sx={{ '& th': { bgcolor: 'rgba(15, 23, 42, 0.95)', color: colors.textSecondary, fontWeight: 700, fontSize: '0.78rem' } }}>
                <TableCell style={{ minWidth: 200 }}>Lead Name</TableCell>
                <TableCell style={{ minWidth: 140 }}>Phone Number</TableCell>
                <TableCell style={{ minWidth: 140 }}>Email</TableCell>
                <TableCell style={{ minWidth: 130 }}>Message Type</TableCell>
                <TableCell style={{ minWidth: 150 }}>Failure Category</TableCell>
                <TableCell style={{ minWidth: 80 }}>Error Code</TableCell>
                <TableCell style={{ minWidth: 200 }}>Failure Reason</TableCell>
                {viewMode === 'leads' && <TableCell style={{ minWidth: 80 }}>Failures</TableCell>}
                <TableCell style={{ minWidth: 150 }}>Failed At</TableCell>
                <TableCell align="right" style={{ minWidth: 100 }}>Actions</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {tableLoading ? (
                <TableRow>
                  <TableCell colSpan={viewMode === 'leads' ? 10 : 9} sx={{ py: 4, textAlign: 'center' }}>
                    <CircularProgress size={28} sx={{ color: colors.primary.main }} />
                  </TableCell>
                </TableRow>
              ) : records.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={viewMode === 'leads' ? 10 : 9} sx={{ py: 6 }}>
                    <EmptyState
                      title="No WhatsApp Failures Found"
                      description={
                        search || failureCategory || startDate || endDate
                          ? 'No failures match your current filters. Try clearing the search or adjusting the date range.'
                          : 'No confirmed Meta/WhatsApp message rejections recorded yet. Failures will appear here once Meta rejects a message.'
                      }
                    />
                  </TableCell>
                </TableRow>
              ) : (
                records.map((row) => (
                  <TableRow
                    hover
                    key={`${row.lead_id}-${row.message_event_id}`}
                    sx={{
                      cursor: 'pointer',
                      transition: 'background-color 150ms ease',
                      '&:hover': { bgcolor: 'rgba(239, 68, 68, 0.04) !important' },
                    }}
                    onClick={() => navigate(`/leads/${row.lead_id}/conversations`)}
                  >
                    {/* Lead Name */}
                    <TableCell>
                      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
                        <Avatar
                          sx={{
                            bgcolor: colors.error.bg,
                            border: `1px solid ${colors.error.border}`,
                            width: 30,
                            height: 30,
                            fontSize: '0.75rem',
                            fontWeight: 800,
                            color: colors.error.light,
                          }}
                        >
                          {(row.lead_name || 'L')[0].toUpperCase()}
                        </Avatar>
                        <Box>
                          <Typography variant="body2" sx={{ fontWeight: 700, color: colors.textPrimary, lineHeight: 1.3, fontSize: '0.83rem' }}>
                            {row.lead_name}
                          </Typography>
                          <Typography variant="caption" sx={{ color: colors.textMuted, fontSize: '0.7rem' }}>
                            #{row.crm_lead_id || row.lead_id}
                          </Typography>
                        </Box>
                      </Box>
                    </TableCell>

                    {/* Phone */}
                    <TableCell>
                      <Typography variant="body2" sx={{ fontFamily: 'monospace', color: colors.primary.light, fontSize: '0.8rem', fontWeight: 600 }}>
                        {row.phone || '—'}
                      </Typography>
                    </TableCell>

                    {/* Email */}
                    <TableCell>
                      <Typography variant="body2" sx={{ color: colors.textSecondary, fontSize: '0.8rem' }}>
                        {row.email || '—'}
                      </Typography>
                    </TableCell>

                    {/* Message Type */}
                    <TableCell>
                      <Chip
                        label={row.message_type || '—'}
                        size="small"
                        sx={{
                          height: 20,
                          fontSize: '0.65rem',
                          fontWeight: 700,
                          bgcolor: 'rgba(99, 102, 241, 0.12)',
                          color: colors.primary.light,
                          border: `1px solid ${colors.primary.border}`,
                        }}
                      />
                    </TableCell>

                    {/* Failure Category */}
                    <TableCell>
                      <FailureCategoryChip category={row.failure_category} />
                    </TableCell>

                    {/* Error Code */}
                    <TableCell>
                      <Typography
                        variant="caption"
                        sx={{ fontFamily: 'monospace', color: colors.error.light, fontWeight: 800, fontSize: '0.78rem' }}
                      >
                        {row.provider_error_code ?? '—'}
                      </Typography>
                    </TableCell>

                    {/* Failure Reason */}
                    <TableCell>
                      <Typography
                        variant="caption"
                        sx={{
                          color: colors.textSecondary,
                          fontSize: '0.76rem',
                          display: '-webkit-box',
                          WebkitLineClamp: 2,
                          WebkitBoxOrient: 'vertical',
                          overflow: 'hidden',
                          maxWidth: 240,
                        }}
                        title={row.failure_reason || row.provider_error_message || ''}
                      >
                        {row.failure_reason || row.provider_error_message || row.provider_error_title || '—'}
                      </Typography>
                    </TableCell>

                    {/* Failure Count (Lead View only) */}
                    {viewMode === 'leads' && (
                      <TableCell>
                        <Chip
                          label={row.failed_count ?? 1}
                          size="small"
                          sx={{
                            height: 18,
                            fontSize: '0.65rem',
                            fontWeight: 800,
                            bgcolor: row.failed_count > 1 ? 'rgba(239, 68, 68, 0.2)' : 'rgba(100, 116, 139, 0.12)',
                            color: row.failed_count > 1 ? colors.error.light : colors.textMuted,
                          }}
                        />
                      </TableCell>
                    )}

                    {/* Failed At */}
                    <TableCell>
                      <Typography variant="caption" sx={{ color: colors.textMuted, fontWeight: 600, fontSize: '0.75rem' }}>
                        {formatDate(row.failed_at)}
                      </Typography>
                    </TableCell>

                    {/* Actions */}
                    <TableCell align="right" onClick={(e) => e.stopPropagation()}>
                      <Box sx={{ display: 'flex', justifyContent: 'flex-end', gap: 0.5 }}>
                        <Tooltip title="View Lead">
                          <IconButton
                            size="small"
                            onClick={(e) => { e.stopPropagation(); navigate(`/leads/${row.lead_id}/conversations`); }}
                            sx={{
                              color: colors.primary.light,
                              bgcolor: 'rgba(99, 102, 241, 0.1)',
                              '&:hover': { bgcolor: 'rgba(99, 102, 241, 0.25)', transform: 'scale(1.08)' },
                              transition: 'all 150ms ease',
                            }}
                          >
                            <VisibilityIcon fontSize="small" />
                          </IconButton>
                        </Tooltip>
                        <Tooltip title="View Failure Details">
                          <IconButton
                            size="small"
                            onClick={(e) => {
                              e.stopPropagation();
                              setSelectedMessageId(row.message_event_id);
                              setDetailOpen(true);
                            }}
                            sx={{
                              color: colors.error.light,
                              bgcolor: 'rgba(239, 68, 68, 0.1)',
                              '&:hover': { bgcolor: 'rgba(239, 68, 68, 0.25)', transform: 'scale(1.08)' },
                              transition: 'all 150ms ease',
                            }}
                          >
                            <InfoOutlinedIcon fontSize="small" />
                          </IconButton>
                        </Tooltip>
                      </Box>
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        </TableContainer>

        {/* Pagination */}
        <TablePagination
          rowsPerPageOptions={[5, 10, 25, 50]}
          component="div"
          count={total}
          rowsPerPage={rowsPerPage}
          page={page}
          onPageChange={(_, newPage) => setPage(newPage)}
          onRowsPerPageChange={(e) => {
            setRowsPerPage(parseInt(e.target.value, 10));
            setPage(0);
          }}
          sx={{ color: colors.textSecondary }}
          labelDisplayedRows={({ from, to, count }) =>
            `${from}–${to} of ${count !== -1 ? count : `more than ${to}`}`
          }
        />
      </Paper>

      {/* Message Detail Dialog */}
      <MessageDetailDialog
        open={detailOpen}
        messageId={selectedMessageId}
        onClose={() => { setDetailOpen(false); setSelectedMessageId(null); }}
      />

      {/* Spin animation */}
      <style>{`
        @keyframes spin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
      `}</style>
    </Box>
  );
}
