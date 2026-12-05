class WebSocketService {
  constructor() {
    this.ws = null;
    this.listeners = [];
    this.reconnectTimer = null;
    this.isConnected = false;
  }

  connect() {
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }

    // In development: vite.config.js proxies /ws → localhost:8000/ws
    // In production (Docker): Nginx /ws block proxies to backend:8000/ws
    const wsUrl = process.env.REACT_APP_WS_URL
      || `${window.location.protocol === 'https:' ? 'wss' : 'ws'}://${window.location.host}/ws`;

    try {
      this.ws = new WebSocket(wsUrl);

      this.ws.onopen = () => {
        this.isConnected = true;
        console.log('[WebSocket] Live link established');
      };

      this.ws.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data);
          this.listeners.forEach((listener) => {
            try {
              listener(data);
            } catch (err) {
              console.error('[WebSocket] Listener error:', err);
            }
          });
        } catch (err) {
          console.warn('[WebSocket] Non-JSON payload received:', event.data);
        }
      };

      this.ws.onerror = (error) => {
        this.isConnected = false;
        console.warn('[WebSocket] Connection alert:', error);
      };

      this.ws.onclose = () => {
        this.isConnected = false;
        if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
        this.reconnectTimer = setTimeout(() => this.connect(), 4000);
      };
    } catch (err) {
      console.error('[WebSocket] Initialization error:', err);
    }
  }

  disconnect() {
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    if (this.ws) {
      this.ws.close();
      this.ws = null;
    }
    this.isConnected = false;
  }

  onMessage(callback) {
    this.listeners.push(callback);
    // Return unsubscribe function for clean React useEffect lifecycle
    return () => {
      this.listeners = this.listeners.filter((cb) => cb !== callback);
    };
  }

  offMessage(callback) {
    this.listeners = this.listeners.filter((cb) => cb !== callback);
  }

  send(data) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(typeof data === 'string' ? data : JSON.stringify(data));
    }
  }
}

export const websocketService = new WebSocketService();