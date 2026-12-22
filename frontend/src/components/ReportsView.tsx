import { apiFetch } from '../lib/api';
import React, { useEffect, useState } from 'react';
import { Download, FileText, Trash2, TrendingUp } from 'lucide-react';
import { ResponsiveContainer, AreaChart, Area, XAxis, YAxis, Tooltip, CartesianGrid } from 'recharts';
import type { PerformanceReport } from '../types';

interface ReportsViewProps {
  theme: 'light' | 'dark';
}

export const ReportsView: React.FC<ReportsViewProps> = ({ theme }) => {
  const [report, setReport] = useState<PerformanceReport | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);

  const fetchSeqRef = React.useRef(0);

  const fetchReport = async (activeCheck = () => true) => {
    const seq = ++fetchSeqRef.current;
    try {
      const res = await apiFetch('/api/reports/summary');
      if (!res.ok) throw new Error(`Report request failed (${res.status})`);
      const data = await res.json();
      if (!activeCheck() || seq !== fetchSeqRef.current) return;
      setReport(data);
      setLoadError(false);
    } catch (e) {
      console.error(e);
      if (activeCheck() && seq === fetchSeqRef.current) setLoadError(true);
    }
  };

  useEffect(() => {
    let mounted = true;
    fetchReport(() => mounted);
    const timer = setInterval(() => fetchReport(() => mounted), 30000);
    return () => { mounted = false; clearInterval(timer); };
  }, []);

  const downloadCsv = async () => {
    setBusyAction('csv');
    setActionMsg(null);
    try {
      const res = await apiFetch('/api/reports/export-csv');
      if (!res.ok) {
        setActionMsg({ kind: 'err', text: `CSV export failed (${res.status})` });
        return;
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `tradebot_records_${new Date().toISOString().slice(0, 10)}.csv`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      setActionMsg({ kind: 'ok', text: 'CSV backup downloaded.' });
    } catch (e) {
      setActionMsg({ kind: 'err', text: e instanceof Error ? e.message : 'CSV export failed' });
    } finally {
      setBusyAction(null);
    }
  };

  const downloadPdf = async (): Promise<boolean> => {
    const res = await apiFetch('/api/reports/export-pdf');
    if (!res.ok) {
      setActionMsg({ kind: 'err', text: `PDF export failed (${res.status})` });
      return false;
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `tradebot_backup_${new Date().toISOString().slice(0, 10)}.pdf`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    return true;
  };

  const handleAction = async (kind: 'pdf' | 'pdf_delete' | 'delete_15d' | 'delete_all') => {
    if (kind === 'pdf_delete' && !window.confirm('Download PDF backup and delete all closed reports, orders, and journal history?')) return;
    if (kind === 'delete_15d' && !window.confirm('Delete all logs, orders, and closed reports older than 15 days?')) return;
    if (kind === 'delete_all' && !window.confirm('Delete ALL closed reports, orders, and journal history? (Active/open trades are protected.)')) return;
    setBusyAction(kind);
    setActionMsg(null);
    try {
      if (kind === 'pdf' || kind === 'pdf_delete') {
        const ok = await downloadPdf();
        if (!ok) return;
      }
      if (kind === 'pdf_delete' || kind === 'delete_15d' || kind === 'delete_all') {
        const mode = kind === 'delete_15d' ? 'older_than_15_days' : 'all';
        const res = await apiFetch('/api/reports/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ mode, include_events: true }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          setActionMsg({ kind: 'err', text: data.detail || `Delete failed (${res.status})` });
          return;
        }
        await fetchReport();
        setActionMsg({
          kind: 'ok',
          text: kind === 'pdf_delete'
            ? 'PDF backup downloaded and closed history cleared.'
            : mode === 'older_than_15_days'
              ? 'Removed records older than 15 days.'
              : 'All closed reports, orders, and journal logs cleared.',
        });
      } else {
        setActionMsg({ kind: 'ok', text: 'PDF backup downloaded.' });
      }
    } catch (e) {
      setActionMsg({ kind: 'err', text: e instanceof Error ? e.message : 'Action failed' });
    } finally {
      setBusyAction(null);
    }
  };

  const m = report?.metrics;
  const equityData = report?.equity_curve || [];

  if (!report) return <div role={loadError ? 'alert' : 'status'} className="rounded-2xl border border-slate-800 bg-[#0c111c] p-5 text-sm text-slate-400">{loadError ? 'Unable to load performance report. Retrying automatically.' : 'Loading performance report…'}</div>;

  return (
    <div className="space-y-6">
      {loadError && <div role="alert" className="rounded-lg border border-amber-500/30 p-3 text-sm text-amber-400">Unable to refresh the report. Displayed values may be out of date.</div>}
      
      {/* Metrics Row */}
      <div className="report-metrics-grid grid grid-cols-2 md:grid-cols-4 gap-4">
        <div className="bg-[#0c111c] border border-slate-800 p-4 rounded-xl shadow-md">
          <div className="text-[10px] uppercase font-bold text-slate-400">Win Rate</div>
          <div className="text-2xl font-black text-emerald-400 mono mt-1">
            {m?.win_rate_pct ?? 0}%
          </div>
          <div className="text-[11px] text-slate-500 mt-0.5">
            {m?.winning_trades ?? 0} Wins &bull; {m?.losing_trades ?? 0} Losses
          </div>
        </div>

        <div className="bg-[#0c111c] border border-slate-800 p-4 rounded-xl shadow-md">
          <div className="text-[10px] uppercase font-bold text-slate-400">Profit Factor</div>
          <div className="text-2xl font-black text-blue-400 mono mt-1">
            {m ? (m.profit_factor === null ? "∞" : m.profit_factor) : 0}
          </div>
          <div className="text-[11px] text-slate-500 mt-0.5">Gross Win / Gross Loss</div>
        </div>

        <div className="bg-[#0c111c] border border-slate-800 p-4 rounded-xl shadow-md">
          <div className="text-[10px] uppercase font-bold text-slate-400">Total Net P&amp;L</div>
          <div className={`text-2xl font-black mono mt-1 ${(m?.net_pnl ?? 0) >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
            {(m?.net_pnl ?? 0) >= 0 ? '+' : ''}₹{m?.net_pnl?.toFixed(2) ?? '0.00'}
          </div>
          <div className="text-[11px] text-slate-500 mt-0.5">After brokerage &amp; STT</div>
        </div>

        <div className="bg-[#0c111c] border border-slate-800 p-4 rounded-xl shadow-md">
          <div className="text-[10px] uppercase font-bold text-slate-400">Max Drawdown</div>
          <div className="text-2xl font-black text-rose-400 mono mt-1">
            ₹{m?.max_drawdown?.toFixed(2) ?? '0.00'}
          </div>
          <div className="text-[11px] text-slate-500 mt-0.5">Peak-to-trough decline</div>
        </div>
      </div>

      {/* Equity Curve Chart */}
      <div className="bg-[#0c111c] border border-slate-800 rounded-2xl p-5 shadow-xl">
        <h3 className="text-xs font-bold uppercase tracking-wider text-slate-300 mb-4 flex items-center gap-2">
          <TrendingUp className="w-4 h-4 text-emerald-400" /> Cumulative Equity Growth (INR)
        </h3>
        <div className="h-64 w-full">
          <ResponsiveContainer width="100%" height="100%">
            <AreaChart data={equityData} margin={{ top: 10, right: 10, left: 0, bottom: 0 }}>
              <defs>
                <linearGradient id="equityGrad" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="5%" stopColor="#10b981" stopOpacity={0.4}/>
                  <stop offset="95%" stopColor="#10b981" stopOpacity={0.0}/>
                </linearGradient>
              </defs>
              <CartesianGrid strokeDasharray="3 3" stroke={theme === 'light' ? '#dbe3ee' : '#1e293b'} />
              <XAxis dataKey="date" stroke={theme === 'light' ? '#64748b' : '#64748b'} fontSize={11} />
              <YAxis stroke={theme === 'light' ? '#64748b' : '#64748b'} fontSize={11} tickFormatter={(v) => `₹${v}`} />
              <Tooltip 
                contentStyle={{
                  backgroundColor: theme === 'light' ? '#ffffff' : '#0f172a',
                  borderColor: theme === 'light' ? '#cbd5e1' : '#334155',
                  color: theme === 'light' ? '#0f172a' : '#f8fafc',
                  borderRadius: '8px',
                  fontSize: '12px'
                }}
                formatter={(val: any) => [`₹${Number(val).toFixed(2)}`, 'Cumulative P&L']}
              />
              <Area type="monotone" dataKey="cumulative" stroke="#10b981" strokeWidth={2} fillOpacity={1} fill="url(#equityGrad)" />
            </AreaChart>
          </ResponsiveContainer>
        </div>
      </div>

      {/* Export & Retention Strip */}
      <div className="report-export flex flex-col lg:flex-row lg:items-center lg:justify-between gap-4 bg-[#0c111c] border border-slate-800 p-4 rounded-xl shadow-md">
        <div>
          <h3 className="text-xs font-bold uppercase tracking-wider text-white">Backup, PDF Report &amp; Data Retention</h3>
          <p className="text-[11px] text-slate-400 mt-0.5">
            Logs auto-purge after 15 days. Export CSV/PDF backups or manually clear closed history below.
          </p>
          {actionMsg && (
            <p className={`text-xs mt-1.5 font-medium ${actionMsg.kind === 'ok' ? 'text-emerald-400' : 'text-rose-400'}`}>
              {actionMsg.text}
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={busyAction !== null}
            onClick={downloadCsv}
            className="px-3 py-2 rounded-lg bg-slate-800 hover:bg-slate-700 disabled:opacity-50 text-slate-200 font-bold text-xs flex items-center gap-1.5 border border-slate-700 transition"
          >
            <Download className="w-3.5 h-3.5" /> CSV
          </button>
          <button
            type="button"
            disabled={busyAction !== null}
            onClick={() => handleAction('pdf')}
            className="px-3 py-2 rounded-lg bg-blue-600 hover:bg-blue-500 disabled:opacity-50 text-white font-bold text-xs flex items-center gap-1.5 transition"
          >
            <FileText className="w-3.5 h-3.5" /> Backup PDF
          </button>
          <button
            type="button"
            disabled={busyAction !== null}
            onClick={() => handleAction('pdf_delete')}
            className="px-3 py-2 rounded-lg bg-amber-600 hover:bg-amber-500 disabled:opacity-50 text-white font-bold text-xs flex items-center gap-1.5 transition"
          >
            <FileText className="w-3.5 h-3.5" /> PDF Backup &amp; Delete
          </button>
          <button
            type="button"
            disabled={busyAction !== null}
            onClick={() => handleAction('delete_15d')}
            className="px-3 py-2 rounded-lg bg-slate-800 hover:bg-rose-900/60 disabled:opacity-50 text-rose-300 border border-rose-500/30 font-bold text-xs flex items-center gap-1.5 transition"
          >
            <Trash2 className="w-3.5 h-3.5" /> Delete &gt;15d
          </button>
          <button
            type="button"
            disabled={busyAction !== null}
            onClick={() => handleAction('delete_all')}
            className="px-3 py-2 rounded-lg bg-rose-600 hover:bg-rose-500 disabled:opacity-50 text-white font-bold text-xs flex items-center gap-1.5 transition"
          >
            <Trash2 className="w-3.5 h-3.5" /> Delete All
          </button>
        </div>
      </div>

    </div>
  );
};
