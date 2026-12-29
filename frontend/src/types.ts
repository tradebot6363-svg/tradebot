export interface PoolRow {
  side: string;
  offset_points: number;
  level_eligible: boolean;
  trigger_level: number | null;
  enabled: boolean;
  strike: number | null;
  symbol: string | null;
  resolved: boolean;
  average: number | null;
  open: number | null;
  ltp: number | null;
  cond1_open_vs_avg: boolean;
  cond2_ltp_vs_avg: boolean;
  confirmations: number;
  required_confirmations: number;
  dual_confirmations: number;
  dual_confirmed: boolean;
  status: string;
  is_winner: boolean;
  candidate_above_open?: boolean | null;
  crossed_average?: boolean | null;
  quote_fresh?: boolean;
  observed_at?: string;
  execution_status?: string;
}

export interface PoolSnapshot {
  strategy_version?: string;
  expiry?: string | null;
  window_reference: number;
  aborted_sides: string[];
  spot_open: number | null;
  spot_ltp: number | null;
  direction: string;
  trades_today: number;
  window_start?: string;
  window_end?: string;
  window_traded?: boolean;
  guard_state: string;
  ce: PoolRow[];
  pe: PoolRow[];
}

export interface ActivePosition {
  id?: number;
  symbol: string;
  quantity: number;
  original_quantity?: number;
  residual_quantity?: number;
  pending_exit_quantity?: number;
  protective_stop_loss_status?: string;
  reconciliation_status?: string;
  entry_price: number;
  current_sl: number;
  target: number;
  highest_ltp: number;
  ltp?: number;
  trailing_active: boolean;
  unrealized_pnl: number;
  entry_time: string;
  status: string;
}

export interface ClosedPosition {
  id: number;
  date: string;
  symbol: string;
  quantity: number;
  entry_price: number;
  exit_price: number;
  entry_time: string;
  exit_time: string;
  exit_reason: string;
  gross_pnl: number;
  charges: number;
  net_pnl: number;
  status: string;
}

export interface EventLog {
  timestamp: string;
  level: string;
  category: string;
  event_name: string;
  message: string;
}

export interface EngineHealth {
  running: boolean;
  loop_healthy: boolean;
  last_cycle_completed_at: string | null;
  last_successful_cycle_at: string | null;
  cycle_age_seconds: number | null;
  cycle_duration_ms: number | null;
  broker_latency_ms: number | null;
  consecutive_failures: number;
  total_failures: number;
  last_error_type: string | null;
  entry_lock: boolean;
  manual_entry_lock: boolean;
  feed_healthy: boolean;
  feed_required: boolean;
  reconciliation: string;
  trading_ready: boolean;
  readiness?: 'READY' | 'PARTIAL' | 'WAITING' | 'LOCKED';
  readiness_reasons?: string[];
  ready_pair_offsets?: number[];
  lease_owned?: boolean;
  lease_owner_id?: string | null;
  fencing_token?: number | null;
}

export interface TelemetryState {
  window_reference?: number | null;
  window_start?: string | null;
  window_end?: string | null;
  fsm_state: string;
  broker_name: string;
  trade_mode: string;
  is_paused: boolean;
  kill_switch_active: boolean;
  stale_feed: boolean;
  trading_day: boolean;
  message: string;
  trades_today: number;
  spot_price: number | null;
  spot_open: number | null;
  bias: string;
  bias_rationale: string;
  pool: PoolSnapshot | null;
  position: ActivePosition | null; // backward compatibility with older API payloads
  positions?: ActivePosition[];
  event_journal: EventLog[];
  engine_health?: EngineHealth;
  stale_symbols?: string[];
  last_quote_poll_at?: string;
}

export interface OrderItem {
  order_id: string;
  date: string;
  time: string;
  symbol: string;
  side: string;
  type: string;
  qty: number;
  price: number | null;
  trigger_price: number | null;
  status: string;
  purpose: string;
}

export interface PerformanceReport {
  metrics: {
    total_trades: number;
    winning_trades: number;
    losing_trades: number;
    win_rate_pct: number;
    profit_factor: number;
    gross_pnl: number;
    total_charges: number;
    net_pnl: number;
    max_drawdown: number;
  };
  breakdown: {
    ce_count: number;
    ce_pnl: number;
    pe_count: number;
    pe_pnl: number;
  };
  equity_curve: {
    date: string;
    pnl: number;
    cumulative: number;
  }[];
}

export interface ProfileOverview {
  profile: {
    username: string;
    client_name: string | null;
    mobile_masked: string;
    broker: string;
    trade_mode: string;
    account_id_masked: string;
    credentials_configured: boolean;
    exchange: string;
    underlying: string;
    lots: number;
    stop_loss_points: number;
    target_points: number;
    trigger_window_start: string;
    trigger_window_end: string;
    fsm_state: string;
    available_margin_inr: number | null;
    open_unrealized_pnl: number;
    open_positions_count: number;
    server_time_ist: string;
  };
  pnl: {
    cards: {
      today: { date: string; trades: number; gross_pnl: number; charges: number; net_pnl: number };
      this_week: { week_key: string; week_start: string; week_end: string; trades: number; gross_pnl: number; charges: number; net_pnl: number };
      this_month: { month_key: string; month_label: string; trades: number; gross_pnl: number; charges: number; net_pnl: number };
      all_time: { days: number; trades: number; gross_pnl: number; charges: number; net_pnl: number; winning_days: number; losing_days: number };
    };
    daily: { date: string; trades: number; gross_pnl: number; charges: number; net_pnl: number }[];
    weekly: { week_key: string; week_start: string; week_end: string; days: number; trades: number; gross_pnl: number; charges: number; net_pnl: number }[];
    monthly: { month_key: string; month_label: string; days: number; trades: number; gross_pnl: number; charges: number; net_pnl: number }[];
  };
}

