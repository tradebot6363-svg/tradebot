import { apiFetch } from '../lib/api';
import React, { useEffect, useState } from 'react';
import { Calendar, CheckCircle2, FileText, RefreshCw, ShieldCheck, Trash2, TrendingUp, UserRound, Wallet } from 'lucide-react';
import type { ProfileOverview } from '../types';

type PeriodTab = 'daily' | 'weekly' | 'monthly';

const formatInr = (value: number | null | undefined, signed = false) => {
  if (value === null || value === undefined || Number.isNaN(value)) return '--';
  const abs = Math.abs(value).toLocaleString('en-IN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  if (value < 0) return `-₹${abs}`;
  if (signed && value > 0) return `+₹${abs}`;
  return `₹${abs}`;
};

const pnlClass = (value: number) =>
  value > 0 ? 'text-emerald-400' : value < 0 ? 'text-rose-400' : 'text-slate-300';

export const ProfileView: React.FC = () => {
  const [data, setData] = useState<ProfileOverview | null>(null);
  const [period, setPeriod] = useState<PeriodTab>('daily');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);

  const load = async (activeCheck = () => true) => {
    setRefreshing(true);
    try {
      const res = await apiFetch('/api/profile/overview');
      if (!res.ok) throw new Error(`Unable to load profile (${res.status})`);
      const json: ProfileOverview = await res.json();
      if (!activeCheck()) return;
      setData(json);
      setError(null);
    } catch (e) {
      if (activeCheck()) setError(e instanceof Error ? e.message : 'Unable to load profile.');
    } finally {
      if (activeCheck()) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  };

  const handlePnlAction = async (kind: 'pdf' | 'pdf_delete' | 'delete_15d' | 'delete_all') => {
    if (kind === 'pdf_delete' && !window.confirm('Download P&L PDF backup and delete all saved P&L & closed trade history from database?')) return;
    if (kind === 'delete_15d' && !window.confirm('Delete P&L ledger and closed trade history older than 15 days?')) return;
    if (kind === 'delete_all' && !window.confirm('Delete ALL saved P&L ledger and closed trade history from database? (Active/open positions are protected.)')) return;
    setBusyAction(kind);
    setActionMsg(null);
    try {
      if (kind === 'pdf' || kind === 'pdf_delete') {
        const res = await apiFetch('/api/profile/pnl/export-pdf');
        if (!res.ok) {
          setActionMsg({ kind: 'err', text: `PDF backup failed (${res.status})` });
          return;
        }
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `tradebot_pnl_statement_${new Date().toISOString().slice(0, 10)}.pdf`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
      }
      if (kind !== 'pdf') {
        const mode = kind === 'delete_15d' ? 'older_than_15_days' : 'all';
        const res = await apiFetch('/api/profile/pnl/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ mode }),
        });
        const respData = await res.json().catch(() => ({}));
        if (!res.ok) {
          setActionMsg({ kind: 'err', text: respData.detail || `Delete failed (${res.status})` });
          return;
        }
        await load();
        setActionMsg({
          kind: 'ok',
          text: kind === 'pdf_delete'
            ? 'P&L PDF backup downloaded and database history cleared.'
            : mode === 'older_than_15_days'
              ? 'Removed P&L & trade history older than 15 days.'
              : 'All saved P&L & closed trade history cleared from database.',
        });
      } else {
        setActionMsg({ kind: 'ok', text: 'P&L PDF backup downloaded.' });
      }
    } catch (e) {
      setActionMsg({ kind: 'err', text: e instanceof Error ? e.message : 'Action failed' });
    } finally {
      setBusyAction(null);
    }
  };

  useEffect(() => {
    let active = true;
    load(() => active);
    const timer = setInterval(() => load(() => active), 30000);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, []);

  if (loading && !data) {
    return (
      <div className="bg-[#0c111c] border border-slate-800 rounded-2xl p-6 text-sm text-slate-400">
        Loading account profile &amp; P&amp;L ledger…
      </div>
    );
  }

  if (!data) {
    return (
      <div className="bg-[#0c111c] border border-rose-800/50 rounded-2xl p-6 text-sm text-rose-400">
        {error || 'Profile data unavailable.'}
      </div>
    );
  }

  const { profile, pnl } = data;
  const { cards } = pnl;

  return (
    <div className="space-y-6">
      {error && (
        <div role="alert" className="rounded-lg border border-amber-500/30 p-3 text-sm text-amber-400">
          {error}
        </div>
      )}

      {/* Account & Broker Profile Card */}
      <section className="bg-[#0c111c] border border-slate-800 rounded-2xl p-6 shadow-xl">
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-800 pb-4 mb-5">
          <div className="flex items-center gap-3">
            <div className="w-11 h-11 rounded-xl bg-blue-600/20 border border-blue-500/30 flex items-center justify-center text-blue-400">
              <UserRound className="w-5 h-5" />
            </div>
            <div>
              <h2 className="text-lg font-bold text-white flex items-center gap-2">
                {profile.client_name || profile.username}
                <span className={`px-2 py-0.5 rounded text-[10px] font-bold uppercase ${
                  profile.trade_mode === 'LIVE'
                    ? 'bg-rose-500/20 text-rose-300 border border-rose-500/30'
                    : 'bg-amber-500/20 text-amber-300 border border-amber-500/30'
                }`}>
                  {profile.trade_mode} MODE
                </span>
              </h2>
              <p className="text-xs text-slate-400 mt-0.5">
                Broker: <span className="text-slate-200 font-semibold">{profile.broker}</span>
                {' · '}UCC: <span className="mono text-slate-200">{profile.account_id_masked}</span>
                {' · '}Mobile: <span className="mono text-slate-200">{profile.mobile_masked}</span>
                {' · '}Dashboard User: <span className="text-slate-200">{profile.username}</span>
              </p>
            </div>
          </div>

          <div className="flex items-center gap-3">
            <span className={`inline-flex items-center gap-1.5 px-3 py-1 rounded-full text-xs font-semibold border ${
              profile.credentials_configured
                ? 'bg-emerald-500/10 text-emerald-400 border-emerald-500/30'
                : 'bg-rose-500/10 text-rose-400 border-rose-500/30'
            }`}>
              <CheckCircle2 className="w-3.5 h-3.5" />
              {profile.credentials_configured ? 'Broker Credentials Ready' : 'Credentials Incomplete'}
            </span>
            <button
              type="button"
              onClick={() => load()}
              disabled={refreshing}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-slate-900 border border-slate-700 hover:bg-slate-800 text-xs font-semibold text-slate-200 transition cursor-pointer disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${refreshing ? 'animate-spin' : ''}`} />
              Refresh
            </button>
          </div>
        </div>

        <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
          <div className="bg-slate-950/60 border border-slate-800/80 rounded-xl p-4">
            <div className="text-[10px] uppercase font-bold text-slate-400 flex items-center gap-1.5">
              <Wallet className="w-3.5 h-3.5 text-blue-400" />
              {profile.trade_mode === 'LIVE' ? 'Available Margin' : 'Paper Cash Balance'}
            </div>
            <div className="text-xl font-black text-white mono mt-1.5">
              {formatInr(profile.available_margin_inr)}
            </div>
          </div>

          <div className="bg-slate-950/60 border border-slate-800/80 rounded-xl p-4">
            <div className="text-[10px] uppercase font-bold text-slate-400">Active Instrument</div>
            <div className="text-xl font-black text-white mono mt-1.5">
              {profile.exchange} · {profile.underlying}
            </div>
            <div className="text-[11px] text-slate-500 mt-0.5">
              {profile.lots} lot(s) · SL {profile.stop_loss_points} / Target {profile.target_points}
            </div>
          </div>

          <div className="bg-slate-950/60 border border-slate-800/80 rounded-xl p-4">
            <div className="text-[10px] uppercase font-bold text-slate-400">Trigger Window (IST)</div>
            <div className="text-xl font-black text-white mono mt-1.5">
              {profile.trigger_window_start} – {profile.trigger_window_end}
            </div>
            <div className="text-[11px] text-slate-500 mt-0.5">Engine: {profile.fsm_state}</div>
          </div>

          <div className="bg-slate-950/60 border border-slate-800/80 rounded-xl p-4">
            <div className="text-[10px] uppercase font-bold text-slate-400">Open Unrealized P&amp;L</div>
            <div className={`text-xl font-black mono mt-1.5 ${pnlClass(profile.open_unrealized_pnl)}`}>
              {formatInr(profile.open_unrealized_pnl, true)}
            </div>
            <div className="text-[11px] text-slate-500 mt-0.5">
              {profile.open_positions_count} active position(s)
            </div>
          </div>
        </div>
      </section>

      {/* Realized P&L Summary Cards (INR) */}
      <section className="grid grid-cols-2 md:grid-cols-4 gap-4">
        <div className="bg-[#0c111c] border border-slate-800 p-4 rounded-xl shadow-md">
          <div className="text-[10px] uppercase font-bold text-slate-400">Today Net P&amp;L</div>
          <div className={`text-2xl font-black mono mt-1 ${pnlClass(cards.today.net_pnl)}`}>
            {formatInr(cards.today.net_pnl, true)}
          </div>
          <div className="text-[11px] text-slate-500 mt-1">
            {cards.today.date} · {cards.today.trades} trade(s)
          </div>
        </div>

        <div className="bg-[#0c111c] border border-slate-800 p-4 rounded-xl shadow-md">
          <div className="text-[10px] uppercase font-bold text-slate-400">This Week Net P&amp;L</div>
          <div className={`text-2xl font-black mono mt-1 ${pnlClass(cards.this_week.net_pnl)}`}>
            {formatInr(cards.this_week.net_pnl, true)}
          </div>
          <div className="text-[11px] text-slate-500 mt-1">
            {cards.this_week.week_start} to {cards.this_week.week_end} · {cards.this_week.trades} trade(s)
          </div>
        </div>

        <div className="bg-[#0c111c] border border-slate-800 p-4 rounded-xl shadow-md">
          <div className="text-[10px] uppercase font-bold text-slate-400">This Month Net P&amp;L</div>
          <div className={`text-2xl font-black mono mt-1 ${pnlClass(cards.this_month.net_pnl)}`}>
            {formatInr(cards.this_month.net_pnl, true)}
          </div>
          <div className="text-[11px] text-slate-500 mt-1">
            {cards.this_month.month_label} · {cards.this_month.trades} trade(s)
          </div>
        </div>

        <div className="bg-[#0c111c] border border-slate-800 p-4 rounded-xl shadow-md">
          <div className="text-[10px] uppercase font-bold text-slate-400">All-Time Net P&amp;L</div>
          <div className={`text-2xl font-black mono mt-1 ${pnlClass(cards.all_time.net_pnl)}`}>
            {formatInr(cards.all_time.net_pnl, true)}
          </div>
          <div className="text-[11px] text-slate-500 mt-1">
            {cards.all_time.winning_days}W / {cards.all_time.losing_days}L days · {cards.all_time.trades} trade(s)
          </div>
        </div>
      </section>

      {/* Daily / Weekly / Monthly Permanent P&L Ledger */}
      <section className="bg-[#0c111c] border border-slate-800 rounded-2xl p-5 shadow-xl">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800 pb-4 mb-4">
          <div>
            <h3 className="text-sm font-bold uppercase tracking-wider text-white flex items-center gap-2">
              <TrendingUp className="w-4 h-4 text-blue-400" /> Automatic Profit &amp; Loss Statement (₹)
            </h3>
            <p className="text-xs text-slate-400 mt-1 flex items-center gap-1.5">
              <ShieldCheck className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
              Preserved across 15-day log cleanups. Export a PDF backup or delete old P&amp;L records anytime to free DB space.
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
              onClick={() => handlePnlAction('pdf')}
              className="px-3 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-500 disabled:opacity-50 text-white font-bold text-xs flex items-center gap-1.5 transition cursor-pointer"
            >
              <FileText className="w-3.5 h-3.5" /> Backup PDF
            </button>
            <button
              type="button"
              disabled={busyAction !== null}
              onClick={() => handlePnlAction('pdf_delete')}
              className="px-3 py-1.5 rounded-lg bg-amber-600 hover:bg-amber-500 disabled:opacity-50 text-white font-bold text-xs flex items-center gap-1.5 transition cursor-pointer"
            >
              <FileText className="w-3.5 h-3.5" /> PDF &amp; Delete
            </button>
            <button
              type="button"
              disabled={busyAction !== null}
              onClick={() => handlePnlAction('delete_15d')}
              className="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 disabled:opacity-50 text-slate-200 font-bold text-xs flex items-center gap-1.5 transition border border-slate-700 cursor-pointer"
            >
              <Trash2 className="w-3.5 h-3.5" /> Delete &gt;15d
            </button>
            <button
              type="button"
              disabled={busyAction !== null}
              onClick={() => handlePnlAction('delete_all')}
              className="px-3 py-1.5 rounded-lg bg-rose-600/90 hover:bg-rose-500 disabled:opacity-50 text-white font-bold text-xs flex items-center gap-1.5 transition cursor-pointer"
            >
              <Trash2 className="w-3.5 h-3.5" /> Delete All
            </button>

            <div className="inline-flex rounded-lg bg-slate-950/80 border border-slate-800 p-1 text-xs font-semibold">
              {(['daily', 'weekly', 'monthly'] as PeriodTab[]).map((tab) => (
                <button
                  key={tab}
                  type="button"
                  onClick={() => setPeriod(tab)}
                  className={`px-3 py-1 rounded-md capitalize transition cursor-pointer flex items-center gap-1.5 ${
                    period === tab
                      ? 'bg-blue-600 text-white shadow-sm'
                      : 'text-slate-400 hover:text-white'
                  }`}
                >
                  <Calendar className="w-3.5 h-3.5" />
                  {tab}
                </button>
              ))}
            </div>
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-xs mono text-left">
            <thead>
              <tr className="text-slate-500 border-b border-slate-800">
                <th className="py-2.5 pr-4">{period === 'daily' ? 'Date' : period === 'weekly' ? 'Week (Mon–Sun)' : 'Month'}</th>
                {period !== 'daily' && <th className="py-2.5 pr-4">Trading Days</th>}
                <th className="py-2.5 pr-4">Trades</th>
                <th className="py-2.5 pr-4">Gross P&amp;L (₹)</th>
                <th className="py-2.5 pr-4">Charges (₹)</th>
                <th className="py-2.5">Net P&amp;L (₹)</th>
              </tr>
            </thead>
            <tbody>
              {period === 'daily' && (
                pnl.daily.length > 0 ? pnl.daily.map((row) => (
                  <tr key={row.date} className="border-t border-slate-800/60 text-slate-200 hover:bg-slate-900/40">
                    <td className="py-2.5 pr-4 font-bold">{row.date}</td>
                    <td className="py-2.5 pr-4">{row.trades}</td>
                    <td className={`py-2.5 pr-4 ${pnlClass(row.gross_pnl)}`}>{formatInr(row.gross_pnl, true)}</td>
                    <td className="py-2.5 pr-4 text-slate-400">{formatInr(row.charges)}</td>
                    <td className={`py-2.5 font-bold ${pnlClass(row.net_pnl)}`}>{formatInr(row.net_pnl, true)}</td>
                  </tr>
                )) : (
                  <tr>
                    <td colSpan={5} className="py-8 text-center text-slate-500">
                      No closed trades recorded yet. Daily P&amp;L appears here automatically after each closed trade.
                    </td>
                  </tr>
                )
              )}

              {period === 'weekly' && (
                pnl.weekly.length > 0 ? pnl.weekly.map((row) => (
                  <tr key={row.week_key} className="border-t border-slate-800/60 text-slate-200 hover:bg-slate-900/40">
                    <td className="py-2.5 pr-4 font-bold">
                      {row.week_key} <span className="text-slate-400 font-normal">({row.week_start} → {row.week_end})</span>
                    </td>
                    <td className="py-2.5 pr-4">{row.days}</td>
                    <td className="py-2.5 pr-4">{row.trades}</td>
                    <td className={`py-2.5 pr-4 ${pnlClass(row.gross_pnl)}`}>{formatInr(row.gross_pnl, true)}</td>
                    <td className="py-2.5 pr-4 text-slate-400">{formatInr(row.charges)}</td>
                    <td className={`py-2.5 font-bold ${pnlClass(row.net_pnl)}`}>{formatInr(row.net_pnl, true)}</td>
                  </tr>
                )) : (
                  <tr>
                    <td colSpan={6} className="py-8 text-center text-slate-500">
                      No weekly P&amp;L records yet.
                    </td>
                  </tr>
                )
              )}

              {period === 'monthly' && (
                pnl.monthly.length > 0 ? pnl.monthly.map((row) => (
                  <tr key={row.month_key} className="border-t border-slate-800/60 text-slate-200 hover:bg-slate-900/40">
                    <td className="py-2.5 pr-4 font-bold">{row.month_label}</td>
                    <td className="py-2.5 pr-4">{row.days}</td>
                    <td className="py-2.5 pr-4">{row.trades}</td>
                    <td className={`py-2.5 pr-4 ${pnlClass(row.gross_pnl)}`}>{formatInr(row.gross_pnl, true)}</td>
                    <td className="py-2.5 pr-4 text-slate-400">{formatInr(row.charges)}</td>
                    <td className={`py-2.5 font-bold ${pnlClass(row.net_pnl)}`}>{formatInr(row.net_pnl, true)}</td>
                  </tr>
                )) : (
                  <tr>
                    <td colSpan={6} className="py-8 text-center text-slate-500">
                      No monthly P&amp;L records yet.
                    </td>
                  </tr>
                )
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
};
