import { useCallback, useEffect, useState, useRef } from 'react';
import type { TelemetryState } from '../types';
import { apiFetch } from '../lib/api';

export function useWebSocket(enabled: boolean = true) {
  const [state, setState] = useState<TelemetryState | null>(null);
  const [isConnected, setIsConnected] = useState(false);
  const [lastUpdateAt, setLastUpdateAt] = useState<number | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const lastWsUpdateRef = useRef<number>(0);

  const applyState = useCallback((data: TelemetryState) => {
    const now = Date.now();
    setState(data);
    setLastUpdateAt(now);
    setNowMs(now);
    setConnectionError(null);
  }, []);

  const refresh = useCallback(async () => {
    if (!enabled) return;
    const startedAt = Date.now();
    try {
      const res = await apiFetch('/api/monitor/status');
      if (res.ok) {
        const data = await res.json();
        if (startedAt >= lastWsUpdateRef.current) {
          applyState(data);
        }
      } else if (res.status !== 401) {
        setConnectionError(`Telemetry request failed (${res.status})`);
      }
    } catch {
      setConnectionError('Unable to refresh telemetry');
    }
  }, [enabled, applyState]);

  useEffect(() => {
    if (!enabled) {
      setState(null);
      setLastUpdateAt(null);
      setIsConnected(false);
      setConnectionError(null);
      lastWsUpdateRef.current = 0;
      return;
    }
    let reconnectTimeout: ReturnType<typeof setTimeout> | null = null;
    let pollInterval: ReturnType<typeof setInterval> | null = null;
    let heartbeatInterval: ReturnType<typeof setInterval> | null = null;
    let staleTimer: ReturnType<typeof setInterval> | null = null;
    let disposed = false;
    let reconnectDelay = 1000;

    const connect = () => {
      if (disposed) return;
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = new WebSocket(`${protocol}//${window.location.host}/ws`);
      wsRef.current = ws;
      ws.onopen = () => {
        if (disposed) {
          ws.close(1000, 'Dashboard unmounted');
          return;
        }
        setIsConnected(true); setConnectionError(null); reconnectDelay = 1000;
        if (heartbeatInterval) clearInterval(heartbeatInterval);
        heartbeatInterval = setInterval(() => { if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ action: 'PING' })); }, 15000);
      };
      ws.onmessage = (event) => {
        if (disposed) return;
        try {
          const msg = JSON.parse(event.data);
          if (msg.type === 'STATE_UPDATE') {
            lastWsUpdateRef.current = Date.now();
            applyState(msg.data);
          }
        } catch {
          setConnectionError('Invalid telemetry payload received');
        }
      };
      ws.onclose = (event) => {
        if (heartbeatInterval) { clearInterval(heartbeatInterval); heartbeatInterval = null; }
        if (disposed) return;
        setIsConnected(false);
        setConnectionError(`Live connection closed (${event.code})`);
        reconnectTimeout = setTimeout(connect, reconnectDelay);
        reconnectDelay = Math.min(15000, reconnectDelay * 2);
      };
      ws.onerror = () => {
        if (disposed) return;
        setConnectionError('Live connection error');
        ws.close();
      };
    };
    connect();

    refresh();
    pollInterval = setInterval(refresh, 3000);
    staleTimer = setInterval(() => setNowMs(Date.now()), 2000);
    return () => {
      disposed = true;
      if (reconnectTimeout) clearTimeout(reconnectTimeout);
      if (pollInterval) clearInterval(pollInterval);
      if (heartbeatInterval) clearInterval(heartbeatInterval);
      if (staleTimer) clearInterval(staleTimer);
      if (wsRef.current) wsRef.current.close(1000, 'Dashboard unmounted');
    };
  }, [enabled, applyState, refresh]);

  const isStale = lastUpdateAt === null || nowMs - lastUpdateAt > 10000;
  return { state, isConnected, lastUpdateAt, isStale, connectionError, refresh };
}
