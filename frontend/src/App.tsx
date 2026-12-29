import { login, logout, refreshCsrf } from './lib/api';
import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { Gauge, Receipt, Sliders, BarChart3, ScrollText, LockKeyhole, UserRound, Eye, EyeOff, ShieldCheck, LoaderCircle } from 'lucide-react';
import { useWebSocket } from './hooks/useWebSocket';
import { Header } from './components/Header';
import { MetricCards } from './components/MetricCards';
import { ActivePositionsView } from './components/ActivePositionsView';
import { ConditionMatrix } from './components/ConditionMatrix';
import { DecisionJournal } from './components/DecisionJournal';
import { OrdersView } from './components/OrdersView';
import { ParametersView } from './components/ParametersView';
import { ReportsView } from './components/ReportsView';
import { ProfileView } from './components/ProfileView';

export function App() {
  const [activeTab, setActiveTab] = useState<'cockpit' | 'orders' | 'parameters' | 'reports' | 'journal' | 'profile'>('cockpit');
  const [theme, setTheme] = useState<'light' | 'dark'>(() =>
    window.localStorage.getItem('tradebot-theme') === 'dark' ? 'dark' : 'light'
  );
  const [authStatus, setAuthStatus] = useState<'checking' | 'authenticated' | 'anonymous'>('checking');
  const { state, isConnected, isStale, connectionError, refresh } = useWebSocket(authStatus === 'authenticated');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [authError, setAuthError] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [isSubmitting, setIsSubmitting] = useState(false);

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        await refreshCsrf();
        const response = await fetch('/api/auth/me?optional=1', { credentials: 'include' });
        const data = response.ok ? await response.json().catch(() => ({})) : {};
        if (active) setAuthStatus(data?.authenticated ? 'authenticated' : 'anonymous');
      } catch { if (active) setAuthStatus('anonymous'); }
    })();
    const onUnauthorized = () => setAuthStatus('anonymous');
    window.addEventListener('tradebot:unauthorized', onUnauthorized);
    return () => { active = false; window.removeEventListener('tradebot:unauthorized', onUnauthorized); };
  }, []);

  const handleLogin = async (event: FormEvent) => {
    event.preventDefault();
    setAuthError('');
    setIsSubmitting(true);
    try {
      await login(username, password);
      setPassword('');
      setAuthStatus('authenticated');
    } catch (error) {
      setAuthError(error instanceof Error ? error.message : 'Login failed');
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleLogout = async () => {
    try { await logout(); } finally { setAuthStatus('anonymous'); }
  };


  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    window.localStorage.setItem('tradebot-theme', theme);
  }, [theme]);

  const handleRefresh = async () => {
    await refresh();
  };

  if (authStatus === 'checking') return (
    <div className="min-h-screen grid place-items-center overflow-hidden bg-[#070a0f] text-slate-100">
      <div className="absolute h-72 w-72 rounded-full bg-blue-600/10 blur-3xl" />
      <div className="relative flex items-center gap-3 rounded-full border border-slate-800 bg-slate-950/80 px-5 py-3 text-sm text-slate-300 shadow-2xl">
        <LoaderCircle className="h-4 w-4 animate-spin text-blue-400" />
        Checking secure session
      </div>
    </div>
  );
  if (authStatus === 'anonymous') return (
    <div className="relative min-h-screen overflow-hidden bg-[#070a0f] px-4 py-10 text-slate-100">
      <div className="pointer-events-none absolute left-[-12rem] top-[-10rem] h-[28rem] w-[28rem] rounded-full bg-blue-600/[0.12] blur-[100px]" />
      <div className="pointer-events-none absolute bottom-[-14rem] right-[-10rem] h-[32rem] w-[32rem] rounded-full bg-cyan-500/[0.07] blur-[110px]" />
      <div className="pointer-events-none absolute inset-0 opacity-[0.025]" style={{ backgroundImage: 'linear-gradient(rgba(148,163,184,.8) 1px, transparent 1px), linear-gradient(90deg, rgba(148,163,184,.8) 1px, transparent 1px)', backgroundSize: '44px 44px' }} />

      <main className="relative mx-auto flex min-h-[calc(100vh-5rem)] w-full max-w-6xl items-center justify-center">
        <div className="grid w-full max-w-[920px] overflow-hidden rounded-[28px] border border-slate-800/90 bg-slate-950/70 shadow-[0_30px_100px_rgba(0,0,0,0.55)] backdrop-blur-xl lg:grid-cols-[1fr_430px]">
          <section className="hidden flex-col justify-between border-r border-slate-800/80 p-10 lg:flex">
            <div className="flex items-center gap-3">
              <div className="grid h-11 w-11 place-items-center rounded-xl border border-blue-400/20 bg-blue-500/10">
                <ShieldCheck className="h-6 w-6 text-blue-400" />
              </div>
              <div>
                <p className="text-sm font-bold tracking-[0.18em] text-white">TRADEBOT</p>
                <p className="mt-0.5 text-xs text-slate-500">NSE OPTIONS TERMINAL</p>
              </div>
            </div>
            <div>
              <p className="mb-4 text-xs font-semibold uppercase tracking-[0.24em] text-blue-400">Secure command center</p>
              <h2 className="max-w-sm text-4xl font-semibold leading-[1.12] text-white">Monitor every position. Act with discipline.</h2>
              <p className="mt-5 max-w-sm text-sm leading-7 text-slate-400">Protected access to live telemetry, strategy controls, and account operations.</p>
            </div>
            <div className="flex items-center gap-2 text-xs text-slate-500">
              <span className="h-2 w-2 rounded-full bg-emerald-400 shadow-[0_0_12px_rgba(52,211,153,.8)]" />
              Encrypted dashboard session
            </div>
          </section>

          <form onSubmit={handleLogin} className="p-7 sm:p-10">
            <div className="mb-8 lg:hidden">
              <div className="mb-5 grid h-12 w-12 place-items-center rounded-xl border border-blue-400/20 bg-blue-500/10">
                <ShieldCheck className="h-7 w-7 text-blue-400" />
              </div>
              <p className="text-xs font-bold tracking-[0.18em] text-blue-400">TRADEBOT</p>
            </div>
            <div className="mb-7">
              <h1 className="text-2xl font-semibold text-white">Welcome back</h1>
              <p className="mt-2 text-sm text-slate-400">Sign in to access your trading workspace.</p>
            </div>

            <div className="space-y-5">
              <label className="block">
                <span className="mb-2 block text-xs font-semibold uppercase tracking-wider text-slate-400">Username</span>
                <div className="relative">
                  <UserRound className="pointer-events-none absolute left-3.5 top-1/2 h-[18px] w-[18px] -translate-y-1/2 text-slate-500" />
                  <input
                    autoComplete="username"
                    value={username}
                    onChange={e => setUsername(e.target.value)}
                    className="h-12 w-full rounded-xl border border-slate-700/90 bg-slate-950/80 pl-11 pr-4 text-sm text-white outline-none placeholder:text-slate-600 focus:border-blue-500 focus:ring-4 focus:ring-blue-500/10"
                    placeholder="Enter username"
                    required
                  />
                </div>
              </label>

              <label className="block">
                <span className="mb-2 block text-xs font-semibold uppercase tracking-wider text-slate-400">Password</span>
                <div className="relative">
                  <LockKeyhole className="pointer-events-none absolute left-3.5 top-1/2 h-[18px] w-[18px] -translate-y-1/2 text-slate-500" />
                  <input
                    type={showPassword ? 'text' : 'password'}
                    autoComplete="current-password"
                    value={password}
                    onChange={e => setPassword(e.target.value)}
                    className="h-12 w-full rounded-xl border border-slate-700/90 bg-slate-950/80 pl-11 pr-12 text-sm text-white outline-none placeholder:text-slate-600 focus:border-blue-500 focus:ring-4 focus:ring-blue-500/10"
                    placeholder="Enter password"
                    required
                  />
                  <button
                    type="button"
                    aria-label={showPassword ? 'Hide password' : 'Show password'}
                    onClick={() => setShowPassword(value => !value)}
                    className="absolute right-2.5 top-1/2 grid h-8 w-8 -translate-y-1/2 place-items-center rounded-lg text-slate-500 hover:bg-slate-800 hover:text-slate-200"
                  >
                    {showPassword ? <EyeOff className="h-[18px] w-[18px]" /> : <Eye className="h-[18px] w-[18px]" />}
                  </button>
                </div>
              </label>
            </div>

            {authError && (
              <p role="alert" className="mt-5 rounded-xl border border-rose-500/20 bg-rose-500/[0.08] px-4 py-3 text-sm text-rose-300">
                {authError}
              </p>
            )}

            <button
              disabled={isSubmitting}
              className="mt-6 flex h-12 w-full items-center justify-center gap-2 rounded-xl bg-blue-600 text-sm font-semibold text-white shadow-[0_12px_30px_rgba(37,99,235,.24)] hover:bg-blue-500 disabled:cursor-not-allowed disabled:opacity-70"
              type="submit"
            >
              {isSubmitting && <LoaderCircle className="h-4 w-4 animate-spin" />}
              {isSubmitting ? 'Signing in...' : 'Sign in'}
            </button>
            <p className="mt-6 text-center text-xs text-slate-600">Protected access · Authorized users only</p>
          </form>
        </div>
      </main>
    </div>
  );

  return (
    <div className="bg-[#070a0f] text-slate-100 min-h-screen flex flex-col selection:bg-blue-500/30 selection:text-blue-300">
      {isStale && <div role="status" className="bg-amber-950 px-4 py-2 text-center text-sm text-amber-200">Telemetry is stale or not yet received. Do not rely on the dashboard for live trading status.</div>}
      {connectionError && <div role="status" className="bg-rose-950 px-4 py-2 text-center text-sm text-rose-200">{connectionError}</div>}
      <div className="flex justify-end border-b border-slate-800 bg-slate-950 px-5 py-2"><button onClick={handleLogout} className="text-xs text-slate-300 hover:text-white">Sign out</button></div>
      
      {/* Top Header & Emergency Controls */}
      <Header
        state={state}
        isConnected={isConnected}
        theme={theme}
        onToggleTheme={() => setTheme((current) => current === 'light' ? 'dark' : 'light')}
        onRefresh={handleRefresh}
      />

      {/* Navigation Sub-header */}
      <nav aria-label="Main navigation" className="dashboard-nav border-b border-slate-800/80 bg-[#090d14] px-5 shadow-sm">
        <div className="dashboard-nav-items max-w-[1700px] mx-auto flex items-center gap-2 overflow-x-auto text-xs font-semibold py-2">
          
          <button
            onClick={() => setActiveTab('cockpit')}
            className={`dashboard-nav-button px-3.5 py-1.5 rounded-md flex items-center gap-2 transition ${
              activeTab === 'cockpit'
                ? 'bg-blue-600/20 text-blue-400 border border-blue-500/30 font-bold'
                : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/50'
            }`}
          >
            <Gauge className="w-4 h-4" />
            <span>Live Dashboard</span>
          </button>

          <button
            onClick={() => setActiveTab('orders')}
            className={`dashboard-nav-button px-3.5 py-1.5 rounded-md flex items-center gap-2 transition ${
              activeTab === 'orders'
                ? 'bg-blue-600/20 text-blue-400 border border-blue-500/30 font-bold'
                : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/50'
            }`}
          >
            <Receipt className="w-4 h-4" />
            <span>Orders &amp; Positions</span>
          </button>

          <button
            onClick={() => setActiveTab('parameters')}
            className={`dashboard-nav-button px-3.5 py-1.5 rounded-md flex items-center gap-2 transition ${
              activeTab === 'parameters'
                ? 'bg-blue-600/20 text-blue-400 border border-blue-500/30 font-bold'
                : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/50'
            }`}
          >
            <Sliders className="w-4 h-4" />
            <span>Daily Parameters</span>
          </button>

          <button
            onClick={() => setActiveTab('reports')}
            className={`dashboard-nav-button px-3.5 py-1.5 rounded-md flex items-center gap-2 transition ${
              activeTab === 'reports'
                ? 'bg-blue-600/20 text-blue-400 border border-blue-500/30 font-bold'
                : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/50'
            }`}
          >
            <BarChart3 className="w-4 h-4" />
            <span>Performance Reports</span>
          </button>

          <button
            onClick={() => setActiveTab('journal')}
            className={`dashboard-nav-button px-3.5 py-1.5 rounded-md flex items-center gap-2 transition ${
              activeTab === 'journal'
                ? 'bg-blue-600/20 text-blue-400 border border-blue-500/30 font-bold'
                : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/50'
            }`}
          >
            <ScrollText className="w-4 h-4" />
            <span>Decision Journal &amp; Audit</span>
          </button>

          <button
            onClick={() => setActiveTab('profile')}
            className={`dashboard-nav-button px-3.5 py-1.5 rounded-md flex items-center gap-2 transition ${
              activeTab === 'profile'
                ? 'bg-blue-600/20 text-blue-400 border border-blue-500/30 font-bold'
                : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/50'
            }`}
          >
            <UserRound className="w-4 h-4" />
            <span>Profile &amp; P&amp;L</span>
          </button>

        </div>
      </nav>

      {/* Main Container */}
      <main className="dashboard-main flex-1 max-w-[1700px] w-full mx-auto p-5 space-y-5">
        {activeTab === 'cockpit' && (
          <div className="space-y-5 animate-in fade-in duration-200">
            <MetricCards state={state} />
            <ActivePositionsView positions={state?.positions ?? (state?.position ? [state.position] : [])} />
            <ConditionMatrix pool={state?.pool} message={state?.message} windowStart={state?.window_start} windowEnd={state?.window_end} />
            <DecisionJournal logs={state?.event_journal} />
          </div>
        )}

        {activeTab === 'orders' && (
          <div className="animate-in fade-in duration-200">
            <OrdersView />
          </div>
        )}

        {activeTab === 'parameters' && (
          <div className="animate-in fade-in duration-200">
            <ParametersView onSaved={handleRefresh} />
          </div>
        )}

        {activeTab === 'reports' && (
          <div className="animate-in fade-in duration-200">
            <ReportsView theme={theme} />
          </div>
        )}

        {activeTab === 'journal' && (
          <div className="animate-in fade-in duration-200">
            <div className="bg-[#0c111c] border border-slate-800 rounded-2xl p-5 shadow-xl">
              <h2 className="text-sm font-bold uppercase tracking-wider text-white mb-4 flex items-center gap-2">
                <ScrollText className="w-4 h-4 text-blue-400" /> Full Chronological Decision Journal &amp; Audit Logs
              </h2>
              <div className="space-y-2.5 max-h-[650px] overflow-y-auto custom-scrollbar font-mono text-xs">
                {state?.event_journal && state.event_journal.length > 0 ? (
                  state.event_journal.map((l, idx) => (
                    <div key={idx} className="journal-entry flex items-start gap-3 p-3 rounded-lg bg-slate-950/60 border border-slate-800 hover:bg-slate-900/60 transition">
                      <span className="text-slate-500 font-bold shrink-0">{l.timestamp}</span>
                      <span className={`px-2 py-0.5 rounded text-[10px] font-bold shrink-0 ${
                        l.level === 'CRITICAL' ? 'bg-rose-500/20 text-rose-300 border border-rose-500/30' :
                        l.level === 'WARNING' ? 'bg-amber-500/20 text-amber-300 border border-amber-500/30' :
                        'bg-blue-500/20 text-blue-300 border border-blue-500/30'
                      }`}>
                        {l.category}
                      </span>
                      <span className="text-slate-400 font-bold shrink-0">[{l.event_name}]</span>
                      <span className="min-w-0 flex-1 basis-64 break-words text-slate-200">{l.message}</span>
                    </div>
                  ))
                ) : (
                  <div className="text-center py-10 text-slate-500">No events logged yet.</div>
                )}
              </div>
            </div>
          </div>
        )}

        {activeTab === 'profile' && (
          <div className="animate-in fade-in duration-200">
            <ProfileView />
          </div>
        )}
      </main>

      {/* Footer */}
      <footer aria-hidden="true" className="dashboard-footer border-t border-slate-900/90 py-3 px-5 bg-[#090d14]" />

    </div>
  );
}

export default App;
