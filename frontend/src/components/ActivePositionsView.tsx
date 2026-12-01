import React from 'react';
import type { ActivePosition } from '../types';

interface Props {
  positions: ActivePosition[];
}

export const ActivePositionsView: React.FC<Props> = ({ positions }) => (
  <section className="rounded-xl border border-slate-800 bg-[#0c111c] p-4 shadow-md">
    <div className="mb-3 flex items-center justify-between">
      <h2 className="text-xs font-bold uppercase tracking-wider text-slate-300">Open Positions</h2>
      <span className="rounded-md border border-slate-700 px-2 py-1 text-[11px] text-slate-400">
        {positions.length} active
      </span>
    </div>
    {positions.length === 0 ? (
      <p className="py-5 text-center text-xs text-slate-500">No reconciled open positions.</p>
    ) : (
      <div className="overflow-x-auto">
        <table className="w-full min-w-[760px] text-left text-xs">
          <thead className="text-[10px] uppercase tracking-wider text-slate-500">
            <tr>
              <th className="py-2 pr-3">Contract</th>
              <th className="py-2 pr-3 text-right">Qty</th>
              <th className="py-2 pr-3 text-right">Original / Residual</th>
              <th className="py-2 pr-3 text-right">Protective SL</th>
              <th className="py-2 pr-3 text-right">Entry</th>
              <th className="py-2 pr-3 text-right">LTP</th>
              <th className="py-2 pr-3 text-right">Stop loss</th>
              <th className="py-2 pr-3 text-right">Target</th>
              <th className="py-2 text-right">Unrealized P&amp;L</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800">
            {positions.map((position) => (
              <tr key={position.id ?? position.symbol}>
                <td className="py-3 pr-3 font-semibold text-slate-200">{position.symbol}</td>
                <td className="py-3 pr-3 text-right font-mono text-slate-300">{position.quantity}</td>
                <td className="py-3 pr-3 text-right font-mono text-slate-300">{position.original_quantity ?? position.quantity} / {position.residual_quantity ?? position.quantity}</td>
                <td className="py-3 pr-3 text-right font-mono text-slate-300">{position.protective_stop_loss_status ?? 'UNKNOWN'}</td>
                <td className="py-3 pr-3 text-right font-mono text-slate-300">{position.entry_price.toFixed(2)}</td>
                <td className="py-3 pr-3 text-right font-mono text-slate-300">{(position.ltp ?? position.entry_price).toFixed(2)}</td>
                <td className="py-3 pr-3 text-right font-mono text-rose-300">{position.current_sl.toFixed(2)}</td>
                <td className="py-3 pr-3 text-right font-mono text-slate-300">{position.target.toFixed(2)}</td>
                <td className={`py-3 text-right font-mono font-semibold ${position.unrealized_pnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                  {position.unrealized_pnl >= 0 ? '+' : ''}₹{position.unrealized_pnl.toFixed(2)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    )}
  </section>
);
