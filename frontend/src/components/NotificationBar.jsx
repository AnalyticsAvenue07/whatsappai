import React, { useState, useEffect } from 'react';
import { Snackbar, Alert } from '@mui/material';
import { websocketService } from '../services/websocket';

function NotificationBar() {
  const [open, setOpen] = useState(false);
  const [notification, setNotification] = useState({ message: '', severity: 'info' });

  useEffect(() => {
    websocketService.connect();
    websocketService.onMessage((data) => {
      if (data.type === 'notification') {
        showNotification(data.data.message, 'info');
      } else if (data.type === 'lead_update') {
        showNotification(`Lead ${data.update_type}: ${data.data.name || 'New Lead'}`, 'success');
      }
    });
    
    return () => {
      websocketService.disconnect();
    };
  }, []);

  const showNotification = (message, severity = 'info') => {
    setNotification({ message, severity });
    setOpen(true);
  };

  const handleClose = (event, reason) => {
    if (reason === 'clickaway') {
      return;
    }
    setOpen(false);
  };

  return (
    <Snackbar
      open={open}
      autoHideDuration={6000}
      onClose={handleClose}
      anchorOrigin={{ vertical: 'top', horizontal: 'right' }}
    >
      <Alert onClose={handleClose} severity={notification.severity} sx={{ width: '100%' }}>
        {notification.message}
      </Alert>
    </Snackbar>
  );
}

export default NotificationBar;