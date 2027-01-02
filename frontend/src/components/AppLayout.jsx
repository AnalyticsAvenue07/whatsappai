import React, { useState, useEffect, useRef } from 'react';
import {
  Box,
  Drawer,
  AppBar,
  Toolbar,
  Typography,
  IconButton,
  List,
  ListItem,
  ListItemIcon,
  ListItemText,
  Chip,
  Badge,
  Tooltip,
  Avatar,
  Divider,
} from '@mui/material';
import DashboardIcon from '@mui/icons-material/Dashboard';
import PeopleIcon from '@mui/icons-material/People';
import ChatIcon from '@mui/icons-material/Chat';
import EmailIcon from '@mui/icons-material/Email';
import MenuIcon from '@mui/icons-material/Menu';
import NotificationsIcon from '@mui/icons-material/Notifications';
import AutoAwesomeIcon from '@mui/icons-material/AutoAwesome';
import SearchIcon from '@mui/icons-material/Search';
import CableIcon from '@mui/icons-material/Cable';
import ChevronLeftIcon from '@mui/icons-material/ChevronLeft';
import ChevronRightIcon from '@mui/icons-material/ChevronRight';
import SmsFailedIcon from '@mui/icons-material/SmsFailed';
import { useLocation, useNavigate } from 'react-router-dom';
import { colors } from '../theme/colors';
import { getWhatsAppStatus, getWhatsAppFailureSummary } from '../services/api';
import { websocketService } from '../services/websocket';

// Modular UI Overlays
import CommandPalette from './ui/CommandPalette';
import NotificationCenter from './ui/NotificationCenter';
import SystemHealthPanel from './ui/SystemHealthPanel';
import InsightPanel from './ui/InsightPanel';
import FloatingActionMenu from './ui/FloatingActionMenu';

const DRAWER_WIDTH = 260;
const COLLAPSED_WIDTH = 72;

export default function AppLayout({ children }) {
  const [mobileOpen, setMobileOpen] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [whatsappStatus, setWhatsappStatus] = useState('checking');
  const [wsConnected, setWsConnected] = useState(true);
  const [failureCount, setFailureCount] = useState(0);
  const statusCheckInFlight = useRef(false);

  // Overlay states
  const [cmdOpen, setCmdOpen] = useState(false);
  const [notifOpen, setNotifOpen] = useState(false);
  const [insightOpen, setInsightOpen] = useState(false);
  const [notifications, setNotifications] = useState([]);

  const location = useLocation();
  const navigate = useNavigate();

  useEffect(() => {
    checkStatus();
    const interval = setInterval(checkStatus, 20000);

    // WebSocket real-time subscription
    websocketService.connect();
    const unsubscribe = websocketService.onMessage((data) => {
      setWsConnected(true);
      if (
        data.type === 'notification' ||
        data.type === 'lead_update' ||
        data.type === 'NEW_LEAD_RECEIVED' ||
        data.type === 'LEAD_STATUS_UPDATED'
      ) {
        const msg =
          data.type === 'notification'
            ? data.data?.message || 'New notification'
            : data.type === 'NEW_LEAD_RECEIVED'
            ? `New Lead: ${data.data?.name || data.data?.phone || 'Fresh Lead'}`
            : `Lead Update: ${data.data?.name || 'Lead modified'}`;
        setNotifications((prev) => [{ message: msg, severity: 'info', time: new Date() }, ...prev]);
      }
    });

    // Global Key Listener for Ctrl+K
    const handleKeyDown = (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'k') {
        e.preventDefault();
        setCmdOpen((prev) => !prev);
      }
    };
    window.addEventListener('keydown', handleKeyDown);

    return () => {
      clearInterval(interval);
      unsubscribe();
      window.removeEventListener('keydown', handleKeyDown);
    };
  }, []);

  const checkStatus = async () => {
    if (statusCheckInFlight.current) return;
    statusCheckInFlight.current = true;
    try {
      const res = await getWhatsAppStatus();
      setWhatsappStatus(res?.status || 'disconnected');
    } catch {
      // Backend API request failed (timeout / 5xx / network error).
      // Do NOT falsely report the WhatsApp bridge itself as Offline.
      setWhatsappStatus('api_unavailable');
    } finally {
      statusCheckInFlight.current = false;
    }
    // Fetch failure count for badge (silently, non-blocking)
    try {
      const summary = await getWhatsAppFailureSummary();
      setFailureCount(summary?.total_failed_messages || 0);
    } catch {
      // Non-critical — keep previous count
    }
  };

  const menuItems = [
    { label: 'Dashboard', icon: <DashboardIcon />, path: '/dashboard' },
    { label: 'Lead Management', icon: <PeopleIcon />, path: '/leads' },
    { label: 'WhatsApp Hub', icon: <ChatIcon />, path: '/whatsapp' },
    { label: 'Email Follow-ups', icon: <EmailIcon />, path: '/awareness', badge: '5-Stage' },
    {
      label: 'WhatsApp Failures',
      icon: <SmsFailedIcon />,
      path: '/whatsapp-failures',
      failureBadge: failureCount > 0 ? failureCount : null,
    },
    { label: 'RAG Evaluation', icon: <AutoAwesomeIcon />, path: '/rag-eval', badge: '5-Tier' },
  ];

  const currentWidth = collapsed ? COLLAPSED_WIDTH : DRAWER_WIDTH;

  const drawerContent = (
    <Box sx={{ display: 'flex', flexDirection: 'column', height: '100%', bgcolor: colors.surface }}>
      {/* Brand Header */}
      <Box
        sx={{
          height: 64,
          display: 'flex',
          alignItems: 'center',
          justifyContent: collapsed ? 'center' : 'space-between',
          px: collapsed ? 1 : 2.5,
          borderBottom: `1px solid ${colors.borderGlow}`,
        }}
      >
        {!collapsed ? (
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
            <Avatar
              sx={{
                width: 34,
                height: 34,
                bgcolor: colors.primary.main,
                background: colors.primary.gradient,
                boxShadow: '0 0 12px rgba(99, 102, 241, 0.4)',
                fontWeight: 800,
                fontSize: '0.85rem',
              }}
            >
              WA
            </Avatar>
            <Typography variant="subtitle1" sx={{ fontWeight: 800, color: colors.textPrimary, letterSpacing: '-0.02em', fontSize: '0.95rem' }}>
              CRM WhatsApp <span style={{ color: colors.primary.light }}>AI</span>
            </Typography>
          </Box>
        ) : (
          <Avatar
            sx={{
              width: 32,
              height: 32,
              bgcolor: colors.primary.main,
              background: colors.primary.gradient,
              fontWeight: 800,
              fontSize: '0.75rem',
            }}
          >
            WA
          </Avatar>
        )}

        <IconButton
          onClick={() => setCollapsed(!collapsed)}
          size="small"
          sx={{ color: colors.textSecondary, display: { xs: 'none', sm: 'flex' } }}
        >
          {collapsed ? <ChevronRightIcon fontSize="small" /> : <ChevronLeftIcon fontSize="small" />}
        </IconButton>
      </Box>

      {/* Nav List */}
      <List sx={{ px: 1.5, py: 2, flex: 1 }}>
        {menuItems.map((item) => {
          const isActive = location.pathname.startsWith(item.path);
          const isFailureItem = item.path === '/whatsapp-failures';
          return (
            <Tooltip title={collapsed ? item.label : ''} placement="right" key={item.path}>
              <ListItem
                button
                onClick={() => {
                  navigate(item.path);
                  setMobileOpen(false);
                }}
                sx={{
                  borderRadius: 2.5,
                  mb: 1,
                  py: 1.25,
                  px: collapsed ? 1.5 : 2,
                  justifyContent: collapsed ? 'center' : 'flex-start',
                  bgcolor: isActive
                    ? isFailureItem
                      ? 'rgba(239, 68, 68, 0.12)'
                      : 'rgba(99, 102, 241, 0.15)'
                    : 'transparent',
                  border: `1px solid ${
                    isActive
                      ? isFailureItem
                        ? 'rgba(239, 68, 68, 0.3)'
                        : colors.borderHighlight
                      : 'transparent'
                  }`,
                  color: isActive
                    ? isFailureItem
                      ? colors.error.light
                      : colors.primary.light
                    : colors.textSecondary,
                  transition: 'all 200ms ease',
                  '&:hover': {
                    bgcolor: 'rgba(255, 255, 255, 0.05)',
                    color: colors.textPrimary,
                  },
                }}
              >
                <ListItemIcon
                  sx={{
                    minWidth: collapsed ? 0 : 36,
                    color: isActive
                      ? isFailureItem
                        ? colors.error.light
                        : colors.primary.light
                      : isFailureItem
                      ? 'rgba(239, 68, 68, 0.6)'
                      : colors.textSecondary,
                    justifyContent: 'center',
                  }}
                >
                  {/* Show failure count badge on icon when collapsed */}
                  {collapsed && item.failureBadge ? (
                    <Badge
                      badgeContent={item.failureBadge > 99 ? '99+' : item.failureBadge}
                      color="error"
                      sx={{ '& .MuiBadge-badge': { fontSize: '0.55rem', height: 14, minWidth: 14 } }}
                    >
                      {item.icon}
                    </Badge>
                  ) : (
                    item.icon
                  )}
                </ListItemIcon>

                {!collapsed && (
                  <>
                    <ListItemText
                      primary={item.label}
                      primaryTypographyProps={{
                        fontSize: '0.875rem',
                        fontWeight: isActive ? 700 : 500,
                      }}
                    />
                    {/* Text badge (non-failure items like '5-Stage') */}
                    {item.badge && (
                      <Chip
                        label={item.badge}
                        size="small"
                        sx={{
                          height: 18,
                          fontSize: '0.65rem',
                          fontWeight: 700,
                          bgcolor: 'rgba(99, 102, 241, 0.2)',
                          color: colors.primary.light,
                        }}
                      />
                    )}
                    {/* Numeric failure count badge */}
                    {item.failureBadge && (
                      <Chip
                        label={item.failureBadge > 999 ? '999+' : item.failureBadge}
                        size="small"
                        sx={{
                          height: 18,
                          fontSize: '0.62rem',
                          fontWeight: 800,
                          bgcolor: 'rgba(239, 68, 68, 0.25)',
                          color: colors.error.light,
                          border: `1px solid ${colors.error.border}`,
                        }}
                      />
                    )}
                  </>
                )}
              </ListItem>
            </Tooltip>
          );
        })}
      </List>

      {/* Footer Status Widget */}
      <Box sx={{ p: 2, borderTop: `1px solid ${colors.borderGlow}` }}>
        {!collapsed ? (
          <Box
            sx={{
              p: 1.5,
              borderRadius: 2,
              bgcolor: 'rgba(15, 23, 42, 0.8)',
              border: `1px solid ${colors.borderGlow}`,
            }}
          >
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 0.5 }}>
              <CableIcon
                sx={{
                  color:
                    whatsappStatus === 'connected'
                      ? colors.success.main
                      : whatsappStatus === 'api_unavailable' || whatsappStatus === 'checking'
                      ? colors.warning.main
                      : colors.error.main,
                  fontSize: 16,
                }}
              />
              <Typography variant="caption" sx={{ fontWeight: 700, color: colors.textPrimary, fontSize: '0.75rem' }}>
                WhatsApp Bridge
              </Typography>
            </Box>
            <Typography variant="caption" sx={{ color: colors.textMuted, fontSize: '0.7rem', display: 'block' }}>
              {whatsappStatus === 'connected'
                ? '🟢 Online & Listening'
                : whatsappStatus === 'api_unavailable'
                ? '🟡 API Unreachable (Status Unknown)'
                : whatsappStatus === 'checking'
                ? 'Checking bridge status...'
                : '🔴 Disconnected'}
            </Typography>
          </Box>
        ) : (
          <Box sx={{ textAlign: 'center' }}>
            <CableIcon
              sx={{
                color:
                  whatsappStatus === 'connected'
                    ? colors.success.main
                    : whatsappStatus === 'api_unavailable' || whatsappStatus === 'checking'
                    ? colors.warning.main
                    : colors.error.main,
                fontSize: 20,
              }}
            />
          </Box>
        )}
      </Box>
    </Box>
  );

  return (
    <Box sx={{ display: 'flex', minHeight: '100vh', bgcolor: colors.canvas }}>
      {/* Top Header Bar */}
      <AppBar
        position="fixed"
        elevation={0}
        sx={{
          width: { sm: `calc(100% - ${currentWidth}px)` },
          ml: { sm: `${currentWidth}px` },
          bgcolor: 'rgba(9, 13, 22, 0.85)',
          backdropFilter: 'blur(16px)',
          borderBottom: `1px solid ${colors.borderGlow}`,
          transition: 'width 250ms ease, margin-left 250ms ease',
        }}
      >
        <Toolbar sx={{ justifyContent: 'space-between', minHeight: '64px !important' }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 2 }}>
            <IconButton
              color="inherit"
              edge="start"
              onClick={() => setMobileOpen(!mobileOpen)}
              sx={{ display: { sm: 'none' } }}
            >
              <MenuIcon />
            </IconButton>

            {/* Quick Command Trigger Search Bar */}
            <Box
              onClick={() => setCmdOpen(true)}
              sx={{
                display: 'flex',
                alignItems: 'center',
                gap: 1.5,
                px: 2,
                py: 0.75,
                borderRadius: 2.5,
                bgcolor: 'rgba(255, 255, 255, 0.05)',
                border: `1px solid ${colors.borderGlow}`,
                cursor: 'pointer',
                minWidth: { xs: 180, md: 320 },
                transition: 'all 200ms ease',
                '&:hover': {
                  borderColor: colors.borderHighlight,
                  bgcolor: 'rgba(255, 255, 255, 0.08)',
                },
              }}
            >
              <SearchIcon sx={{ color: colors.textMuted, fontSize: 18 }} />
              <Typography variant="body2" sx={{ color: colors.textMuted, fontSize: '0.82rem', flex: 1 }}>
                Search commands, leads...
              </Typography>
              <Chip label="Ctrl K" size="small" sx={{ height: 18, fontSize: '0.62rem', fontWeight: 800, bgcolor: 'rgba(255,255,255,0.08)', color: colors.textSecondary }} />
            </Box>
          </Box>

          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
            {/* Live WhatsApp Status Chip */}
            <Chip
              label={
                whatsappStatus === 'connected'
                  ? 'WhatsApp Online'
                  : whatsappStatus === 'api_unavailable'
                  ? 'API Unreachable'
                  : whatsappStatus === 'checking'
                  ? 'Checking Status...'
                  : 'WhatsApp Offline'
              }
              size="small"
              sx={{
                bgcolor:
                  whatsappStatus === 'connected'
                    ? colors.success.bg
                    : whatsappStatus === 'api_unavailable' || whatsappStatus === 'checking'
                    ? colors.warning.bg
                    : colors.error.bg,
                color:
                  whatsappStatus === 'connected'
                    ? colors.success.main
                    : whatsappStatus === 'api_unavailable' || whatsappStatus === 'checking'
                    ? colors.warning.main
                    : colors.error.main,
                fontWeight: 700,
                border: `1px solid ${
                  whatsappStatus === 'connected'
                    ? colors.success.border
                    : whatsappStatus === 'api_unavailable' || whatsappStatus === 'checking'
                    ? colors.warning.border
                    : colors.error.border
                }`,
                display: { xs: 'none', md: 'inline-flex' },
              }}
            />

            {/* AI Assistant Button */}
            <Tooltip title="AI Insights">
              <IconButton onClick={() => setInsightOpen(true)} sx={{ color: colors.secondary.light }}>
                <AutoAwesomeIcon fontSize="small" />
              </IconButton>
            </Tooltip>

            {/* Notification Bell Trigger */}
            <Tooltip title="Notifications">
              <IconButton onClick={() => setNotifOpen(true)} sx={{ color: colors.textSecondary }}>
                <Badge badgeContent={notifications.length} color="primary">
                  <NotificationsIcon fontSize="small" />
                </Badge>
              </IconButton>
            </Tooltip>
          </Box>
        </Toolbar>
      </AppBar>

      {/* Navigation Drawers */}
      <Box component="nav" sx={{ width: { sm: currentWidth }, flexShrink: { sm: 0 }, transition: 'width 250ms ease' }}>
        <Drawer
          variant="temporary"
          open={mobileOpen}
          onClose={() => setMobileOpen(false)}
          ModalProps={{ keepMounted: true }}
          sx={{
            display: { xs: 'block', sm: 'none' },
            '& .MuiDrawer-paper': { boxSizing: 'border-box', width: DRAWER_WIDTH, bgcolor: colors.surface },
          }}
        >
          {drawerContent}
        </Drawer>
        <Drawer
          variant="permanent"
          sx={{
            display: { xs: 'none', sm: 'block' },
            '& .MuiDrawer-paper': {
              boxSizing: 'border-box',
              width: currentWidth,
              bgcolor: colors.surface,
              borderRight: `1px solid ${colors.borderGlow}`,
              transition: 'width 250ms ease',
              overflowX: 'hidden',
            },
          }}
          open
        >
          {drawerContent}
        </Drawer>
      </Box>

      {/* Main Content Area */}
      <Box
        component="main"
        sx={{
          flexGrow: 1,
          width: { sm: `calc(100% - ${currentWidth}px)` },
          minHeight: '100vh',
          transition: 'width 250ms ease',
          display: 'flex',
          flexDirection: 'column',
        }}
      >
        <Toolbar />
        <SystemHealthPanel whatsappStatus={whatsappStatus} wsConnected={wsConnected} />
        <Box sx={{ flex: 1, p: { xs: 2, md: 3.5 } }}>
          {children}
        </Box>
      </Box>

      {/* Universal Overlays */}
      <CommandPalette open={cmdOpen} onClose={() => setCmdOpen(false)} />
      <NotificationCenter open={notifOpen} onClose={() => setNotifOpen(false)} notifications={notifications} />
      <InsightPanel open={insightOpen} onClose={() => setInsightOpen(false)} />
      <FloatingActionMenu onRefresh={checkStatus} />
    </Box>
  );
}
