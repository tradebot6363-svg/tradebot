import { apiFetch } from '../lib/api';
import React, { useEffect, useState } from 'react';
import { SlidersHorizontal, Unlock, CheckCircle2, Clock, Globe } from 'lucide-react';
import { StrikePoolPanel } from './StrikePoolPanel';

export const ParametersView: React.FC<{ onSaved?: () => void }> = ({ onSaved }) => {
  const [exchange, setExchange] = useState('NFO');
  const [underlying, setUnderlying] = useState('NIFTY');
  const [strikeRule, setStrikeRule] = useState('ATM');
  const [strikeStep, setStrikeStep] = useState<number | ''>(50);
  const [ceAvg, setCeAvg] = useState<number | ''>(100);
  const [peAvg, setPeAvg] = useState<number | ''>(95);
  const [lots, setLots] = useState<number | ''>(1);
  const [sl, setSl] = useState<number | ''>(20);
  const [target, setTarget] = useState<number | ''>(40);
  const [windowStart, setWindowStart] = useState('09:15');
  const [windowEnd, setWindowEnd] = useState('09:20');
  const [version, setVersion] = useState(1);
  const [poolRefreshKey, setPoolRefreshKey] = useState(0);
  const [statusMsg, setStatusMsg] = useState('');
  const [loadError, setLoadError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const quickUnderlyings = [
    { label: 'NIFTY', step: 50 },
    { label: 'BANKNIFTY', step: 100 },
    { label: 'FINNIFTY', step: 50 },
    { label: 'MIDCPNIFTY', step: 25 },
    { label: 'SENSEX', step: 100 }
  ];

  const fetchParams = async (activeCheck = () => true) => {
    try {
      const res = await apiFetch('/api/settings/current');
      if (!res.ok) {
        if (activeCheck()) setLoadError(`Unable to load saved parameters (${res.status}).`);
        return;
      }
      const d = await res.json();
      if (!activeCheck()) return;
      const s = d.settings;
      setCeAvg(s.reference_ce_avg);
      setPeAvg(s.reference_pe_avg);
      setLots(s.lots);
      setSl(s.stop_loss_points);
      setTarget(s.target_points);
      setVersion(s.version || 1);
      if (s.exchange) setExchange(s.exchange);
      if (s.underlying) setUnderlying(s.underlying);
      if (s.strike_rule) setStrikeRule(s.strike_rule);
      if (s.strike_step) setStrikeStep(s.strike_step);
      if (s.trigger_window_start) setWindowStart(s.trigger_window_start);
      if (s.trigger_window_end) setWindowEnd(s.trigger_window_end);
      setLoadError(null);
    } catch (e) {
      if (activeCheck()) setLoadError(e instanceof Error ? e.message : 'Unable to load saved parameters.');
    }
  };

  useEffect(() => {
    let active = true;
    fetchParams(() => active);
    return () => { active = false; };
  }, []);

  const handleSelectUnderlying = (name: string, step: number) => {
    setUnderlying(name);
    setStrikeStep(step);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (isSubmitting) return;
    if (
      ceAvg === '' || ceAvg <= 0 ||
      peAvg === '' || peAvg <= 0 ||
      lots === '' || lots < 1 || lots > 50 ||
      sl === '' || sl <= 0 ||
      target === '' || target <= 0 ||
      strikeStep === '' || strikeStep < 1
    ) {
      alert('Please enter valid positive numbers (Lots must be between 1 and 50).');
      return;
    }
    setStatusMsg('');
    setIsSubmitting(true);
    const payload = {
      reference_ce_avg: ceAvg,
      reference_pe_avg: peAvg,
      lots,
      stop_loss_points: sl,
      target_points: target,
      exchange,
      underlying,
      strike_rule: strikeRule,
      strike_step: strikeStep,
      trigger_window_start: windowStart,
      trigger_window_end: windowEnd,
      summary: `Updated to ${underlying} (${exchange}) with window ${windowStart}-${windowEnd}`
    };

    try {
      const res = await apiFetch(`/api/settings/update`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok) {
        setStatusMsg(data.message);
        setVersion(data.version);
        await fetchParams();
        setPoolRefreshKey((k) => k + 1);
        onSaved?.();
      } else {
        const msg = typeof data.detail === 'string'
          ? data.detail
          : Array.isArray(data.detail)
            ? data.detail.map((d: any) => d?.msg || JSON.stringify(d)).join('; ')
            : `Failed to update settings (${res.status})`;
        alert(msg);
      }
    } catch (err: any) {
      alert('Error updating parameters: ' + err.message);
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div className="bg-[#0c111c] border border-slate-800 rounded-2xl p-6 max-w-4xl mx-auto shadow-2xl">
      <div className="parameters-header flex items-center justify-between border-b border-slate-800 pb-4 mb-6">
        <div>
          <h2 className="text-base font-extrabold text-white flex items-center gap-2">
            <SlidersHorizontal className="w-5 h-5 text-blue-400" /> Strategy &amp; Daily Parameters
          </h2>
          <p className="text-xs text-slate-400 mt-1">Configure market, target stock/index, custom trading hours, and condition thresholds.</p>
        </div>
        <div className="text-right">
          <span className="text-xs font-bold px-3 py-1 rounded bg-emerald-500/10 text-emerald-400 border border-emerald-500/20 flex items-center gap-1.5 mono">
            <Unlock className="w-3.5 h-3.5" /> SETTINGS ACTIVE (SAFETY CHECKS APPLY)
          </span>
          <div className="text-[11px] text-slate-500 mt-1">Current Active: Version {version}</div>
        </div>
      </div>

      {loadError && (
        <div role="alert" className="mb-4 p-3 rounded-lg bg-rose-500/10 border border-rose-500/30 text-rose-400 text-xs font-semibold">
          {loadError}
        </div>
      )}
      {statusMsg ? (
        <div className="mb-4 p-3 rounded-lg bg-emerald-500/15 border border-emerald-500/30 text-emerald-400 text-xs font-semibold flex items-center gap-2">
          <CheckCircle2 className="w-4 h-4" /> {statusMsg}
        </div>
      ) : null}

      <form onSubmit={handleSubmit} className="space-y-6">
        {/* Section 1: Market & Stock Selection */}
        <div className="parameter-section p-4 rounded-xl bg-[#080d17] border border-slate-800">
          <div className="flex items-center gap-2 text-xs font-bold text-blue-400 uppercase tracking-wider mb-3">
            <Globe className="w-4 h-4" /> Market &amp; Instrument Selection
          </div>
          <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
            <div>
              <label className="text-xs font-semibold text-slate-300 block mb-1.5">Exchange / Segment</label>
              <select
                value={exchange}
                onChange={(e) => setExchange(e.target.value)}
                className="w-full bg-[#070a0f] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white mono focus:border-blue-500 focus:outline-none"
              >
                <option value="NFO">NFO (NSE Derivatives / Options)</option>
                <option value="NSE">NSE (Cash / Equity)</option>
                <option value="BSE">BSE (Equity / Derivatives)</option>
                <option value="MCX">MCX (Commodities)</option>
              </select>
            </div>

            <div>
              <label className="text-xs font-semibold text-slate-300 block mb-1.5">Underlying Stock / Index</label>
              <input
                type="text"
                value={underlying}
                onChange={(e) => setUnderlying(e.target.value.toUpperCase())}
                required
                placeholder="e.g. NIFTY, BANKNIFTY, RELIANCE"
                className="w-full bg-[#070a0f] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white mono uppercase focus:border-blue-500 focus:outline-none"
              />
            </div>

            <div>
              <label className="text-xs font-semibold text-slate-300 block mb-1.5">Strike Selection Rule</label>
              <select
                value={strikeRule}
                onChange={(e) => setStrikeRule(e.target.value)}
                className="w-full bg-[#070a0f] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white mono focus:border-blue-500 focus:outline-none"
              >
                <option value="ATM">ATM (At The Money)</option>
                <option value="ATM+1">ATM+1 (One Strike Out)</option>
                <option value="ATM-1">ATM-1 (One Strike In)</option>
              </select>
            </div>

            <div>
              <label className="text-xs font-semibold text-slate-300 block mb-1.5">Strike Step (Pts)</label>
              <input
                type="number"
                min="1"
                step="1"
                value={strikeStep}
                onChange={(e) => setStrikeStep(parseInt(e.target.value) || 50)}
                required
                className="w-full bg-[#070a0f] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white mono focus:border-blue-500 focus:outline-none"
              />
            </div>
          </div>

          <div className="flex items-center gap-2 mt-3 pt-3 border-t border-slate-800/60">
            <span className="text-[11px] text-slate-400 font-medium">Quick Presets:</span>
            <div className="flex flex-wrap gap-1.5">
              {quickUnderlyings.map((u) => (
                <button
                  key={u.label}
                  type="button"
                  onClick={() => handleSelectUnderlying(u.label, u.step)}
                  className={`text-[11px] px-2.5 py-1 rounded border transition ${
                    underlying === u.label
                      ? 'bg-blue-600/30 text-blue-300 border-blue-500/50 font-bold preset-btn-active'
                      : 'bg-slate-800/50 text-slate-400 border-slate-700/60 hover:text-white hover:bg-slate-800 preset-btn-inactive'
                  }`}
                >
                  {u.label} ({u.step}pt)
                </button>
              ))}
            </div>
          </div>
        </div>

        {/* Section 2: Dynamic Trading Trigger Window */}
        <div className="parameter-section p-4 rounded-xl bg-[#080d17] border border-slate-800">
          <div className="flex items-center gap-2 text-xs font-bold text-amber-400 uppercase tracking-wider mb-3">
            <Clock className="w-4 h-4" /> Dynamic Trading Hours &amp; Trigger Window
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div>
              <label className="text-xs font-semibold text-slate-300 block mb-1.5">Window Start Time (IST)</label>
              <input
                type="time"
                value={windowStart}
                onChange={(e) => setWindowStart(e.target.value)}
                required
                className="w-full bg-[#070a0f] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white mono focus:border-blue-500 focus:outline-none"
              />
              <span className="text-[11px] text-slate-500 mt-1 block">One active window at a time (max 1 trade per window). Replacing the window sets a fresh trade slot.</span>
            </div>

            <div>
              <label className="text-xs font-semibold text-slate-300 block mb-1.5">Window End Time (IST)</label>
              <input
                type="time"
                value={windowEnd}
                onChange={(e) => setWindowEnd(e.target.value)}
                required
                className="w-full bg-[#070a0f] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white mono focus:border-blue-500 focus:outline-none"
              />
              <span className="text-[11px] text-slate-500 mt-1 block">At the end time, pending entries are cancelled and open positions are submitted for exit. An exit is not guaranteed to fill immediately.</span>
            </div>
          </div>
        </div>

        {/* Section 3: Reference Levels */}
        <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
          <div>
            <label className="text-xs font-semibold text-slate-300 block mb-1.5">CE Reference Average</label>
            <input
              type="number"
              min="0.01"
              step="any"
              value={ceAvg}
              onChange={(e) => setCeAvg(e.target.value === '' ? '' : parseFloat(e.target.value))}
              required
              className="w-full bg-[#070a0f] border border-slate-700 rounded-lg px-3.5 py-2 text-sm text-white mono focus:border-blue-500 focus:outline-none"
            />
            <span className="text-[11px] text-slate-500 mt-1 block">Saved default. Each enabled CE/PE pair requires its own matching explicit average below.</span>
          </div>

          <div>
            <label className="text-xs font-semibold text-slate-300 block mb-1.5">PE Reference Average</label>
            <input
              type="number"
              min="0.01"
              step="any"
              value={peAvg}
              onChange={(e) => setPeAvg(e.target.value === '' ? '' : parseFloat(e.target.value))}
              required
              className="w-full bg-[#070a0f] border border-slate-700 rounded-lg px-3.5 py-2 text-sm text-white mono focus:border-blue-500 focus:outline-none"
            />
            <span className="text-[11px] text-slate-500 mt-1 block">Saved default. Enter the same positive average for both sides of each enabled pair.</span>
          </div>
        </div>

        {/* Section 4: Lots & Risk */}
        <div className="grid grid-cols-1 md:grid-cols-3 gap-5 pt-2 border-t border-slate-800/80">
          <div>
            <label className="text-xs font-semibold text-slate-300 block mb-1.5">Lots to Trade</label>
            <input
              type="number"
              min="1"
              max="50"
              value={lots}
              onChange={(e) => setLots(e.target.value === '' ? '' : parseInt(e.target.value, 10))}
              required
              className="w-full bg-[#070a0f] border border-slate-700 rounded-lg px-3.5 py-2 text-sm text-white mono focus:border-blue-500 focus:outline-none"
            />
            <span className="text-[11px] text-slate-500 mt-1 block">Position sizing quantity (1–50 lots; NIFTY live exchange freeze limit is 27 lots/order)</span>
          </div>

          <div>
            <label className="text-xs font-semibold text-slate-300 block mb-1.5">Stop Loss (Points)</label>
            <input
              type="number"
              min="1"
              step="1"
              value={sl}
              onChange={(e) => setSl(e.target.value === '' ? '' : parseFloat(e.target.value))}
              required
              className="w-full bg-[#070a0f] border border-slate-700 rounded-lg px-3.5 py-2 text-sm text-white mono focus:border-blue-500 focus:outline-none"
            />
            <span className="text-[11px] text-slate-500 mt-1 block">Initial exchange SL placement</span>
          </div>

          <div>
            <label className="text-xs font-semibold text-slate-300 block mb-1.5">Target (Points)</label>
            <input
              type="number"
              min="1"
              step="1"
              value={target}
              onChange={(e) => setTarget(e.target.value === '' ? '' : parseFloat(e.target.value))}
              required
              className="w-full bg-[#070a0f] border border-slate-700 rounded-lg px-3.5 py-2 text-sm text-white mono focus:border-blue-500 focus:outline-none"
            />
            <span className="text-[11px] text-slate-500 mt-1 block">Profit objective</span>
          </div>
        </div>

        <div className="parameters-actions flex items-center justify-between pt-4 border-t border-slate-800">
          <div className="text-xs text-slate-400">
            Changes take effect immediately on active strategy and database versioning.
          </div>

          <button
            type="submit"
            disabled={isSubmitting}
            className="px-6 py-2.5 rounded-lg bg-blue-600 hover:bg-blue-500 disabled:opacity-50 text-white font-bold text-xs shadow-lg shadow-blue-500/20 transition active:scale-95 cursor-pointer"
          >
            {isSubmitting ? 'Saving…' : 'Save & Activate Strategy Settings'}
          </button>
        </div>
      </form>

      <StrikePoolPanel
        refreshKey={poolRefreshKey}
        onSaved={() => {
          fetchParams();
          onSaved?.();
        }}
      />
    </div>
  );
};
