import { apiFetch } from '../lib/api';
import React, { useEffect, useState } from 'react';
import { FileText, Trash2, Wallet } from 'lucide-react';
import type { OrderItem, ClosedPosition, ActivePosition } from '../types';

export const OrdersView: React.FC = () => {
  const [orders, setOrders] = useState<OrderItem[]>([]);
  const [closed, setClosed] = useState<ClosedPosition[]>([]);
  const [interrupted, setInterrupted] = useState<ClosedPosition[]>([]);
  const [active, setActive] = useState<ActivePosition[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);

  const fetchSeqRef = React.useRef(0);

  const fetchData = async (activeCheck = () => true) => {
    const seq = ++fetchSeqRef.current;
    try {
      const [ordRes, posRes] = await Promise.all([
        apiFetch('/api/orders/list'),
        apiFetch('/api/orders/positions')
      ]);
      if (!ordRes.ok || !posRes.ok) throw new Error(`Refresh failed (${!ordRes.ok ? ordRes.status : posRes.status})`);
      const [orderData, posData] = await Promise.all([ordRes.json(), posRes.json()]);
      if (!activeCheck() || seq !== fetchSeqRef.current) return;
      setOrders(orderData);
      setClosed(posData.closed || []);
      setInterrupted(posData.interrupted || []);
      setActive(posData.active || []);
      setLoadError(null);
    } catch (e) {
      if (activeCheck() && seq === fetchSeqRef.current) {
        setLoadError(e instanceof Error ? e.message : 'Unable to refresh orders and positions');
      }
    }
  };

  useEffect(() => {
    let mounted = true;
    fetchData(() => mounted);
    const timer = setInterval(() => fetchData(() => mounted), 3000);
    return () => { mounted = false; clearInterval(timer); };
  }, []);

  const handleOrderAction = async (kind: 'pdf' | 'pdf_delete' | 'delete_15d' | 'delete_all') => {
    if (kind === 'pdf_delete' && !window.confirm('Download PDF backup and delete all closed orders, trades, and journal logs?')) return;
    if (kind === 'delete_15d' && !window.confirm('Delete order & trade logs older than 15 days?')) return;
    if (kind === 'delete_all' && !window.confirm('Delete ALL closed order & trade logs? (Active/open positions are protected.)')) return;
    setBusyAction(kind);
    setActionMsg(null);
    try {
      if (kind === 'pdf' || kind === 'pdf_delete') {
        const res = await apiFetch('/api/reports/export-pdf');
        if (!res.ok) {
          setActionMsg({ kind: 'err', text: `PDF backup failed (${res.status})` });
          return;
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
      }
      if (kind !== 'pdf') {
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
        await fetchData();
        setActionMsg({
          kind: 'ok',
          text: kind === 'pdf_delete'
            ? 'PDF backup downloaded and order/trade history cleared.'
            : mode === 'older_than_15_days'
              ? 'Removed order & trade history older than 15 days.'
              : 'All closed order & trade logs cleared.',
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
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 mb-4">
          <div>
            <h2 className="text-sm font-bold uppercase tracking-wider text-white flex items-center gap-2">
              <FileText className="w-4 h-4 text-blue-400" /> Orders Ledger
            </h2>
            <p className="text-[11px] text-slate-500 mt-0.5">Keeps last 15 days automatically. Export PDF backup or clear closed logs.</p>
            {actionMsg && (
              <p className={`text-xs mt-1 font-medium ${actionMsg.kind === 'ok' ? 'text-emerald-400' : 'text-rose-400'}`}>
                {actionMsg.text}
              </p>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={busyAction !== null}
              onClick={() => handleOrderAction('pdf')}
              className="px-3 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-500 disabled:opacity-50 text-white font-bold text-xs flex items-center gap-1.5 transition"
            >
              <FileText className="w-3.5 h-3.5" /> Backup PDF
            </button>
            <button
              type="button"
              disabled={busyAction !== null}
              onClick={() => handleOrderAction('pdf_delete')}
              className="px-3 py-1.5 rounded-lg bg-amber-600 hover:bg-amber-500 disabled:opacity-50 text-white font-bold text-xs flex items-center gap-1.5 transition"
            >
              <FileText className="w-3.5 h-3.5" /> PDF &amp; Delete
            </button>
            <button
              type="button"
              disabled={busyAction !== null}
              onClick={() => handleOrderAction('delete_15d')}
              className="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-rose-900/60 disabled:opacity-50 text-rose-300 border border-rose-500/30 font-bold text-xs flex items-center gap-1.5 transition"
            >
              <Trash2 className="w-3.5 h-3.5" /> Delete &gt;15d
            </button>
            <button
              type="button"
              disabled={busyAction !== null}
              onClick={() => handleOrderAction('delete_all')}
              className="px-3 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-500 disabled:opacity-50 text-white font-bold text-xs flex items-center gap-1.5 transition"
            >
              <Trash2 className="w-3.5 h-3.5" /> Delete All
            </button>
          </div>
        </div>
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
