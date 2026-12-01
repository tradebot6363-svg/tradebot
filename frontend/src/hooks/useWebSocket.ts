import { useEffect, useState, useRef } from 'react';
import type { TelemetryState } from '../types';
import { apiFetch } from '../lib/api';

export function useWebSocket() {
  const [state, setState] = useState<TelemetryState | null>(null);
  const [isConnected, setIsConnected] = useState(false);
  const [lastUpdateAt, setLastUpdateAt] = useState<number | null>(null);
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const wsRef = useRef<WebSocket | null>(null);

  useEffect(() => {
    let reconnectTimeout: ReturnType<typeof setTimeout> | null = null;
    let pollInterval: ReturnType<typeof setInterval> | null = null;
    let heartbeatInterval: ReturnType<typeof setInterval> | null = null;
    let disposed = false;
    let reconnectDelay = 1000;

    const applyState = (data: TelemetryState) => { setState(data); setLastUpdateAt(Date.now()); };
    const connect = () => {
      if (disposed) return;
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = new WebSocket(`${protocol}//${window.location.host}/ws`);
      wsRef.current = ws;
      ws.onopen = () => {
        setIsConnected(true); setConnectionError(null); reconnectDelay = 1000;
        heartbeatInterval = setInterval(() => { if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ action: 'PING' })); }, 15000);
      };
      ws.onmessage = (event) => {
        try { const msg = JSON.parse(event.data); if (msg.type === 'STATE_UPDATE') applyState(msg.data); }
        catch { setConnectionError('Invalid telemetry payload received'); }
      };
      ws.onclose = (event) => {
        setIsConnected(false);
        if (heartbeatInterval) clearInterval(heartbeatInterval);
        if (!disposed) { setConnectionError(`Live connection closed (${event.code})`); reconnectTimeout = setTimeout(connect, reconnectDelay); reconnectDelay = Math.min(15000, reconnectDelay * 2); }
      };
      ws.onerror = () => { setConnectionError('Live connection error'); ws.close(); };
    };
    connect();

    const poll = async () => {
      try {
        const res = await apiFetch('/api/monitor/status');
        if (res.ok) applyState(await res.json());
        else if (res.status !== 401) setConnectionError(`Telemetry request failed (${res.status})`);
      } catch { setConnectionError('Unable to refresh telemetry'); }
    };
    poll();
    pollInterval = setInterval(poll, 3000);
    return () => {
      disposed = true;
      if (reconnectTimeout) clearTimeout(reconnectTimeout);
      if (pollInterval) clearInterval(pollInterval);
      if (heartbeatInterval) clearInterval(heartbeatInterval);
      if (wsRef.current) wsRef.current.close(1000, 'Dashboard unmounted');
    };
  }, []);

  const isStale = lastUpdateAt === null || Date.now() - lastUpdateAt > 10000;
  return { state, isConnected, lastUpdateAt, isStale, connectionError };
}
