import React, { useState } from 'react';
import { Radio, Trash2 } from 'lucide-react';
import { apiFetch } from '../lib/api';
import type { EventLog } from '../types';

interface DecisionJournalProps {
  logs: EventLog[] | undefined;
}

export const DecisionJournal: React.FC<DecisionJournalProps> = ({ logs }) => {
  const [clearing, setClearing] = useState(false);
  const [clearError, setClearError] = useState<string | null>(null);

  const handleClear = async () => {
    if (!window.confirm('Clear Decision Journal & Audit logs? (Logs also auto-delete after 15 days.)')) return;
    setClearing(true);
    setClearError(null);
    try {
      const res = await apiFetch('/api/monitor/events/clear', { method: 'POST' });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        setClearError(data.detail || `Failed to clear logs (${res.status})`);
      }
    } catch (err) {
      setClearError(err instanceof Error ? err.message : 'Unable to clear logs');
    } finally {
      setClearing(false);
    }
  };

  const getBadgeColor = (lvl: string) => {
    if (lvl === 'CRITICAL') return 'bg-rose-500/20 text-rose-300 border border-rose-500/30';
    if (lvl === 'WARNING') return 'bg-amber-500/20 text-amber-300 border border-amber-500/30';
    return 'bg-blue-500/20 text-blue-300 border border-blue-500/30';
  };

  return (
    <div className="bg-[#0c111c] border border-slate-800 rounded-2xl p-5 shadow-xl">
      <div className="journal-header flex items-center justify-between border-b border-slate-800 pb-3 mb-3">
        <div className="flex items-center gap-2">
          <Radio className="w-4 h-4 text-emerald-400 animate-pulse-subtle" />
          <h3 className="text-xs font-bold uppercase tracking-wider text-slate-300">Live Decision & Activity Journal</h3>
        </div>
        <div className="flex items-center gap-3">
          <span className="text-[11px] text-slate-500">Auto-deletes after 15 days</span>
          <button
            type="button"
            disabled={clearing}
            onClick={handleClear}
            className="px-2 py-1 rounded bg-slate-800 hover:bg-rose-900/60 disabled:opacity-50 text-rose-300 border border-rose-500/30 text-[10px] font-bold flex items-center gap-1 transition"
          >
            <Trash2 className="w-3 h-3" /> Clear
          </button>
        </div>
      </div>
      {clearError && <div role="alert" className="mb-3 rounded-lg border border-rose-500/30 bg-rose-950/40 px-3 py-1.5 text-xs text-rose-300">{clearError}</div>}

      <div className="space-y-2 max-h-56 overflow-y-auto custom-scrollbar font-mono text-xs">
        {logs && logs.length > 0 ? (
          logs.slice(0, 20).map((evt, idx) => (
            <div key={idx} className="journal-entry flex flex-wrap items-start gap-2.5 p-2 rounded bg-slate-950/40 border border-slate-800/60 hover:bg-slate-900/60 transition">
              <span className="text-slate-500 shrink-0 font-bold">{evt.timestamp}</span>
              <span className={`px-1.5 py-0.2 rounded text-[10px] font-bold shrink-0 ${getBadgeColor(evt.level)}`}>
                {evt.category}
              </span>
              <span className="text-slate-400 font-semibold shrink-0">[{evt.event_name}]</span>
              <span className="min-w-0 flex-1 basis-64 break-words text-slate-300">{evt.message}</span>
            </div>
          ))
        ) : (
          <div className="text-center py-6 text-slate-500 text-xs">Awaiting live event telemetry stream...</div>
        )}
      </div>
    </div>
  );
};
