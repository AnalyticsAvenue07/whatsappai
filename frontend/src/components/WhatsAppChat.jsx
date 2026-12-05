import React, { useState, useEffect } from 'react';
import {
  Grid,
  Typography,
  TextField,
  Button,
  Box,
  Alert,
  Chip,
  Tabs,
  Tab,
  InputAdornment,
  Paper,
} from '@mui/material';
import SendIcon from '@mui/icons-material/Send';
import GroupIcon from '@mui/icons-material/Group';
import PhoneIphoneIcon from '@mui/icons-material/PhoneIphone';
import CheckCircleIcon from '@mui/icons-material/CheckCircle';
import AutoAwesomeIcon from '@mui/icons-material/AutoAwesome';
import MessageIcon from '@mui/icons-material/Message';
import { sendWhatsAppMessage, broadcastToGroup, getWhatsAppStatus } from '../services/api';
import toast from 'react-hot-toast';
import { colors } from '../theme/colors';

// Modular UI Components
import GlassCard from './ui/GlassCard';
import Breadcrumbs from './ui/Breadcrumbs';

const QUICK_TEMPLATES = [
  {
    title: '👋 Welcome & Introduction',
    text: 'Hello! Thank you for your interest in Analytics Avenue. We received your inquiry and would love to help you explore our GenAI & Data Science career acceleration programs.',
  },
  {
    title: '📅 Demo / Consultation Slot',
    text: 'Hi there! We have exclusive 1-on-1 mentorship consultation slots open this week. Would you like to schedule a quick 15-minute guidance session?',
  },
  {
    title: '📚 Course Syllabus & Brochure',
    text: 'Greetings from Analytics Avenue! Here is our comprehensive 2026 Curriculum brochure covering Generative AI, LLM Engineering, and Hands-on Production Projects.',
  },
  {
    title: '🎯 Follow-up Check-in',
    text: 'Hi! Just following up on our previous conversation regarding your career transition goals. Let me know if you have any questions about admissions!',
  },
];

export default function WhatsAppChat() {
  const [tab, setTab] = useState(0);
  const [groupMessage, setGroupMessage] = useState('');
  const [individualNumber, setIndividualNumber] = useState('');
  const [individualMessage, setIndividualMessage] = useState('');
  const [sending, setSending] = useState(false);
  const [status, setStatus] = useState('checking');

  useEffect(() => {
    checkStatus();
    const interval = setInterval(checkStatus, 30000);
    return () => clearInterval(interval);
  }, []);

  const checkStatus = async () => {
    try {
      const result = await getWhatsAppStatus();
      setStatus(result.status || 'disconnected');
    } catch {
      setStatus('disconnected');
    }
  };

  const handleGroupBroadcast = async () => {
    if (!groupMessage.trim()) {
      toast.error('Please enter a message');
      return;
    }

    setSending(true);
    try {
      await broadcastToGroup(groupMessage);
      toast.success('Message broadcasted to Crm Testing group!');
      setGroupMessage('');
    } catch (error) {
      console.error('Error sending group message:', error);
      toast.error('Failed to send message to group');
    } finally {
      setSending(false);
    }
  };

  const handleIndividualMessage = async () => {
    if (!individualNumber.trim()) {
      toast.error('Please enter a target phone number');
      return;
    }
    if (!individualMessage.trim()) {
      toast.error('Please enter message content');
      return;
    }

    setSending(true);
    try {
      let phoneNumber = individualNumber.trim().replace(/\D/g, '');
      if (!phoneNumber.startsWith('whatsapp:')) {
        phoneNumber = `whatsapp:${phoneNumber}`;
      }
      await sendWhatsAppMessage(phoneNumber, individualMessage);
      toast.success('WhatsApp message delivered successfully!');
      setIndividualNumber('');
      setIndividualMessage('');
    } catch (error) {
      console.error('Error sending message:', error);
      toast.error('Failed to dispatch WhatsApp message');
    } finally {
      setSending(false);
    }
  };

  const applyTemplate = (templateText) => {
    if (tab === 0) {
      setGroupMessage(templateText);
    } else {
      setIndividualMessage(templateText);
    }
    toast.success('Template applied!');
  };

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
      {/* Header */}
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: 2 }}>
        <Box>
          <Breadcrumbs items={[{ label: 'WhatsApp Broadcast Studio' }]} />
          <Typography variant="h4" sx={{ fontWeight: 800, color: colors.textPrimary, letterSpacing: '-0.02em', mt: 0.5 }}>
            WhatsApp Communication Studio
          </Typography>
          <Typography variant="body2" sx={{ color: colors.textSecondary, mt: 0.5 }}>
            Direct manual outreach & group broadcasting via Baileys automated session bridge
          </Typography>
        </Box>
        <Chip
          icon={<CheckCircleIcon sx={{ fontSize: 16 }} />}
          label={status === 'connected' ? 'Baileys Session Connected' : 'Bridge Disconnected'}
          color={status === 'connected' ? 'success' : 'error'}
          sx={{ fontWeight: 800, fontSize: '0.78rem' }}
        />
      </Box>

      {/* Tabs */}
      <Tabs
        value={tab}
        onChange={(_, val) => setTab(val)}
        sx={{
          borderBottom: `1px solid ${colors.borderGlow}`,
          '& .MuiTab-root': {
            textTransform: 'none',
            fontWeight: 700,
            fontSize: '0.875rem',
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
        <Tab icon={<GroupIcon />} iconPosition="start" label="Group Broadcast ('Crm Testing')" />
        <Tab icon={<SendIcon />} iconPosition="start" label="Direct Individual Outreach" />
      </Tabs>

      <Grid container spacing={3}>
        {/* Main Composer Area */}
        <Grid item xs={12} lg={8}>
          {tab === 0 && (
            <GlassCard>
              <Typography variant="h6" sx={{ fontWeight: 800, color: colors.textPrimary, mb: 1 }}>
                Group Broadcast Composer
              </Typography>
              <Alert severity="info" sx={{ mb: 2.5, bgcolor: colors.info.bg, color: colors.info.light, borderRadius: 2 }}>
                Messages sent here will be instantly broadcasted to all members of the <strong>"Crm Testing"</strong> WhatsApp group.
              </Alert>

              <TextField
                fullWidth
                multiline
                rows={5}
                label="Broadcast Message"
                placeholder="Type your message to broadcast to Crm Testing group..."
                value={groupMessage}
                onChange={(e) => setGroupMessage(e.target.value)}
                disabled={sending}
                sx={{ mb: 2 }}
              />

              <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <Typography variant="caption" sx={{ color: colors.textMuted, fontWeight: 700 }}>
                  Character count: {groupMessage.length}
                </Typography>
                <Button
                  variant="contained"
                  onClick={handleGroupBroadcast}
                  disabled={sending || !groupMessage.trim()}
                  startIcon={<SendIcon />}
                  sx={{
                    px: 4,
                    py: 1,
                    background: colors.primary.gradient,
                    boxShadow: '0 4px 14px rgba(99, 102, 241, 0.35)',
                    fontWeight: 700,
                  }}
                >
                  {sending ? 'Broadcasting...' : 'Broadcast to Group'}
                </Button>
              </Box>
            </GlassCard>
          )}

          {tab === 1 && (
            <GlassCard>
              <Typography variant="h6" sx={{ fontWeight: 800, color: colors.textPrimary, mb: 1 }}>
                Individual Direct Messaging
              </Typography>
              <Alert severity="warning" sx={{ mb: 2.5, bgcolor: colors.warning.bg, color: colors.warning.main, borderRadius: 2 }}>
                Enter mobile phone number with country code (e.g., <strong>919840809548</strong>).
              </Alert>

              <TextField
                fullWidth
                label="Target Phone Number"
                placeholder="919840809548"
                value={individualNumber}
                onChange={(e) => setIndividualNumber(e.target.value)}
                disabled={sending}
                InputProps={{
                  startAdornment: (
                    <InputAdornment position="start">
                      <PhoneIphoneIcon sx={{ color: colors.textMuted }} />
                    </InputAdornment>
                  ),
                }}
                sx={{ mb: 2.5 }}
              />

              <TextField
                fullWidth
                multiline
                rows={4}
                label="Direct Message Content"
                placeholder="Enter message text..."
                value={individualMessage}
                onChange={(e) => setIndividualMessage(e.target.value)}
                disabled={sending}
                sx={{ mb: 2 }}
              />

              <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <Typography variant="caption" sx={{ color: colors.textMuted, fontWeight: 700 }}>
                  Character count: {individualMessage.length}
                </Typography>
                <Button
                  variant="contained"
                  onClick={handleIndividualMessage}
                  disabled={sending || !individualNumber.trim() || !individualMessage.trim()}
                  startIcon={<SendIcon />}
                  sx={{
                    px: 4,
                    py: 1,
                    background: colors.primary.gradient,
                    boxShadow: '0 4px 14px rgba(99, 102, 241, 0.35)',
                    fontWeight: 700,
                  }}
                >
                  {sending ? 'Sending...' : 'Send Direct WhatsApp'}
                </Button>
              </Box>
            </GlassCard>
          )}
        </Grid>

        {/* Right Sidebar: Quick Templates & Operational Guidelines */}
        <Grid item xs={12} lg={4}>
          <Box sx={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
            {/* Quick Templates Panel */}
            <GlassCard>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 1.5 }}>
                <AutoAwesomeIcon sx={{ color: colors.secondary.light, fontSize: 20 }} />
                <Typography variant="subtitle1" sx={{ fontWeight: 800, color: colors.textPrimary }}>
                  Quick Response Snippets
                </Typography>
              </Box>
              <Typography variant="caption" sx={{ color: colors.textMuted, display: 'block', mb: 2 }}>
                Click any template to load directly into your composer
              </Typography>

              <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1.2 }}>
                {QUICK_TEMPLATES.map((tmpl) => (
                  <Paper
                    key={tmpl.title}
                    onClick={() => applyTemplate(tmpl.text)}
                    elevation={0}
                    sx={{
                      p: 1.5,
                      borderRadius: 2,
                      bgcolor: 'rgba(255, 255, 255, 0.03)',
                      border: `1px solid ${colors.borderGlow}`,
                      cursor: 'pointer',
                      transition: 'all 180ms ease',
                      '&:hover': {
                        bgcolor: 'rgba(99, 102, 241, 0.08)',
                        borderColor: colors.borderHighlight,
                        transform: 'translateY(-2px)',
                      },
                    }}
                  >
                    <Typography variant="caption" sx={{ fontWeight: 800, color: colors.primary.light, display: 'block', mb: 0.5 }}>
                      {tmpl.title}
                    </Typography>
                    <Typography variant="body2" sx={{ fontSize: '0.75rem', color: colors.textSecondary, lineHeight: 1.3 }}>
                      {tmpl.text.slice(0, 75)}...
                    </Typography>
                  </Paper>
                ))}
              </Box>
            </GlassCard>

            {/* Operational Best Practices Card */}
            <GlassCard sx={{ bgcolor: 'rgba(16, 185, 129, 0.04)', borderColor: colors.success.border }}>
              <Typography variant="subtitle1" sx={{ fontWeight: 800, color: colors.success.light, mb: 1 }}>
                Pro Tips & Guidelines
              </Typography>
              <Box component="ul" sx={{ pl: 2, m: 0, color: colors.textSecondary, fontSize: '0.82rem', '& li': { mb: 1 } }}>
                <li>Inbound replies from leads trigger automatic AI Assistant responses.</li>
                <li>Group broadcasts are recorded in the PostgreSQL audit log.</li>
                <li>Manual follow-ups bypass automated AI sequence locks.</li>
                <li>All conversation history syncs automatically to TeleCRM.</li>
              </Box>
            </GlassCard>
          </Box>
        </Grid>
      </Grid>
    </Box>
  );
}