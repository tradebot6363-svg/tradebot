import { apiFetch } from '../lib/api';
import React, { useEffect, useMemo, useState } from 'react';
import { Crosshair, Minus, Plus, Save, Trash2, RefreshCw } from 'lucide-react';

interface Slot {
  offset_points: number;
  average: number | null;
  enabled: boolean;
  strike?: number | null;
  symbol?: string | null;
  resolved?: boolean;
}
interface Pool {
  strategy_version?: "legacy" | "paired_v1";
  ce: Slot[];
  pe: Slot[];
  ce_default_average: number;
  pe_default_average: number;
  direction_deadband_points: number;
  confirm_ticks: number;
  strike_step: number;
}
type SideKey = 'ce' | 'pe';
const MAX_SLOTS_PER_SIDE = 20;
const makeSlot = (side: SideKey, index: number, step: number): Slot => ({ offset_points: (side === 'ce' ? 1 : -1) * step * (index + 1), average: null, enabled: true });

export const StrikePoolPanel: React.FC<{ refreshKey?: number; onSaved?: () => void }> = ({ refreshKey = 0, onSaved }) => {
  const [pool, setPool] = useState<Pool | null>(null);
  const [saving, setSaving] = useState(false);
  const [loading, setLoading] = useState(true);
  const [spotOpen, setSpotOpen] = useState<number | null>(null);
  const [liveSpot, setLiveSpot] = useState<number | null>(null);
  const [manualOverride, setManualOverride] = useState(false);
  const [refSource, setRefSource] = useState<'window_reference' | 'manual' | 'auto_waiting'>('auto_waiting');
  const [msg, setMsg] = useState('');
  const [errors, setErrors] = useState<string[]>([]);

  const syncSeqRef = React.useRef(0);
  const manualOverrideRef = React.useRef(false);

  const syncFromMarket = async (activeCheck = () => true) => {
    const seq = ++syncSeqRef.current;
    const status = await apiFetch('/api/monitor/status').then(r => r.ok ? r.json() : null).catch(() => null);
    if (!activeCheck() || !status || seq !== syncSeqRef.current || manualOverrideRef.current) return;
    const live = Number(status.spot_price) > 0 ? Number(status.spot_price) : (Number(status.spot_open) > 0 ? Number(status.spot_open) : null);
    setLiveSpot(live);
    if (Number(status.window_reference) > 0) {
      setSpotOpen(Number(status.window_reference));
      setRefSource('window_reference');
    } else {
      setSpotOpen(null);
      setRefSource('auto_waiting');
    }
  };

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const res = await apiFetch('/api/strikes');
        const d = await res.json();
        if (!res.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Unable to load strike pool');
        if (active) setPool(d.pool);
        await syncFromMarket(() => active);
      } catch (e) { if (active) setErrors([(e as Error).message]); }
      finally { if (active) setLoading(false); }
    })();
    return () => { active = false; };
  }, [refreshKey]);

  useEffect(() => {
    if (manualOverride) return;
    let active = true;
    const timer = setInterval(() => {
      syncFromMarket(() => active);
    }, 3000);
    return () => { active = false; clearInterval(timer); };
  }, [manualOverride]);

  const step = Math.max(1, pool?.strike_step || 50);
  const previewBase = spotOpen !== null && Number.isFinite(spotOpen) && spotOpen > 0 ? spotOpen : liveSpot;
  const strikeOf = (offset: number) =>
    previewBase !== null && Number.isFinite(previewBase) && previewBase > 0
      ? String(Math.round((previewBase + offset) / step) * step)
      : '--';
  const patch = (side: SideKey, i: number, p: Partial<Slot>) => {
    setPool(prev => prev ? ({ ...prev, [side]: prev[side].map((s, idx) => idx === i ? { ...s, ...p } : s) }) : prev);
    setMsg(''); setErrors([]);
  };
  const addSlot = (side: SideKey) => {
    setPool(prev => !prev || prev[side].length >= MAX_SLOTS_PER_SIDE ? prev : ({ ...prev, [side]: [...prev[side], makeSlot(side, prev[side].length, step)] }));
    setMsg(''); setErrors([]);
  };
  const removeSlot = (side: SideKey, index: number) => {
    setPool(prev => prev ? ({ ...prev, [side]: prev[side].filter((_, i) => i !== index) }) : prev);
    setMsg(''); setErrors([]);
  };

  const validationErrors = useMemo(() => {
    if (!pool) return [];
    const out: string[] = [];
    for (const side of ['ce', 'pe'] as SideKey[]) {
      if (pool[side].length < 1 || pool[side].length > MAX_SLOTS_PER_SIDE) out.push(`${side.toUpperCase()} must have 1–${MAX_SLOTS_PER_SIDE} slots.`);
      const seen = new Set<number>();
      pool[side].forEach((slot, i) => {
        if (!Number.isInteger(slot.offset_points)) out.push(`${side.toUpperCase()} slot ${i + 1}: offset must be a whole number.`);
        if (slot.enabled && slot.offset_points % step !== 0) out.push(`${side.toUpperCase()} slot ${i + 1}: offset must be a multiple of ${step}.`);
        if (slot.enabled && seen.has(slot.offset_points)) out.push(`${side.toUpperCase()} slot ${i + 1}: duplicate enabled offset.`);
        if (slot.enabled) seen.add(slot.offset_points);
        const avg = slot.average ?? (side === 'ce' ? pool.ce_default_average : pool.pe_default_average);
        if (slot.enabled && (!Number.isFinite(avg) || avg <= 0)) out.push(`${side.toUpperCase()} slot ${i + 1}: average must be greater than zero.`);
      });
      if (!pool[side].some(x => x.enabled)) out.push(`Enable at least one ${side.toUpperCase()} slot.`);
    }
    if (!pool.ce.some(s => s.enabled && s.offset_points === 0)) out.push('Enable an ATM pair.');
    for (const side of ['ce', 'pe'] as SideKey[]) {
      const other = side === 'ce' ? pool.pe : pool.ce;
      for (const slot of pool[side].filter(s => s.enabled)) {
        const match = other.find(s => s.enabled && s.offset_points === slot.offset_points);
        if (!match || slot.average === null || !Number.isFinite(slot.average) || slot.average <= 0 || slot.average !== match.average)
          out.push(`${side.toUpperCase()} offset ${slot.offset_points}: enable its matching pair and enter the same positive average on both sides.`);
      }
    }
    if (spotOpen !== null && (!Number.isFinite(spotOpen) || spotOpen <= 0)) out.push('Preview window reference must be greater than zero.');
    if (!Number.isFinite(pool.ce_default_average) || pool.ce_default_average <= 0) out.push('Default CE average must be greater than zero.');
    if (!Number.isFinite(pool.pe_default_average) || pool.pe_default_average <= 0) out.push('Default PE average must be greater than zero.');
    if (!Number.isInteger(pool.confirm_ticks) || pool.confirm_ticks < 1 || pool.confirm_ticks > 10) out.push('Confirm ticks must be between 1 and 10.');
    if (!Number.isFinite(pool.direction_deadband_points) || pool.direction_deadband_points < 0) out.push('Direction dead-band cannot be negative.');
    return out;
  }, [pool, step, spotOpen]);

  const save = async () => {
    if (!pool || saving) return;
    setMsg(''); setErrors(validationErrors);
    if (validationErrors.length) return;
    setSaving(true);
    try {
      const body: Record<string, unknown> = {
        strategy_version: "paired_v1",
        ce: pool.ce.map(({ offset_points, average, enabled }) => ({ offset_points, average, enabled })),
        pe: pool.pe.map(({ offset_points, average, enabled }) => ({ offset_points, average, enabled })),
        ce_default_average: pool.ce_default_average, pe_default_average: pool.pe_default_average,
        direction_deadband_points: pool.direction_deadband_points,
        confirm_ticks: pool.confirm_ticks, dual_confirmation: true,
      };
      if (manualOverride && spotOpen !== null && Number.isFinite(spotOpen) && spotOpen > 0) {
        body.window_reference = spotOpen;
      }
      const res = await apiFetch('/api/strikes', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) {
        setErrors(Array.isArray(d.detail) ? d.detail.map((x: unknown) => typeof x === 'string' ? x : JSON.stringify(x)) : [String(d.detail ?? `Save failed (${res.status})`)]);
        return;
      }
      setPool(d.pool);
      manualOverrideRef.current = false;
      setManualOverride(false);
      await syncFromMarket();
      onSaved?.();
      setMsg(`${d.applied === 'IMMEDIATE' ? 'Applied immediately' : 'Saved configuration'}: ${d.pool.ce.length} CE + ${d.pool.pe.length} PE slots.${d.warnings?.length ? ' Warnings: ' + d.warnings.join(' | ') : ''}`);
    } catch (e) { setErrors([(e as Error).message || 'Network error while saving strike pool.']); }
    finally { setSaving(false); }
  };

  const renderSide = (side: SideKey) => {
    if (!pool) return null;
    const isCall = side === 'ce';
    const slots = pool[side];
    const sideTitle = isCall ? 'CALL OPTIONS' : 'PUT OPTIONS';
    const sideHint = isCall ? 'Evaluated when market moves above reference' : 'Evaluated when market moves below reference';
    return (
      <section className={`rounded-2xl border ${isCall ? 'border-emerald-200' : 'border-rose-200'} bg-white shadow-sm overflow-hidden`}>
        <div className={`px-4 py-4 ${isCall ? 'bg-emerald-50/80' : 'bg-rose-50/80'} border-b ${isCall ? 'border-emerald-100' : 'border-rose-100'}`}>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="min-w-0">
              <div className={`text-sm font-bold tracking-wide ${isCall ? 'text-emerald-800' : 'text-rose-800'}`}>{sideTitle}</div>
              <p className="mt-1 text-xs text-slate-500">{sideHint}</p>
            </div>
            <div className="flex items-center gap-2">
              <span className="rounded-full bg-white/90 px-2.5 py-1 text-xs font-semibold text-slate-600 border border-slate-200">{slots.length} / {MAX_SLOTS_PER_SIDE}</span>
              <button type="button" disabled={slots.length >= MAX_SLOTS_PER_SIDE} onClick={() => addSlot(side)} className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-semibold text-slate-700 shadow-sm hover:bg-slate-50 disabled:opacity-40"><Plus className="h-3.5 w-3.5" /> Add strike</button>
            </div>
          </div>
        </div>
        <div className="space-y-3 p-3 sm:p-4">
          {slots.map((slot, i) => (
            <div key={`${side}-${i}`} className={`rounded-xl border ${slot.enabled ? 'border-slate-200 bg-white' : 'border-slate-200 bg-slate-50 opacity-75'} p-3`}>
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-slate-100 text-xs font-bold text-slate-600">{i + 1}</span>
                  <div>
                    <div className="text-xs font-semibold text-slate-700">{isCall ? 'CE' : 'PE'} #{i + 1}</div>
                    <div className="text-[11px] text-slate-500">Resolved strike <span className="font-mono font-semibold text-slate-800">{strikeOf(slot.offset_points)}</span></div>
                  </div>
                </div>
                <div className="flex items-center gap-3">
                  <label className="inline-flex cursor-pointer items-center gap-2 text-xs font-medium text-slate-600"><input type="checkbox" checked={slot.enabled} onChange={e => patch(side, i, { enabled: e.target.checked })} className="h-4 w-4 rounded border-slate-300" /> Enabled</label>
                  <button type="button" title="Remove strike" aria-label={`Remove ${side.toUpperCase()} slot ${i + 1}`} disabled={slots.length <= 1} onClick={() => removeSlot(side, i)} className="rounded-lg p-2 text-slate-400 hover:bg-rose-50 hover:text-rose-600 disabled:cursor-not-allowed disabled:opacity-30"><Trash2 className="h-4 w-4" /></button>
                </div>
              </div>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wide text-slate-500">Offset from window reference</label>
                  <div className="flex items-center gap-1.5">
                    <button type="button" aria-label="Decrease offset" onClick={() => patch(side, i, { offset_points: slot.offset_points - step })} className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border border-slate-200 bg-slate-50 text-slate-700 hover:bg-slate-100"><Minus className="h-4 w-4" /></button>
                    <input type="number" step={step} value={slot.offset_points} onChange={e => patch(side, i, { offset_points: e.target.value === '' ? 0 : Number(e.target.value) })} className="h-10 min-w-0 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm font-mono text-slate-800 outline-none transition focus:border-blue-500 focus:ring-2 focus:ring-blue-100 disabled:opacity-50" aria-label={`${side.toUpperCase()} slot ${i + 1} offset`} disabled={!slot.enabled} />
                    <button type="button" aria-label="Increase offset" onClick={() => patch(side, i, { offset_points: slot.offset_points + step })} className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border border-slate-200 bg-slate-50 text-slate-700 hover:bg-slate-100"><Plus className="h-4 w-4" /></button>
                  </div>
                </div>
                <div>
                  <label className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wide text-slate-500">Shared pair average premium</label>
                  <input type="number" min="0.01" step="0.05" value={slot.average ?? ''} placeholder="Required" onChange={e => patch(side, i, { average: e.target.value === '' ? null : Number(e.target.value) })} className="h-10 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm font-mono text-slate-800 outline-none transition placeholder:text-slate-400 focus:border-blue-500 focus:ring-2 focus:ring-blue-100" />
                </div>
              </div>
            </div>
          ))}
        </div>
        <div className="border-t border-slate-100 bg-slate-50/70 p-4">
          <div className="max-w-sm">
            <label className="mb-1.5 block text-xs font-semibold text-slate-600">Default {isCall ? 'CE' : 'PE'} average premium</label>
            <input type="number" min="0.01" step="0.05" value={Number.isNaN(isCall ? pool.ce_default_average : pool.pe_default_average) ? '' : (isCall ? pool.ce_default_average : pool.pe_default_average)} onChange={e => { setPool({ ...pool, [isCall ? 'ce_default_average' : 'pe_default_average']: e.target.value === '' ? NaN : Number(e.target.value) }); setMsg(''); setErrors([]); }} className="h-10 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm font-mono text-slate-800 outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-100" />
            <p className="mt-1 text-[11px] text-slate-400">Existing saved default; each enabled pair requires an explicit matching average.</p>
          </div>
        </div>
      </section>
    );
  };

  if (loading) return <div className="mt-6 p-4 text-sm text-slate-400">Loading strike pool…</div>;
  if (!pool) return <div className="mt-6 p-4 rounded-xl border border-rose-800 text-sm text-rose-300">{errors.join(' ') || 'Strike pool unavailable.'}</div>;
  return (
    <section className="mt-6 parameter-section overflow-hidden rounded-2xl border border-slate-200 bg-slate-50 shadow-sm">
      <div className="border-b border-slate-200 bg-white px-4 py-4 sm:px-5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-blue-50 text-blue-600"><Crosshair className="h-5 w-5" /></div>
            <div><h3 className="text-sm font-bold tracking-wide text-slate-800">Dynamic multi-strike pool</h3><p className="mt-0.5 text-xs text-slate-500">Configure and manage up to 20 CE and 20 PE strikes</p></div>
          </div>
          <span className="inline-flex items-center gap-1.5 rounded-full border border-emerald-200 bg-emerald-50 px-3 py-1.5 text-xs font-semibold text-emerald-700"><RefreshCw className="h-3.5 w-3.5" /> Live pool edits enabled</span>
        </div>
        <div className="mt-4 grid grid-cols-1 gap-2 rounded-xl bg-slate-50 p-3 sm:grid-cols-[220px_1fr] sm:items-center">
          <label className="text-xs font-semibold text-slate-600" htmlFor="strike-preview-open">Window reference</label>
          <div className="flex flex-wrap items-center gap-3">
            <input
              id="strike-preview-open"
              type="number"
              min="0.01"
              placeholder={liveSpot ? `Auto (${liveSpot})` : 'Auto at window start'}
              value={spotOpen ?? ''}
              onChange={e => {
                const raw = e.target.value;
                setMsg(''); setErrors([]);
                if (raw === '') {
                  manualOverrideRef.current = false;
                  setManualOverride(false);
                  syncFromMarket();
                  return;
                }
                manualOverrideRef.current = true;
                setManualOverride(true);
                setRefSource('manual');
                setSpotOpen(Number(raw));
              }}
              className="h-10 w-full max-w-[180px] rounded-lg border border-slate-200 bg-white px-3 text-sm font-mono text-slate-800 outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-100"
            />
            {liveSpot !== null && (
              <span className="rounded-md border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-mono text-slate-600">
                Live spot: {liveSpot}
              </span>
            )}
            {manualOverride && (
              <button
                type="button"
                onClick={() => {
                  manualOverrideRef.current = false;
                  setManualOverride(false);
                  syncFromMarket();
                }}
                className="inline-flex h-8 items-center gap-1 rounded-lg border border-blue-200 bg-blue-50 px-2.5 text-[11px] font-semibold text-blue-700 hover:bg-blue-100"
              >
                <RefreshCw className="h-3 w-3" /> Use Auto
              </button>
            )}
            <span className="text-[11px] text-slate-500">
              {refSource === 'window_reference'
                ? 'Locked window reference from engine (edit & Apply to override).'
                : refSource === 'manual'
                  ? 'Manual override: click Apply live strike changes to lock this into the engine.'
                  : 'Auto-captures live spot at window start (or enter a value & Apply to override).'}
            </span>
          </div>
        </div>
      </div>
      {pool.strategy_version !== 'paired_v1' && <p className="m-4 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800">Update the saved CE and PE slots to matching offsets, including ATM (0), and enter the same explicit average on both sides before trading.</p>}
      <div className="grid grid-cols-1 gap-4 p-4 sm:p-5 xl:grid-cols-2">{renderSide('ce')}{renderSide('pe')}</div>
      <div className="border-t border-slate-200 bg-white px-4 py-4 sm:px-5">
        <div className="mb-3"><h4 className="text-xs font-bold uppercase tracking-wide text-slate-700">Strategy behaviour</h4><p className="mt-0.5 text-[11px] text-slate-500">The directional matrix and dual confirmation are enforced.</p></div>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          <div><label className="mb-1.5 block text-xs font-semibold text-slate-600">Direction dead-band (points)</label><input type="number" step="1" min="0" value={pool.direction_deadband_points} onChange={e => { setPool({ ...pool, direction_deadband_points: Number(e.target.value) }); setMsg(''); setErrors([]); }} className="h-10 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm font-mono text-slate-800 outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-100" /></div>
          <div><label className="mb-1.5 block text-xs font-semibold text-slate-600">Confirmation ticks</label><input type="number" min={1} max={10} value={pool.confirm_ticks} onChange={e => { setPool({ ...pool, confirm_ticks: Number(e.target.value) }); setMsg(''); setErrors([]); }} className="h-10 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm font-mono text-slate-800 outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-100" /></div>
        </div>
        <p className="mt-3 text-[11px] text-slate-500">The candidate must trade above its own open and above the shared average. The matching opposite premium must trade below its own open and below the shared average.</p>
        {errors.length > 0 && <ul className="mt-4 space-y-1 rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">{errors.map((e, i) => <li key={i}>{e}</li>)}</ul>}
        {errors.length === 0 && validationErrors.length > 0 && <ul className="mt-4 space-y-1 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800">{validationErrors.map((e, i) => <li key={i}>{e}</li>)}</ul>}
        {msg && <div className="mt-4 rounded-lg border border-emerald-200 bg-emerald-50 p-3 text-xs font-medium text-emerald-700">{msg}</div>}
        <div className="mt-4 flex flex-col-reverse gap-3 border-t border-slate-100 pt-4 sm:flex-row sm:items-center sm:justify-between"><p className="text-[11px] text-slate-500">Changes are validated before being applied to the running engine.</p><button type="button" onClick={save} disabled={saving || validationErrors.length > 0} className="inline-flex h-10 items-center justify-center gap-2 rounded-lg bg-blue-600 px-5 text-xs font-bold text-white shadow-sm transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-40"><Save className="h-4 w-4" /> {saving ? 'Applying changes…' : 'Apply live strike changes'}</button></div>
      </div>
    </section>
  );
};
