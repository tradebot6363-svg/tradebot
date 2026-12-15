import { apiFetch } from '../lib/api';
import React, { useEffect, useState } from 'react';
import { FileText, Wallet } from 'lucide-react';
import type { OrderItem, ClosedPosition, ActivePosition } from '../types';

export const OrdersView: React.FC = () => {
  const [orders, setOrders] = useState<OrderItem[]>([]);
  const [closed, setClosed] = useState<ClosedPosition[]>([]);
  const [interrupted, setInterrupted] = useState<ClosedPosition[]>([]);
  const [active, setActive] = useState<ActivePosition[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    let activeEffect = true;
    const fetchData = async () => {
      try {
        const [ordRes, posRes] = await Promise.all([
          apiFetch('/api/orders/list'),
          apiFetch('/api/orders/positions')
        ]);
        if (!ordRes.ok || !posRes.ok) throw new Error(`Refresh failed (${!ordRes.ok ? ordRes.status : posRes.status})`);
        const [orderData, posData] = await Promise.all([ordRes.json(), posRes.json()]);
        if (activeEffect) {
          setOrders(orderData);
          setClosed(posData.closed || []);
          setInterrupted(posData.interrupted || []);
          setActive(posData.active || []);
          setLoadError(null);
        }
      } catch (e) {
        if (activeEffect) setLoadError(e instanceof Error ? e.message : 'Unable to refresh orders and positions');
      }
    };
    fetchData();
    const timer = setInterval(fetchData, 3000);
    return () => { activeEffect = false; clearInterval(timer); };
  }, []);

  return (
    <div className="space-y-6">
      {loadError && <div role="alert" className="rounded-lg border border-rose-800 bg-rose-950/50 px-4 py-2 text-sm text-rose-200">{loadError}. Displayed values may be out of date.</div>}
      <div className="bg-[#0c111c] border border-slate-800 rounded-2xl p-5 shadow-xl">
        <h2 className="text-sm font-bold uppercase tracking-wider text-white mb-4">Active Positions</h2>
        {active.length === 0 ? <p className="text-sm text-slate-500">No active position reported by the engine.</p> : active.map((p) => (
          <div key={`${p.symbol}-${p.entry_time}`} className="grid grid-cols-2 md:grid-cols-5 gap-3 rounded-xl border border-slate-700 bg-slate-950/50 p-4 text-sm">
            <div><div className="text-xs text-slate-500">Contract</div><div className="font-bold text-white">{p.symbol}</div></div>
            <div><div className="text-xs text-slate-500">Quantity</div><div className="font-semibold text-white">{p.quantity}</div></div>
            <div><div className="text-xs text-slate-500">Original / Residual</div><div className="font-semibold text-white">{p.original_quantity ?? p.quantity} / {p.residual_quantity ?? p.quantity}</div></div>
            <div><div className="text-xs text-slate-500">Entry / LTP</div><div className="font-semibold text-white">₹{p.entry_price.toFixed(2)} / ₹{(p.ltp ?? p.entry_price).toFixed(2)}</div></div>
            <div><div className="text-xs text-slate-500">Stop / Target</div><div className="font-semibold text-white">₹{p.current_sl.toFixed(2)} / ₹{p.target.toFixed(2)}</div></div>
            <div><div className="text-xs text-slate-500">Unrealized P&amp;L</div><div className={`font-bold ${p.unrealized_pnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>₹{p.unrealized_pnl.toFixed(2)}</div></div>
          </div>
        ))}
      </div>
      
      {/* Orders Ledger */}
      <div className="bg-[#0c111c] border border-slate-800 rounded-2xl p-5 shadow-xl">
        <h2 className="text-sm font-bold uppercase tracking-wider text-white mb-4 flex items-center gap-2">
          <FileText className="w-4 h-4 text-blue-400" /> Orders Ledger
        </h2>
        <div className="orders-table overflow-x-auto">
          <table className="w-full min-w-[900px] text-left text-xs">
            <thead className="bg-slate-900/80 text-slate-400 uppercase text-[10px] font-bold tracking-wider border-b border-slate-800">
              <tr>
                <th className="p-3">Time (IST)</th>
                <th className="p-3">Order ID</th>
                <th className="p-3">Purpose</th>
                <th className="p-3">Symbol</th>
                <th className="p-3">Side</th>
                <th className="p-3">Type</th>
                <th className="p-3">Qty</th>
                <th className="p-3">Price</th>
                <th className="p-3">Trigger</th>
                <th className="p-3">Status</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/60 font-mono">
              {orders.length === 0 && <tr><td colSpan={10} className="p-4 text-slate-500">No orders to display.</td></tr>}
              {orders.map((o) => (
                <tr key={o.order_id} className="hover:bg-slate-900/50 transition">
                  <td className="p-3 text-slate-400">{o.time}</td>
                  <td className="p-3 text-slate-300 font-bold">{o.order_id}</td>
                  <td className="p-3">
                    <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-slate-800 text-slate-300 border border-slate-700">
                      {o.purpose}
                    </span>
                  </td>
                  <td className="p-3 text-white font-bold">{o.symbol}</td>
                  <td className={`p-3 font-bold ${o.side === 'BUY' ? 'text-emerald-400' : 'text-rose-400'}`}>
                    {o.side}
                  </td>
                  <td className="p-3 text-slate-400">{o.type}</td>
                  <td className="p-3 text-white">{o.qty}</td>
                  <td className="p-3 text-slate-300">{o.price ? `₹${o.price.toFixed(2)}` : '--'}</td>
                  <td className="p-3 text-slate-400">{o.trigger_price ? `₹${o.trigger_price.toFixed(2)}` : '--'}</td>
                  <td className="p-3">
                    <span className={`px-2 py-0.5 rounded text-[10px] font-bold ${
                      o.status === 'FILLED' ? 'bg-emerald-500/20 text-emerald-400 border border-emerald-500/30' : 'bg-amber-500/20 text-amber-400 border border-amber-500/30'
                    }`}>
                      {o.status}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      {interrupted.length > 0 && (
        <div className="bg-[#0c111c] border border-amber-800/60 rounded-2xl p-5 shadow-xl">
          <h2 className="text-sm font-bold uppercase tracking-wider text-amber-300 mb-2">Interrupted Paper Simulations</h2>
          <p className="text-xs text-slate-400 mb-4">Exit and final P&amp;L are unknown. These simulations are excluded from performance reports.</p>
          <div className="space-y-2">
            {interrupted.map(p => (
              <div key={p.id} className="rounded-lg border border-slate-700 p-3 text-xs text-slate-300">
                {p.date} · {p.symbol} · Qty {p.quantity} · Entry ₹{p.entry_price.toFixed(2)} · {p.exit_reason || 'Interrupted'}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Closed Positions */}
      <div className="bg-[#0c111c] border border-slate-800 rounded-2xl p-5 shadow-xl">
        <h2 className="text-sm font-bold uppercase tracking-wider text-white mb-4 flex items-center gap-2">
          <Wallet className="w-4 h-4 text-emerald-400" /> Closed Positions & Realized P&L
        </h2>
        <div className="orders-table overflow-x-auto">
          <table className="w-full min-w-[850px] text-left text-xs">
            <thead className="bg-slate-900/80 text-slate-400 uppercase text-[10px] font-bold tracking-wider border-b border-slate-800">
              <tr>
                <th className="p-3">Date</th>
                <th className="p-3">Symbol</th>
                <th className="p-3">Qty</th>
                <th className="p-3">Entry</th>
                <th className="p-3">Exit</th>
                <th className="p-3">Exit Reason</th>
                <th className="p-3">Gross P&L</th>
                <th className="p-3">Charges (STT/Bkr)</th>
                <th className="p-3">Net P&L</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/60 font-mono">
              {closed.length === 0 && <tr><td colSpan={9} className="p-4 text-slate-500">No closed positions to display.</td></tr>}
              {closed.map((p, idx) => (
                <tr key={idx} className="hover:bg-slate-900/50 transition">
                  <td className="p-3 text-slate-400">{p.date}</td>
                  <td className="p-3 text-white font-bold">{p.symbol}</td>
                  <td className="p-3">{p.quantity}</td>
                  <td className="p-3 text-slate-300">₹{p.entry_price.toFixed(2)}</td>
                  <td className="p-3 text-slate-300">₹{p.exit_price.toFixed(2)}</td>
                  <td className="p-3">
                    <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-slate-800 text-slate-300 border border-slate-700">
                      {p.exit_reason}
                    </span>
                  </td>
                  <td className={`p-3 font-bold ${p.gross_pnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                    ₹{p.gross_pnl.toFixed(2)}
                  </td>
                  <td className="p-3 text-slate-400">₹{p.charges.toFixed(2)}</td>
                  <td className={`p-3 font-extrabold ${p.net_pnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                    ₹{p.net_pnl.toFixed(2)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

    </div>
  );
};
