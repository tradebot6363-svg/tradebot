import React from 'react';
import { Award } from 'lucide-react';
import type { PoolRow, PoolSnapshot } from '../types';

interface Props {
  pool: PoolSnapshot | null | undefined;
  message?: string;
  windowStart?: string | null;
  windowEnd?: string | null;
}

const Flag: React.FC<{ ok: boolean }> = ({ ok }) => (
  <span className={ok ? 'text-emerald-400 font-bold' : 'text-slate-600'}>{ok ? 'YES' : 'no'}</span>
);

const quoteTime = (value: string | null | undefined) => {
  if (!value) return '--';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '--';
  return new Intl.DateTimeFormat('en-GB', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }).format(date);
};

const shortStatus = (status: string) => status.startsWith('Waiting for fresh quotes:') ? 'Waiting for fresh quotes' : status;

const Side: React.FC<{ title: string; rows: PoolRow[]; tone: string; paired: boolean }> = ({ title, rows, tone, paired }) => (
  <div className={`min-w-0 bg-[#0c111c] rounded-2xl p-5 shadow-xl border ${rows.some(r => r.is_winner) ? 'border-emerald-500/60 ring-1 ring-emerald-500/30' : 'border-slate-800'}`}>
    <div className="flex items-center gap-2.5 border-b border-slate-800/80 pb-3 mb-3">
      <span className={`w-3 h-3 rounded-full ${tone}`}></span>
      <h2 className="text-sm font-bold uppercase tracking-wider text-white">{title}</h2>
    </div>
    <div className="overflow-x-auto" role="region" aria-label={`${title} table; scroll horizontally for all columns`} tabIndex={0}>
      <table className="w-full min-w-[850px] text-xs mono">
        <thead>
          <tr className="text-slate-500 text-left">
            {!paired && <><th>Spot level</th><th>Eligible</th></>}<th className="py-1 pr-2">Strike</th><th className="pr-2">Open</th><th className="pr-2">LTP</th>
            <th className="pr-2">Avg</th><th className="pr-3">{paired ? 'Condition 1' : 'Open vs Avg'}</th><th className="pr-3">{paired ? 'Condition 2' : 'LTP vs Avg'}</th>
            {paired && <><th className="pr-3">Above open</th><th className="pr-3">Crossed</th><th className="pr-3">Quote time (IST)</th></>}
            <th className="pr-3">Ticks</th><th className="pr-3">Opposite ticks</th><th>Status</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i} className={`border-t border-slate-800/60 ${r.enabled ? 'text-slate-200' : 'text-slate-600'}`}>
              {!paired && <><td>{r.trigger_level ?? '--'}</td><td><Flag ok={r.level_eligible} /></td></>}
              <td className="py-1.5 pr-2 font-bold">{r.strike ?? '--'}{r.offset_points >= 0 ? ' (+' : ' ('}{r.offset_points}){paired && <span className="block font-normal text-slate-400">{r.symbol ?? 'Unresolved'}</span>}</td>
              <td className="pr-2">{r.open?.toFixed(2) ?? '--'}</td>
              <td className="pr-2">{r.ltp?.toFixed(2) ?? '--'}</td>
              <td className="pr-2">{r.average?.toFixed(2) ?? '--'}</td>
              <td className="pr-2"><Flag ok={r.cond1_open_vs_avg} /></td>
              <td className="pr-2"><Flag ok={r.cond2_ltp_vs_avg} /></td>
              {paired && <><td className="pr-3">{r.candidate_above_open == null ? '--' : <Flag ok={r.candidate_above_open} />}</td><td className="pr-3">{r.crossed_average == null ? '--' : <Flag ok={r.crossed_average} />}</td><td className="whitespace-nowrap pr-3" title={r.observed_at ?? undefined}>{r.quote_fresh ? quoteTime(r.observed_at) : 'Waiting'}</td></>}
              <td className="pr-2">{r.confirmations}/{r.required_confirmations}</td>
              <td className="pr-2">{r.dual_confirmations}/{r.required_confirmations}{r.dual_confirmed ? ' ✓' : ''}</td>
              <td className="max-w-[200px] py-2" title={r.execution_status ?? r.status}><span className="inline-flex items-center gap-1">{r.is_winner && <Award className="w-3.5 h-3.5 text-emerald-300" />}{shortStatus(r.execution_status ?? r.status)}</span></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  </div>
);

export const ConditionMatrix: React.FC<Props> = ({ pool, message, windowStart, windowEnd }) => {
  if (!pool) {
    const windowText = windowStart && windowEnd ? ` Active window: ${windowStart}–${windowEnd}.` : '';
    return (
      <div className="bg-[#0c111c] border border-slate-800 rounded-2xl p-6 text-sm text-slate-400">
        Strike pool is built when the window reference is available.{windowText}{message ? ` Status: ${message}` : ''}
      </div>
    );
  }
  return (
    <div className="space-y-3">
      <div className="text-xs text-slate-400 mono">
        Window reference {pool.window_reference ?? '--'} | Spot {pool.spot_ltp ?? '--'} | Direction {pool.direction} | Trades {pool.trades_today}{pool.window_start && pool.window_end ? ` | Window ${pool.window_start}–${pool.window_end}` : ''} | Guard {pool.guard_state}{pool.strategy_version === 'paired_v1' && ` | Expiry ${pool.expiry?.slice(0, 10) ?? 'Unavailable'}`}{pool.strategy_version !== 'paired_v1' && ` | Aborted sides ${pool.aborted_sides?.join(", ") || "none"}`}
      </div>
      <div className="text-xs text-slate-400">
        {pool.strategy_version === 'paired_v1' ? 'Candidate: condition 1 is Open < Avg; condition 2 is LTP > Open and LTP ≥ Avg. Opposite: condition 1 is LTP < Open; condition 2 is LTP < Avg. A selected signal is not necessarily a filled order.' : <>Matrix: the direction-aligned option must be Open &gt; Avg and LTP &gt; Avg; an opposite-side option must be Open &lt; Avg and LTP &lt; Avg.
        Both legs require consecutive confirming ticks.</>}
      </div>
      <div className="grid grid-cols-1 gap-5">
        <Side paired={pool.strategy_version === 'paired_v1'} title="CALL (CE) strike pool" rows={pool.ce} tone="bg-emerald-400" />
        <Side paired={pool.strategy_version === 'paired_v1'} title="PUT (PE) strike pool" rows={pool.pe} tone="bg-rose-400" />
      </div>
    </div>
  );
};
