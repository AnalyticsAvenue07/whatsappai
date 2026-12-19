import React, { useState, useEffect, useCallback } from 'react';
import {
  Box,
  Typography,
  TextField,
  InputAdornment,
  IconButton,
  Avatar,
  Tabs,
  Tab,
  Button,
  Chip,
  Tooltip,
} from '@mui/material';
import SearchIcon from '@mui/icons-material/Search';
import ClearIcon from '@mui/icons-material/Clear';
import VisibilityIcon from '@mui/icons-material/Visibility';
import ChatIcon from '@mui/icons-material/Chat';
import RefreshIcon from '@mui/icons-material/Refresh';
import PeopleIcon from '@mui/icons-material/People';
import { getLeads } from '../services/api';
import { websocketService } from '../services/websocket';
import { useNavigate } from 'react-router-dom';
import { colors } from '../theme/colors';

// Modular UI Components
import DataTable from './ui/DataTable';
import StatusBadge from './ui/StatusBadge';
import Breadcrumbs from './ui/Breadcrumbs';

export default function LeadList() {
  const [leads, setLeads] = useState([]);
  const [filteredLeads, setFilteredLeads] = useState([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [searchTerm, setSearchTerm] = useState('');
  const [statusTab, setStatusTab] = useState('ALL');
  const [page, setPage] = useState(0);
  const [rowsPerPage, setRowsPerPage] = useState(10);
  const navigate = useNavigate();

  const loadLeads = useCallback(async (isSilent = false) => {
    if (!isSilent) setRefreshing(true);
    try {
      const data = await getLeads({ limit: 5000 });
      const safeData = Array.isArray(data) ? data : [];
      setLeads(safeData);
    } catch (error) {
      console.error('Error loading leads:', error);
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    loadLeads();

    // WebSocket real-time subscription
    websocketService.connect();
    const unsubscribe = websocketService.onMessage((data) => {
      if (
        data.type === 'NEW_LEAD_RECEIVED' ||
        data.type === 'lead_update' ||
        data.type === 'LEAD_STATUS_UPDATED' ||
        data.type === 'STATUS_CHANGED'
      ) {
        loadLeads(true);
      }
    });

    return () => {
      unsubscribe();
    };
  }, [loadLeads]);

  useEffect(() => {
    filterLeads();
  }, [searchTerm, statusTab, leads]);

  const filterLeads = () => {
    let result = leads;

    if (statusTab !== 'ALL') {
      if (statusTab === 'new') {
        result = result.filter((lead) =>
          ['new', 'fresh', 'fresh lead', 'unassigned', 'open'].includes((lead.status || '').toLowerCase())
        );
      } else if (statusTab === 'contacted') {
        result = result.filter((lead) =>
          (lead.status || '').toLowerCase().includes('contact') ||
          (lead.status || '').toLowerCase().includes('attempt') ||
          (lead.status || '').toLowerCase().includes('called')
        );
      } else if (statusTab === 'qualified') {
        result = result.filter((lead) =>
          (lead.status || '').toLowerCase().includes('qualif') ||
          (lead.status || '').toLowerCase().includes('presentation') ||
          (lead.status || '').toLowerCase().includes('interested')
        );
      } else if (statusTab === 'converted') {
        result = result.filter((lead) =>
          ['converted', 'won', 'enrolled', 'hot', 'deal won'].includes((lead.status || '').toLowerCase())
        );
      } else {
        result = result.filter(
          (lead) => (lead.status || '').toLowerCase() === statusTab.toLowerCase()
        );
      }
    }

    if (searchTerm.trim()) {
      const term = searchTerm.toLowerCase();
      result = result.filter(
        (lead) =>
          (lead.name && lead.name.toLowerCase().includes(term)) ||
          (lead.phone && lead.phone.includes(term)) ||
          (lead.email && lead.email.toLowerCase().includes(term)) ||
          (lead.lead_id && String(lead.lead_id).includes(term)) ||
          (lead.status && lead.status.toLowerCase().includes(term))
      );
    }

    setFilteredLeads(result);
  };

  // Dynamic counts for tabs
  const freshCount = leads.filter((l) =>
    ['new', 'fresh', 'fresh lead', 'unassigned', 'open'].includes((l.status || '').toLowerCase())
  ).length;

  const contactedCount = leads.filter((l) =>
    (l.status || '').toLowerCase().includes('contact') ||
    (l.status || '').toLowerCase().includes('attempt') ||
    (l.status || '').toLowerCase().includes('called')
  ).length;

  const qualifiedCount = leads.filter((l) =>
    (l.status || '').toLowerCase().includes('qualif') ||
    (l.status || '').toLowerCase().includes('presentation') ||
    (l.status || '').toLowerCase().includes('interested')
  ).length;

  const convertedCount = leads.filter((l) =>
    ['converted', 'won', 'enrolled', 'hot', 'deal won'].includes((l.status || '').toLowerCase())
  ).length;

  const columns = [
    {
      field: 'lead_id',
      label: 'ID',
      minWidth: 90,
      render: (val) => (
        <Typography variant="caption" sx={{ fontFamily: 'monospace', color: colors.textMuted, fontWeight: 800 }}>
          #{val}
        </Typography>
      ),
    },
    {
      field: 'name',
      label: 'Lead Profile',
      minWidth: 220,
      render: (val, row) => (
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
          <Avatar
            sx={{
              bgcolor: colors.primary.main,
              background: colors.primary.gradient,
              width: 34,
              height: 34,
              fontSize: '0.8rem',
              fontWeight: 800,
              boxShadow: '0 2px 8px rgba(99, 102, 241, 0.3)',
            }}
          >
            {(val || row.phone || 'L')[0].toUpperCase()}
          </Avatar>
          <Box>
            <Typography variant="body2" sx={{ fontWeight: 700, color: colors.textPrimary, lineHeight: 1.3 }}>
              {val || 'Anonymous Lead'}
            </Typography>
            <Typography variant="caption" sx={{ color: colors.textMuted, fontSize: '0.72rem' }}>
              Src: {row.source_normalized || row.source || 'UNKNOWN'}{row.source && row.source_normalized && row.source.toUpperCase() !== row.source_normalized ? ` (${row.source})` : ''}
            </Typography>
          </Box>
        </Box>
      ),
    },
    {
      field: 'phone',
      label: 'Phone Number',
      minWidth: 150,
      render: (val) => (
        <Typography variant="body2" sx={{ fontFamily: 'monospace', color: colors.primary.light, fontSize: '0.82rem', fontWeight: 600 }}>
          {val || '—'}
        </Typography>
      ),
    },
    {
      field: 'email',
      label: 'Email Address',
      minWidth: 200,
      render: (val) => (
        <Typography variant="body2" sx={{ color: colors.textSecondary, fontSize: '0.82rem' }}>
          {val || '—'}
        </Typography>
      ),
    },
    {
      field: 'status',
      label: 'Pipeline Status',
      minWidth: 140,
      render: (val) => <StatusBadge status={val || 'new'} />,
    },
    {
      field: 'email_comm_status',
      label: 'Email',
      minWidth: 135,
      render: (_, row) => {
        const info = row.outreach_status?.welcome_email || {};
        const raw = String(info.status || row.email_status || 'PENDING').toUpperCase();
        let label = 'Pending';
        let color = colors.textMuted;
        let bg = 'rgba(255,255,255,0.05)';
        let border = 'rgba(255,255,255,0.12)';
        if (raw === 'DELIVERED' || (info.delivered_at && ['SENT', 'DELIVERED', 'READ'].includes(raw))) {
          label = 'Delivered'; color = colors.success.main; bg = colors.success.bg; border = colors.success.border;
        } else if (['SENT', 'ACCEPTED', 'COMPLETED'].includes(raw)) {
          label = 'SMTP Accepted'; color = '#34d399'; bg = 'rgba(16,185,129,0.12)'; border = 'rgba(16,185,129,0.3)';
        } else if (['FAILED', 'DEAD_LETTER', 'UNCERTAIN_TIMEOUT'].includes(raw)) {
          label = 'Failed'; color = colors.error.main; bg = colors.error.bg; border = colors.error.border;
        } else if (['SUPPRESSED', 'OPTED_OUT', 'SKIPPED', 'SKIPPED_OPT_OUT', 'SKIPPED_HISTORICAL'].includes(raw)) {
          label = 'Suppressed'; color = colors.warning.main; bg = colors.warning.bg; border = colors.warning.border;
        } else if (['QUEUED', 'SCHEDULED', 'PROCESSING', 'RETRY_QUEUED', 'NOT_CREATED', 'PENDING'].includes(raw)) {
          label = 'Pending'; color = colors.info.main; bg = colors.info.bg; border = colors.info.border;
        }
        const reason = info.suppression_reason || info.failure_reason || '';
        return (
          <Tooltip title={reason ? `Email: ${label} — ${reason}` : `Email: ${label}`}>
            <Chip
              size="small"
              label={label}
              sx={{ height: 22, fontSize: '0.68rem', fontWeight: 700, bgcolor: bg, color, border: `1px solid ${border}` }}
            />
          </Tooltip>
        );
      },
    },
    {
      field: 'whatsapp_comm_status',
      label: 'WhatsApp',
      minWidth: 135,
      render: (_, row) => {
        const info = row.outreach_status?.welcome_whatsapp || {};
        const raw = String(info.status || row.whatsapp_status || 'PENDING').toUpperCase();
        let label = 'Pending';
        let color = colors.info.main;
        let bg = colors.info.bg;
        let border = colors.info.border;
        if (raw === 'READ') {
          label = 'Read'; color = '#60a5fa'; bg = 'rgba(59,130,246,0.15)'; border = 'rgba(59,130,246,0.35)';
        } else if (raw === 'DELIVERED' || info.delivered_at) {
          label = 'Delivered'; color = colors.success.main; bg = colors.success.bg; border = colors.success.border;
        } else if (['SENT', 'ACCEPTED', 'COMPLETED'].includes(raw)) {
          label = 'Sent'; color = '#34d399'; bg = 'rgba(16,185,129,0.12)'; border = 'rgba(16,185,129,0.3)';
        } else if (raw === 'PROCESSING') {
          label = 'Processing'; color = colors.info.main; bg = colors.info.bg; border = colors.info.border;
        } else if (raw === 'DEAD_LETTER') {
          label = 'Dead Letter'; color = colors.error.main; bg = colors.error.bg; border = colors.error.border;
        } else if (['FAILED', 'UNCERTAIN_TIMEOUT'].includes(raw)) {
          label = 'Failed'; color = colors.error.main; bg = colors.error.bg; border = colors.error.border;
        } else if (['SUPPRESSED', 'OPTED_OUT', 'SKIPPED', 'SKIPPED_HISTORICAL'].includes(raw)) {
          label = 'Suppressed'; color = colors.warning.main; bg = colors.warning.bg; border = colors.warning.border;
        }
        const reason = info.suppression_reason || info.failure_reason || '';
        return (
          <Tooltip title={reason ? `WhatsApp: ${label} — ${reason}` : `WhatsApp: ${label}`}>
            <Chip
              size="small"
              label={label}
              sx={{ height: 22, fontSize: '0.68rem', fontWeight: 700, bgcolor: bg, color, border: `1px solid ${border}` }}
            />
          </Tooltip>
        );
      },
    },
    {
      field: 'created_at',
      label: 'Created Date',
      minWidth: 130,
      render: (val) => (
        <Typography variant="caption" sx={{ color: colors.textMuted, fontWeight: 600 }}>
          {val ? new Date(val).toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: 'numeric' }) : '—'}
        </Typography>
      ),
    },
    {
      field: 'actions',
      label: 'Actions',
      minWidth: 110,
      align: 'right',
      render: (_, row) => (
        <Box sx={{ display: 'flex', justifyContent: 'flex-end', gap: 0.5 }}>
          <Tooltip title="View Timeline & Chat">
            <IconButton
              size="small"
              onClick={(e) => {
                e.stopPropagation();
                navigate(`/leads/${row.id}/conversations`);
              }}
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
        </Box>
      ),
    },
  ];

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
      {/* Header Banner */}
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: 2 }}>
        <Box>
          <Breadcrumbs items={[{ label: 'Lead Management' }]} />
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, mt: 0.5 }}>
            <Typography variant="h4" sx={{ fontWeight: 800, color: colors.textPrimary, letterSpacing: '-0.025em' }}>
              Lead Management Engine
            </Typography>
            <Chip
              icon={<PeopleIcon sx={{ fontSize: 14 }} />}
              label={`${leads.length} Real-Time Leads`}
              size="small"
              sx={{
                bgcolor: 'rgba(99, 102, 241, 0.15)',
                color: colors.primary.light,
                border: '1px solid rgba(99, 102, 241, 0.3)',
                fontWeight: 800,
                fontSize: '0.72rem',
              }}
            />
          </Box>
          <Typography variant="body2" sx={{ color: colors.textSecondary, mt: 0.5 }}>
            Enterprise directory of inbound prospects & bidirectional sync with TeleCRM
          </Typography>
        </Box>

        {/* Action Toolbar */}
        <Box sx={{ display: 'flex', gap: 1.5, alignItems: 'center' }}>
          <TextField
            size="small"
            placeholder="Search name, phone, email, status..."
            value={searchTerm}
            onChange={(e) => {
              setSearchTerm(e.target.value);
              setPage(0);
            }}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <SearchIcon sx={{ color: colors.textMuted, fontSize: 18 }} />
                </InputAdornment>
              ),
              endAdornment: searchTerm ? (
                <InputAdornment position="end">
                  <IconButton
                    size="small"
                    onClick={() => {
                      setSearchTerm('');
                      setPage(0);
                    }}
                  >
                    <ClearIcon sx={{ fontSize: 16, color: colors.textMuted }} />
                  </IconButton>
                </InputAdornment>
              ) : null,
            }}
            sx={{
              bgcolor: colors.glassPaper,
              borderRadius: 2.5,
              minWidth: { xs: 220, md: 320 },
              '& .MuiOutlinedInput-root': {
                borderRadius: 2.5,
                borderColor: colors.borderGlow,
                fontSize: '0.85rem',
              },
            }}
          />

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
            onClick={() => loadLeads()}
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
            {refreshing ? 'Syncing...' : 'Refresh'}
          </Button>
        </Box>
      </Box>

      {/* Filter Tabs with Real-Time Counts */}
      <Tabs
        value={statusTab}
        onChange={(_, val) => {
          setStatusTab(val);
          setPage(0);
        }}
        sx={{
          minHeight: 44,
          borderBottom: `1px solid ${colors.borderGlow}`,
          '& .MuiTab-root': {
            textTransform: 'none',
            fontWeight: 700,
            fontSize: '0.85rem',
            minHeight: 44,
            py: 0,
            px: 2,
            color: colors.textSecondary,
            '&.Mui-selected': {
              color: colors.primary.light,
            },
          },
          '& .MuiTabs-indicator': {
            backgroundColor: colors.primary.main,
            height: 3,
            borderRadius: '3px 3px 0 0',
          },
        }}
      >
        <Tab label={`All Leads (${leads.length})`} value="ALL" />
        <Tab label={`Fresh / New (${freshCount})`} value="new" />
        <Tab label={`Contacted (${contactedCount})`} value="contacted" />
        <Tab label={`Qualified (${qualifiedCount})`} value="qualified" />
        <Tab label={`Converted (${convertedCount})`} value="converted" />
      </Tabs>

      {/* Enterprise Data Table Rendering All Leads */}
      <DataTable
        columns={columns}
        rows={filteredLeads}
        loading={loading}
        page={page}
        onPageChange={(_, p) => setPage(p)}
        rowsPerPage={rowsPerPage}
        onRowsPerPageChange={(e) => {
          setRowsPerPage(parseInt(e.target.value, 10));
          setPage(0);
        }}
        onRowClick={(row) => navigate(`/leads/${row.id}/conversations`)}
      />
    </Box>
  );
}