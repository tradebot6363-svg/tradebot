import { apiFetch } from '../lib/api';
import React from 'react';
import { Zap, ShieldCheck, PauseCircle, XCircle, AlertOctagon, Wifi, WifiOff, Sun, Moon, PlayCircle } from 'lucide-react';
import type { TelemetryState } from '../types';

interface HeaderProps {
  state: TelemetryState | null;
  isConnected: boolean;
  theme: 'light' | 'dark';
  onToggleTheme: () => void;
  onRefresh: () => void;
}

export const Header: React.FC<HeaderProps> = ({ state, isConnected, theme, onToggleTheme, onRefresh }) => {
  const [showReadinessDetails, setShowReadinessDetails] = React.useState(false);
  const isPaused = state?.is_paused ?? false;
  const isKillSwitch = state?.kill_switch_active ?? false;
  const fsmState = state?.fsm_state ?? 'WAITING_MARKET_OPEN';
  const brokerName = state?.broker_name ?? 'ANGELONE';
  const brokerUpper = brokerName.toUpperCase();
  const brokerBadge =
    brokerUpper === 'ANGELONE'
      ? 'ANGELONE (SMARTAPI)'
      : brokerUpper === 'KOTAKNEO'
      ? 'KOTAKNEO (TRADE API V2)'
      : brokerUpper === 'KITE'
      ? 'KITE (CONNECT)'
      : brokerUpper;
  const tradeMode = state?.trade_mode ?? 'PAPER';
  const health = state?.engine_health;
  const readiness = health?.readiness ?? (health ? (health.trading_ready ? 'READY' : 'LOCKED') : 'UNKNOWN');
  const readinessLabel = { READY: 'TRADING READY', PARTIAL: 'PARTIALLY READY', WAITING: 'WAITING FOR DATA', LOCKED: 'TRADING LOCKED', UNKNOWN: 'STATUS UNKNOWN' }[readiness];
  const fallbackDetails = health ? [
    health.manual_entry_lock && 'Manual entry lock active',
    health.entry_lock && 'Entry lock active',
    health.running === false && 'Engine stopped',
    health.loop_healthy === false && 'Engine loop unhealthy',
    health.lease_owned === false && 'Engine lease not owned',
    health.feed_required && !health.feed_healthy && 'Required feed unhealthy',
    health.reconciliation && `Reconciliation: ${health.reconciliation}`,
  ].filter(Boolean).join(' · ') : 'Engine status unavailable';
  const readinessDetails = health?.readiness_reasons?.join(' · ') || fallbackDetails;

  const [busyControl, setBusyControl] = React.useState(false);

  const handleTogglePause = async () => {
    if (busyControl) return;
    setBusyControl(true);
    const endpoint = isPaused ? '/api/control/resume' : '/api/control/pause';
    try {
      const res = await apiFetch(endpoint, { method: 'POST' });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || data.message || `Request failed (${res.status})`);
      if (data.status === 'BLOCKED') throw new Error(data.message || 'Resume blocked by safety interlock.');
      onRefresh();
    } catch (error) {
      alert(error instanceof Error ? error.message : 'Control request failed.');
    } finally {
      setBusyControl(false);
    }
  };

  const handleManualSquareOff = async () => {
    if (busyControl) return;
    if (confirm('Attempt to close all positions tracked by the engine? Exit orders may not fill immediately.')) {
      setBusyControl(true);
      try {
        const res = await apiFetch('/api/control/square-off', { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || data.message || `Request failed (${res.status})`);
        alert(data.message || `Square-off status: ${data.status}`);
        onRefresh();
      } catch (error) {
        alert(error instanceof Error ? error.message : 'Square-off request failed.');
      } finally {
        setBusyControl(false);
      }
    }
  };

  const handleKillSwitch = async () => {
    if (busyControl) return;
    if (confirm('Activate the emergency kill switch? The bot will pause entries and attempt to cancel its pending entry and close tracked positions. Check the broker for confirmation.')) {
      setBusyControl(true);
      try {
        const res = await apiFetch('/api/control/kill-switch', { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || data.message || `Request failed (${res.status})`);
        const actions = Array.isArray(data.actions) ? data.actions.join('\n') : 'No actions reported.';
        alert(`Kill switch: ${data.status}\n${actions}${data.entry_order_unresolved ? '\nEntry order remains unresolved.' : ''}${data.position_open ? '\nPosition remains open.' : ''}`);
        onRefresh();
      } catch (error) {
        alert(error instanceof Error ? error.message : 'Kill-switch request failed.');
      } finally {
        setBusyControl(false);
      }
    }
  };

  const handleResetKillSwitch = async () => {
    if (busyControl) return;
    if (confirm('Reset emergency kill switch and restore standby?')) {
      setBusyControl(true);
      try {
        const res = await apiFetch('/api/control/reset-kill-switch', { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || data.message || `Request failed (${res.status})`);
        alert(data.message || `Reset status: ${data.status}`);
        onRefresh();
      } catch (error) {
        alert(error instanceof Error ? error.message : 'Kill-switch reset failed.');
      } finally {
        setBusyControl(false);
      }
    }
  };

  return (
    <header className="dashboard-header border-b border-slate-800/80 bg-[#0c111c]/95 backdrop-blur sticky top-0 z-50 px-5 py-3 shadow-lg">
      <div className="dashboard-header-content max-w-[1700px] mx-auto flex flex-wrap items-center justify-between gap-4">
        
        {/* Brand & Market Session */}
        <div className="dashboard-header-info flex items-center gap-4">
          {/* Engine Status Pills */}
          <div className="dashboard-status-list flex items-center gap-2 text-xs flex-wrap">
            <div className={`px-2.5 py-1 rounded-md border font-bold flex items-center gap-1.5 mono ${
              isKillSwitch 
                ? 'bg-rose-500/20 border-rose-500/40 text-rose-400' 
                : isPaused
                ? 'bg-amber-500/20 border-amber-500/40 text-amber-400'
                : 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
            }`}>
              <span className={`w-2 h-2 rounded-full ${isKillSwitch ? 'bg-rose-400' : isPaused ? 'bg-amber-400' : 'bg-emerald-400 animate-pulse-subtle'}`}></span>
              <span>{fsmState}</span>
            </div>

            <div className="px-2.5 py-1 rounded-md bg-slate-900 border border-slate-700/60 text-slate-300 font-semibold flex items-center gap-1.5 mono">
              <ShieldCheck className="w-3.5 h-3.5 text-blue-400" />
              <span>{brokerBadge}</span>
            </div>

            <div className={`px-2.5 py-1 rounded-md border font-bold mono ${
              tradeMode === 'LIVE' ? 'bg-rose-500/15 border-rose-500/30 text-rose-400' : 'bg-amber-500/10 border-amber-500/30 text-amber-400'
            }`}>
              <span>{tradeMode === 'LIVE' ? 'LIVE MODE' : 'PAPER MODE'}</span>
            </div>

            <button type="button" onClick={() => setShowReadinessDetails(open => !open)} aria-expanded={showReadinessDetails} aria-controls="readiness-details" title="Show readiness details" className={`whitespace-nowrap px-2.5 py-1 rounded-md border font-bold mono ${
              readiness === 'READY' ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400' : readiness === 'LOCKED' ? 'bg-rose-500/15 border-rose-500/30 text-rose-400' : 'bg-amber-500/15 border-amber-500/30 text-amber-400'
            }`}>
              <span>{readinessLabel}</span>
              <span className="ml-1.5 font-normal" aria-hidden="true">{showReadinessDetails ? '▴' : '▾'}</span>
            </button>

            <div
              title={readinessDetails}
              className={`whitespace-nowrap px-2.5 py-1 rounded-md border font-bold mono ${
                readiness === 'READY'
                  ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
                  : readiness === 'PARTIAL'
                  ? 'bg-amber-500/15 border-amber-500/30 text-amber-400'
                  : 'bg-slate-800 border-slate-700 text-slate-300'
              }`}
            >
              <span>
                {readiness === 'READY'
                  ? 'DATA: LIVE'
                  : readiness === 'PARTIAL'
                  ? 'DATA: PARTIAL'
                  : 'DATA: WAITING'}
              </span>
            </div>

            <div className="px-2 py-1 rounded-md bg-slate-900 border border-slate-800 text-slate-400 flex items-center gap-1 mono text-[11px]">
              {isConnected ? <Wifi className="w-3 h-3 text-emerald-400" /> : <WifiOff className="w-3 h-3 text-rose-400" />}
              <span>{isConnected ? 'WS LIVE' : 'CONNECTING'}</span>
            </div>
          </div>
        </div>

        {/* Action Controls */}
        <div className="dashboard-header-actions flex items-center gap-2">
          <button
            onClick={onToggleTheme}
            aria-label={`Switch to ${theme === 'light' ? 'dark' : 'light'} theme`}
            aria-pressed={theme === 'dark'}
            className="px-3 py-1.5 rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-200 text-xs font-semibold flex items-center gap-1.5 transition"
          >
            {theme === 'light' ? <Moon className="w-3.5 h-3.5" /> : <Sun className="w-3.5 h-3.5" />}
            <span>{theme === 'light' ? 'Dark theme' : 'Light theme'}</span>
          </button>

          {isKillSwitch ? (
            <button
              onClick={handleResetKillSwitch}
              className="dashboard-reset-button px-3.5 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-bold flex items-center gap-1.5 transition active:scale-95 shadow-lg shadow-emerald-900/30"
            >
              <Zap className="w-3.5 h-3.5" />
              <span>Reset Kill Switch</span>
            </button>
          ) : null}

          <button
            onClick={handleTogglePause}
            className="px-3 py-1.5 rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-200 text-xs font-semibold flex items-center gap-1.5 transition active:scale-95"
          >
            {isPaused ? <PlayCircle className="w-3.5 h-3.5 text-emerald-400" /> : <PauseCircle className="w-3.5 h-3.5 text-amber-400" />}
            <span>{isPaused ? 'Resume Bot' : 'Pause Bot'}</span>
          </button>

          <button
            onClick={handleManualSquareOff}
            className="px-3 py-1.5 rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-200 text-xs font-semibold flex items-center gap-1.5 transition active:scale-95"
          >
            <XCircle className="w-3.5 h-3.5 text-orange-400" />
            <span>Square Off</span>
          </button>

          <button
            onClick={handleKillSwitch}
            className="dashboard-kill-button px-4 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-500 text-white text-xs font-bold flex items-center gap-1.5 shadow-lg shadow-rose-900/40 transition active:scale-95"
          >
            <AlertOctagon className="w-3.5 h-3.5" />
            <span>KILL SWITCH</span>
          </button>
        </div>

      </div>
      {showReadinessDetails && <div id="readiness-details" role="region" aria-label="Trading readiness details" className="mx-auto mt-3 max-w-[1700px] rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs text-slate-200 break-words">{readinessDetails || 'No additional readiness details.'}</div>}
    </header>
  );
};
