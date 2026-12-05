import React from 'react';
import { BrowserRouter as Router, Routes, Route, Navigate } from 'react-router-dom';
import { ThemeProvider } from '@mui/material/styles';
import CssBaseline from '@mui/material/CssBaseline';
import theme from './theme/theme';
import AppLayout from './components/AppLayout';
import ErrorBoundary from './components/ErrorBoundary';
import Dashboard from './components/Dashboard';
import LeadList from './components/LeadList';
import ConversationView from './components/ConversationView';
import WhatsAppChat from './components/WhatsAppChat';
import NotificationBar from './components/NotificationBar';
import AwarenessStatus from './components/AwarenessStatus';
import RagEvaluationDashboard from './components/RagEvaluationDashboard';
import WhatsAppFailures from './components/WhatsAppFailures';
import { Toaster } from 'react-hot-toast';

function App() {
  return (
    <ThemeProvider theme={theme}>
      <CssBaseline />
      <Toaster position="top-right" />
      <NotificationBar />
      <Router>
        <ErrorBoundary>
          <AppLayout>
            <Routes>
              <Route path="/" element={<Navigate to="/dashboard" />} />
              <Route path="/dashboard" element={<Dashboard />} />
              <Route path="/leads" element={<LeadList />} />
              <Route path="/leads/:leadId/conversations" element={<ConversationView />} />
              <Route path="/whatsapp" element={<WhatsAppChat />} />
              <Route path="/awareness" element={<AwarenessStatus />} />
              <Route path="/whatsapp-failures" element={<WhatsAppFailures />} />
              <Route
                path="/rag-eval"
                element={
                  <ErrorBoundary componentName="RAG Evaluation Dashboard">
                    <RagEvaluationDashboard />
                  </ErrorBoundary>
                }
              />
            </Routes>
          </AppLayout>
        </ErrorBoundary>
      </Router>
    </ThemeProvider>
  );
}

export default App;