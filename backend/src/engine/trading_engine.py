"""
src/engine/trading_engine.py
The live trading engine. Drives one trading day end-to-end:

  broker login -> instruments -> capture the market-open price -> resolve 3 CE + 3 PE strikes ->
  evaluate the whole pool -> entry evaluation -> per-contract exchange SL + software SL / target / trailing -> exit -> EOD.

step() is one iteration of the loop (poll quotes, advance the state machine). run_forever() simply
calls it about once a second; tests drive step() directly with a simulated clock and a fake broker.

Notes
  * Quotes are polled (the broker adapters expose REST quotes), so a "tick" is one poll cycle (~1s).
  * Strategy parameters are snapshotted when the session starts (at the open); the trigger window
    can be safely updated live while the bot is flat and has not traded.
"""
import asyncio
from contextlib import nullcontext
import copy
import logging
import time as monotonic_time
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, date, time as dtime, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional

from config.settings import AppSettings
from src.brokers.base import IBrokerAdapter
from src.brokers.models import BrokerOrderStatus, InstrumentInfo, Quote
from src.core.calendar import is_trading_day
from src.core.charges import round_trip_charges, partial_exit_charges
from src.core.clock import IClock, IST, RealClock
from src.core.entry_guard import EntryGuard
from src.core.conditions import InstrumentSide
from src.storage.models import Signal, TradingWindowState
from src.core.fsm import BotLifecycleFSM, BotState
from src.core.paired_strategy import PairedSelector
from src.core.multi_strike import MultiStrikeSelector, StrikePoolConfig
from src.core.race_arbiter import ExecutionSignal, RaceArbiter
from src.core.risk import DynamicPositionRiskManager, PreTradeRiskConfig, check_pre_trade
from src.data.feed_manager import MarketFeedManager
from src.data.parquet_sink import DailyTickParquetSink
from src.execution.order_manager import OrderExecutionManager, PlacedOrder
from src.execution.reconciler import StartupReconciler
from src.storage.models import KillSwitchLog, Position, Order
from src.storage.repository import MarketOpenRepository, OrderRepository, PositionRepository, FillRepository

logger = logging.getLogger("TradeBot.Engine")

D = Decimal


def _t(hhmm: str) -> dtime:
    h, m = hhmm.split(":")[:2]
    return dtime(int(h), int(m))


@dataclass
class PendingEntry:
    placed: PlacedOrder
    instrument: InstrumentInfo
    qty: int
    trigger_ltp: Decimal


@dataclass
class ActivePosition:
    db_id: int
    instrument: InstrumentInfo
    qty: int
    entry_price: Decimal
    entry_time: datetime
    risk: DynamicPositionRiskManager
    entry_ref: int                       # db id used to key this position's SL orders
    initial_qty: Optional[int] = None
    sl_order: Optional[PlacedOrder] = None
    last_ltp: Optional[Decimal] = None
    exiting: bool = False
    last_exit_attempt: Optional[datetime] = None
    last_sl_check: Optional[datetime] = None
    window_end_at: Optional[datetime] = None

    @property
    def symbol(self) -> str:
        return self.instrument.tradingsymbol


class DayContext:
    def __init__(self, d: date, trading_day: bool):
        self.date = d
        self.trading_day = trading_day
        self.params: Dict[str, Any] = {}
        self.instruments: List[InstrumentInfo] = []
        self.by_symbol: Dict[str, InstrumentInfo] = {}
        self.spot: Optional[InstrumentInfo] = None
        self.prepared_exchange: Optional[str] = None
        self.prepared_underlying: Optional[str] = None
        self.slot_insts: Dict[str, InstrumentInfo] = {}
        self.opened: set = set()
        self.broker_ready = False
        self.prepared = False
        self.open_captured = False
        self.skip_reason: Optional[str] = None
        self.pending: Optional[PendingEntry] = None
        # Positions are keyed by stable database position id. Multiple broker contracts
        # may remain open across restarts and each must retain independent risk state.
        self.positions: Dict[int, ActivePosition] = {}
        self.adopt_expected = False
        self.untracked_position = False
        self.eod_done = False
        self.last_prepare_attempt: Optional[datetime] = None
        self.last_quote_warn_at: Optional[datetime] = None
        self.stale_alerted = False
        self.spot_open: Optional[Decimal] = None
        self.window_reference: Optional[Decimal] = None
        self.saved_aborts: set[InstrumentSide] = set()
        self.realized_net_today: Optional[Decimal] = None

    @property
    def position(self) -> Optional[ActivePosition]:
        """Legacy single-position view; never use it for multi-position risk loops."""
        return next(iter(self.positions.values()), None)

    @position.setter
    def position(self, value: Optional[ActivePosition]) -> None:
        # Compatibility for older call sites while the engine migrates to positions.
        if value is None:
            self.positions.clear()
        else:
            self.positions[value.db_id] = value


class TriggerWindowUpdateRejected(Exception):
    pass


class TriggerWindowValidationError(TriggerWindowUpdateRejected):
    pass


class TradingEngine:
    def __init__(
        self,
        settings: AppSettings,
        broker: IBrokerAdapter,
        clock: IClock,
        notifier,
        state: Dict[str, Any],
        get_params: Callable[[], Dict[str, Any]],
        get_pool: Callable[[], StrikePoolConfig],
        log: Callable[[str, str, str, str], None],
        broadcast: Optional[Callable[[], Awaitable[None]]] = None,
        session_factory=None,
        sink: Optional[DailyTickParquetSink] = None,
        poll_interval: float = 1.0,
    ):
        if session_factory is None:
            from src.storage.session import AsyncSessionLocal
            session_factory = AsyncSessionLocal
        self.settings = settings
        self.broker = broker
        self.clock = clock
        self.notifier = notifier
        self.state = state
        self.get_params = get_params
        self.get_pool = get_pool
        self._log = log
        self.broadcast = broadcast
        self.session_factory = session_factory
        from config.settings import BASE_DIR
        ticks_dir = Path(settings.system.ticks_storage_directory)
        self.sink = sink or DailyTickParquetSink(str(ticks_dir if ticks_dir.is_absolute() else BASE_DIR / ticks_dir))
        self.poll_interval = poll_interval

        self.fsm = BotLifecycleFSM()
        self.feed = MarketFeedManager(clock, stale_timeout_seconds=settings.system.stale_feed_timeout_seconds)
        self.arbiter = RaceArbiter(settings.schedule.trigger_window_start, settings.schedule.trigger_window_end)
        self.guard = EntryGuard(max_trades_per_day=None)
        self.om = OrderExecutionManager(broker, settings.order_execution.max_retries, settings.order_execution.retry_delay_ms, settings.TRADE_MODE, settings.BROKER_TYPE)
        self.om.on_ambiguous_submission = self._on_ambiguous_submission
        self.om.entry_window_open = lambda: self.arbiter.is_within_window(self.clock.now().strftime("%H:%M:%S"))
        self.reconciler = StartupReconciler(broker)
        self.selector: Optional[MultiStrikeSelector] = None
        self.ctx: Optional[DayContext] = None

        self.paused = False
        self.killed = False
        self._lock = asyncio.Lock()
        self._running = False
        self._initialized = False
        self._message = "Starting"
        self._started_at: Optional[datetime] = None
        self._last_cycle_started_at: Optional[datetime] = None
        self._last_cycle_completed_at: Optional[datetime] = None
        self._last_successful_cycle_at: Optional[datetime] = None
        self._last_cycle_duration_ms: Optional[float] = None
        self._last_broker_latency_ms: Optional[float] = None
        self._consecutive_cycle_failures = 0
        self._total_cycle_failures = 0
        self._last_cycle_error: Optional[str] = None
        self._health_entry_lock = False
        self._manual_entry_lock = False
        self._kill_switch_sealed = False
        self._reconciliation_status = "NOT_STARTED"
        self._lease_owned = False
        self._lease_owner_id: Optional[str] = None
        self._fencing_token: Optional[int] = None
        self._last_trade_cutoff_sec: Optional[int] = None
        self._uncertain_positions: set[int] = set()
        self._latest_quotes: Dict[str, Quote] = {}

    def _lock_uncertain_fill(self, symbol: str, position_id: Optional[int] = None) -> None:
        self._manual_entry_lock = True
        self._reconciliation_status = "FILL_DETAILS_UNKNOWN"
        if self.ctx:
            self.ctx.untracked_position = True
        if position_id is not None:
            self._uncertain_positions.add(position_id)
        self.log("CRITICAL", "RECON", "FILL_DETAILS_UNKNOWN",
                 f"{symbol}: broker fill quantity or price is missing; reconcile before further actions.")

    def _on_ambiguous_submission(self) -> None:
        self._manual_entry_lock = True
        self._reconciliation_status = "ORDER_SUBMISSION_UNKNOWN"
        if self.ctx:
            self.ctx.untracked_position = True
        self._message = "Order submission outcome unknown; reconcile broker orders and positions"
        self.log("CRITICAL", "RECON", "ORDER_SUBMISSION_UNKNOWN", self._message)

    async def update_trigger_window(
        self,
        start_time: str,
        end_time: str,
        on_commit: Optional[Callable[[], Awaitable[None]]] = None,
        lock_held: bool = False,
    ) -> bool:
        """Persist and apply a trigger-window replacement atomically with Option A validations."""
        try:
            RaceArbiter.validate_window(
                start_time,
                end_time,
                min_start=self.settings.schedule.market_open_time,
                max_end=self.settings.schedule.auto_square_off_time,
            )
        except ValueError as exc:
            raise TriggerWindowValidationError(str(exc)) from exc

        async with (nullcontext() if lock_held else self._lock):
            ctx = self.ctx
            if ctx and (ctx.pending or ctx.positions or ctx.untracked_position):
                raise TriggerWindowUpdateRejected(
                    "Trigger window cannot be changed while an order or position is active."
                )

            now = self.clock.now()
            now_sec = RaceArbiter._to_seconds(now.strftime("%H:%M:%S"))
            new_start_sec = RaceArbiter._to_seconds(start_time)
            new_end_sec = RaceArbiter._to_seconds(end_time)
            ctx_is_today = bool(ctx and ctx.date == now.date())
            eod_t = _t(self.settings.schedule.eod_backup_time)
            same_window = (
                start_time == self.arbiter.window_start
                and end_time == self.arbiter.window_end
            )

            next_minute_sec = ((now_sec // 60) + 1) * 60
            next_hhmm = f"{min(23, next_minute_sec // 3600):02d}:{(next_minute_sec % 3600) // 60:02d}"
            if (
                not same_window
                and ctx_is_today
                and ctx.trading_day
                and now.time() < eod_t
                and new_end_sec > now_sec
            ):
                if self.guard.window_traded and new_start_sec < RaceArbiter._to_seconds(self.arbiter.window_end):
                    raise TriggerWindowValidationError("A new window must start at or after the traded window ends.")
                if self.guard.window_traded and new_start_sec <= now_sec:
                    raise TriggerWindowValidationError(
                        f"Current window already traded. A replacement window for today must start strictly after the current time (at or after {next_hhmm})."
                    )
                if self._last_trade_cutoff_sec is not None and new_start_sec <= self._last_trade_cutoff_sec:
                    cutoff_min_sec = ((self._last_trade_cutoff_sec // 60) + 1) * 60
                    cutoff_hhmm = f"{min(23, cutoff_min_sec // 3600):02d}:{(cutoff_min_sec % 3600) // 60:02d}"
                    raise TriggerWindowValidationError(
                        f"Replacement window cannot overlap or restart inside an earlier traded window (start at or after {cutoff_hhmm})."
                    )

            if on_commit is not None:
                await on_commit()

            if same_window:
                session_is_open = bool(
                    ctx_is_today
                    and now.time() < eod_t
                    and now_sec <= new_end_sec
                    and self.guard.more_trades_allowed
                    and not self._kill_switch_sealed
                    and not self.arbiter.has_winner
                    and not self.arbiter.is_sealed
                )
                return session_is_open

            start_changed = start_time != self.arbiter.window_start
            replacing_traded_window = self.guard.window_traded
            self.arbiter.set_window(start_time, end_time)
            if ctx and ctx.params:
                ctx.params["trigger_window_start"] = start_time
                ctx.params["trigger_window_end"] = end_time

            engine_can_start_today = bool(
                self._running
                and not ctx_is_today
                and now.time() >= _t(self.settings.schedule.broker_auth_time)
            )
            can_trade_today = bool(
                (ctx_is_today or engine_can_start_today)
                and (not ctx or ctx.trading_day)
                and now.time() < eod_t
                and new_end_sec > now_sec
                and not self._kill_switch_sealed
                and not self.killed
            )

            if can_trade_today:
                if replacing_traded_window and ctx_is_today:
                    self._last_trade_cutoff_sec = max(self._last_trade_cutoff_sec or 0, now_sec)
                self.guard.on_window_replaced()
                self.arbiter.reopen()
                if ctx and start_changed:
                    ctx.open_captured = False
                    ctx.window_reference = None
                    ctx.saved_aborts.clear()
                    ctx.opened.clear()
                    ctx.slot_insts.clear()
                    self.selector = None
                    self.state.update(window_reference=None, pool=None, bias="NEUTRAL",
                                      bias_rationale="Waiting for window reference")
                elif self.selector:
                    self.selector.on_window_replaced()
            elif self.guard.window_traded or self._kill_switch_sealed or new_end_sec <= now_sec:
                self.arbiter.seal_window()

            session_is_open = bool(
                can_trade_today
                and self.guard.more_trades_allowed
                and not self.arbiter.has_winner
                and not self.arbiter.is_sealed
            )
            window_skip_reasons = {
                "Started after the trigger window - no session today",
                "Market open could not be captured inside the trigger window",
                "Saved market open restored; trigger window has ended",
            }
            if start_changed:
                window_skip_reasons.add("Missed opening quote for this trading window")
            if session_is_open and ctx and ctx.skip_reason in window_skip_reasons:
                ctx.skip_reason = None

            if (
                ctx_is_today
                and ctx
                and session_is_open
                and self.fsm.current_state == BotState.MONITORING_EOD
                and not self.paused
                and not self._health_entry_lock
                and not self._manual_entry_lock
            ):
                self.fsm.transition_to(
                    BotState.EVALUATING_TRIGGERS,
                    reason=f"Trigger window replaced ({start_time}-{end_time})",
                )

            self._message = (
                f"Trigger window updated to {start_time}-{end_time} for today"
                if session_is_open
                else "Trigger window saved for the next session"
            )
            self.state["fsm_state"] = self.fsm.current_state.value
            self.state["message"] = self._message
            self.state["window_start"] = self.arbiter.window_start
            self.state["window_end"] = self.arbiter.window_end
            await self._publish()
            return session_is_open

    async def _reconcile_stream(self, instruments: Iterable[InstrumentInfo]) -> None:
        adapter = self.broker
        reconcile = getattr(adapter, "reconcile_market_data", None)
        if not callable(reconcile):
            reconcile = getattr(getattr(adapter, "data_source", None), "reconcile_market_data", None)
        if callable(reconcile):
            await reconcile(list(instruments))

    async def apply_live_params(self, params: Dict[str, Any], lock_held: bool = False) -> bool:
        """Apply live parameter updates while flat, or live SL/target updates on open positions."""
        async with (nullcontext() if lock_held else self._lock):
            ctx = self.ctx
            if not ctx or ctx.pending or ctx.untracked_position:
                return False
            if ctx.positions:
                if self._manual_entry_lock or self._health_entry_lock:
                    return False
                return await self._apply_live_risk_to_open_positions(ctx, params)

            if not ctx.broker_ready:
                if ctx.skip_reason and ctx.skip_reason.startswith("No spot-index definition"):
                    ctx.skip_reason = None
                    ctx.last_prepare_attempt = None
                return False

            if not ctx.params:
                ctx.params = dict(self.get_params())

            old_exchange = str(ctx.prepared_exchange or ctx.params.get("exchange") or "NFO").upper()
            old_underlying = str(ctx.prepared_underlying or ctx.params.get("underlying") or "NIFTY").upper()
            new_exchange = str(params.get("exchange") or old_exchange).upper()
            new_underlying = str(params.get("underlying") or old_underlying).upper()

            exchange_changed = new_exchange != old_exchange
            underlying_changed = new_underlying != old_underlying

            if (exchange_changed or underlying_changed) and self.guard.trades_today == 0:
                instruments = await self.broker.get_instruments(new_exchange)
                if not instruments:
                    self.log(
                        "ERROR",
                        "BROKER",
                        "NO_INSTRUMENTS",
                        f"Could not reload {new_exchange} instruments during live update; keeping {old_exchange}.",
                    )
                    return False
                spot = self.broker.get_spot_instrument(new_underlying)
                if spot is None:
                    self.log(
                        "ERROR",
                        "STRATEGY",
                        "NO_SPOT_INSTRUMENT",
                        f"No spot-index definition for {new_underlying}; keeping {old_underlying}.",
                    )
                    return False

                ctx.instruments = instruments
                ctx.by_symbol = {i.tradingsymbol: i for i in instruments}
                ctx.spot = spot
                ctx.prepared_exchange = new_exchange
                ctx.prepared_underlying = new_underlying
                ctx.params["exchange"] = new_exchange
                ctx.params["underlying"] = new_underlying

                if underlying_changed:
                    ctx.open_captured = False
                    ctx.spot_open = None
                    ctx.window_reference = None
                    ctx.saved_aborts.clear()
                    self.state["window_reference"] = None
                    ctx.slot_insts = {}
                    ctx.opened = set()
                    self.selector = None
                    self.state["spot_open"] = None
                    self.state["spot_price"] = None
                    self.state["bias"] = "NEUTRAL"
                    self.state["bias_rationale"] = f"Reloading spot & market open for {new_underlying}"
                    self.state["pool"] = None
                    await self._reconcile_stream([spot])

                self.log(
                    "INFO",
                    "FSM",
                    "INSTRUMENTS_RELOADED",
                    f"Reloaded {len(instruments)} {new_exchange} instruments live; spot = {spot.tradingsymbol}",
                )

            for key in (
                "lots",
                "stop_loss_points",
                "target_points",
                "reference_ce_avg",
                "reference_pe_avg",
                "strike_step",
            ):
                if key in params:
                    ctx.params[key] = params[key]

            self.log(
                "INFO",
                "STRATEGY",
                "LIVE_PARAMS_UPDATED",
                f"exchange={ctx.params.get('exchange')} underlying={ctx.params.get('underlying')} "
                f"step={ctx.params.get('strike_step')} lots={ctx.params.get('lots')} "
                f"sl={ctx.params.get('stop_loss_points')} target={ctx.params.get('target_points')} "
                f"window={self.arbiter.window_start}-{self.arbiter.window_end}",
            )
            await self._publish()
            return True

    def configure_lease(self, lease_key: str, owner_id: str, fencing_token: int) -> None:
        self._lease_owned = True
        self._lease_owner_id = owner_id
        self._fencing_token = fencing_token

        async def validate() -> bool:
            if not self._lease_owned:
                return False
            from src.storage.safety import validate_engine_lease
            valid = await validate_engine_lease(
                self.session_factory, lease_key, owner_id, fencing_token)
            if not valid:
                self._lease_owned = False
                self._health_entry_lock = True
                self._manual_entry_lock = True
                self._reconciliation_status = "LEASE_LOST"
                self._message = "Trading locked: engine lease lost"
            return valid

        self.om.configure_lease(validate)

    # =================================================================== lifecycle
    async def initialize(self) -> None:
        from src.storage.session import init_db
        await init_db()
        self.fsm.transition_to(BotState.RECONCILING, reason="Startup")
        self.fsm.transition_to(BotState.WAITING_FOR_INPUT, reason="Ready for daily parameters")
        self._initialized = True
        await self._publish()

    async def run_forever(self) -> None:
        self._running = True
        self._started_at = self.clock.now()
        real_clock = isinstance(self.clock, RealClock)
        while self._running:
            started = monotonic_time.monotonic()
            await self.step()
            if self._running:
                if real_clock:
                    elapsed = monotonic_time.monotonic() - started
                    sleep_for = max(0.05, float(self.poll_interval) - elapsed)
                else:
                    sleep_for = self.poll_interval
                await self.clock.sleep(sleep_for)

    def stop(self) -> None:
        self._running = False

    async def step(self) -> None:
        async with self._lock:
            now = self.clock.now()
            started = monotonic_time.perf_counter()
            self._last_cycle_started_at = now
            try:
                await self._step(now)
                self._last_successful_cycle_at = self.clock.now()
                self._consecutive_cycle_failures = 0
                self._last_cycle_error = None
            except Exception as exc:  # preserve loop for diagnostics, but fail closed on entries
                self._consecutive_cycle_failures += 1
                self._total_cycle_failures += 1
                self._last_cycle_error = f"{type(exc).__name__}: {exc}"[:500]
                if self._consecutive_cycle_failures >= 3:
                    self._health_entry_lock = True
                if (isinstance(self.selector, PairedSelector) and self.guard.state.value == "ENTRY_PENDING"
                        and self.ctx and self.ctx.pending is None):
                    self._manual_entry_lock = True
                    self.log("CRITICAL", "EXECUTION", "ENTRY_OUTCOME_UNKNOWN", "Entry processing failed after a signal claim; entries locked pending reconciliation.")
                logger.exception("Engine step failed (consecutive=%d)", self._consecutive_cycle_failures)
                self.log("ERROR", "ENGINE", "STEP_FAILED", self._last_cycle_error)
            finally:
                self._last_cycle_completed_at = self.clock.now()
                self._last_cycle_duration_ms = round((monotonic_time.perf_counter() - started) * 1000, 2)
                await self._publish()

    def health_snapshot(self) -> Dict[str, Any]:
        now = self.clock.now()
        last = self._last_cycle_completed_at
        started = self._last_cycle_started_at
        cycle_age = (now - last).total_seconds() if last else None
        start_age = (now - started).total_seconds() if started else None
        max_age = max(10.0, float(self.poll_interval) * 5.0)
        starting_grace = bool(
            last is None
            and self._consecutive_cycle_failures == 0
            and start_age is not None
            and 0 <= start_age <= 90.0
        )
        loop_healthy = bool(
            self._running
            and ((last is not None and cycle_age is not None and 0 <= cycle_age <= max_age) or starting_grace)
        )
        feed_required = bool(self.ctx and self.ctx.prepared and (self.ctx.positions or self.ctx.pending or self.ctx.open_captured))
        required_symbols = [inst.tradingsymbol for inst in self._poll_set()] if feed_required else []
        feed_healthy = not self.feed.stale_symbols(required_symbols) if feed_required else True
        global_reasons = []
        if self.settings.TRADE_MODE != "PAPER": global_reasons.append("Revised strategy requires paper mode")
        if self.ctx and self.ctx.skip_reason: global_reasons.append(self.ctx.skip_reason)
        if last is None or not loop_healthy or self._consecutive_cycle_failures >= 3: global_reasons.append("Engine loop is not healthy")
        if self._health_entry_lock or self._manual_entry_lock: global_reasons.append("Entry safety lock active")
        if not self._lease_owned: global_reasons.append("Engine lease is unavailable")
        if self._reconciliation_status not in {"RECONCILED_FLAT", "RECONCILED_TRACKED"}: global_reasons.append(f"Reconciliation: {self._reconciliation_status}")
        if self.ctx and self.ctx.untracked_position: global_reasons.append("Unreconciled position")
        if self.paused: global_reasons.append("Bot is paused")
        if self.killed or self._kill_switch_sealed: global_reasons.append("Kill switch active")
        if self.ctx and (self.ctx.pending or self.ctx.positions): global_reasons.append("Order or position is active")
        if self.guard.window_traded or self.arbiter.is_sealed: global_reasons.append("Window already traded or closed")
        if self.ctx:
            guard_decision = self.guard.can_enter(now)
            if not guard_decision.allowed and guard_decision.reason not in global_reasons:
                global_reasons.append(guard_decision.reason)
        pair_ready, pair_problems = [], []
        spot_healthy = True
        if isinstance(self.selector, PairedSelector) and self.ctx and self.ctx.open_captured:
            spot = self._latest_quotes.get(self.ctx.spot.tradingsymbol) if self.ctx.spot else None
            spot_healthy, pair_ready, pair_problems = self.selector.pair_readiness(
                spot, self._latest_quotes, now, self.settings.system.stale_feed_timeout_seconds)
            if not spot_healthy: global_reasons.extend(pair_problems)
        elif feed_required and not feed_healthy:
            global_reasons.append("Required market data unavailable")
        if global_reasons:
            readiness = "LOCKED"
            readiness_reasons = global_reasons
        elif isinstance(self.selector, PairedSelector) and not self.arbiter.is_within_window(now.strftime("%H:%M:%S")):
            readiness = "WAITING"
            readiness_reasons = ["Outside the configured entry window"]
        elif isinstance(self.selector, PairedSelector) and self.ctx and self.ctx.open_captured:
            readiness = "READY" if pair_ready and not pair_problems else "PARTIAL" if pair_ready else "WAITING"
            readiness_reasons = pair_problems if pair_problems else ["All configured pairs have usable quotes"]
        else:
            readiness = "WAITING"
            readiness_reasons = ["Waiting for the window reference and paired quotes"]
        trading_ready = readiness in {"READY", "PARTIAL"}
        return {
            "running": self._running, "loop_healthy": loop_healthy,
            "last_cycle_started_at": self._last_cycle_started_at.isoformat() if self._last_cycle_started_at else None,
            "last_cycle_completed_at": last.isoformat() if last else None,
            "last_successful_cycle_at": self._last_successful_cycle_at.isoformat() if self._last_successful_cycle_at else None,
            "cycle_age_seconds": round(cycle_age, 3) if cycle_age is not None else None,
            "cycle_duration_ms": self._last_cycle_duration_ms,
            "broker_latency_ms": self._last_broker_latency_ms,
            "consecutive_failures": self._consecutive_cycle_failures,
            "total_failures": self._total_cycle_failures,
            "last_error_type": self._last_cycle_error.split(":", 1)[0] if self._last_cycle_error else None,
            "entry_lock": bool(self._health_entry_lock or self._manual_entry_lock), "manual_entry_lock": self._manual_entry_lock, "feed_healthy": feed_healthy,
            "feed_required": feed_required, "reconciliation": self._reconciliation_status,
            "lease_owned": self._lease_owned,
            "lease_owner_id": self._lease_owner_id,
            "fencing_token": self._fencing_token,
            "trading_ready": trading_ready,
            "readiness": readiness, "readiness_reasons": readiness_reasons,
            "ready_pair_offsets": pair_ready,
        }

    # =================================================================== main step
    async def _step(self, now: datetime) -> None:
        if self.ctx is None or self.ctx.date != now.date():
            await self._new_day(now)
        ctx = self.ctx

        if self.killed:                                   # no entries; continuously reconcile/cancel/flatten
            if ctx.pending:
                await self._cancel_pending_for_kill(now)
            for open_position in list(ctx.positions.values()):
                await self._exit(now, "KILL_SWITCH", open_position)
            return
        if not ctx.trading_day:
            self._message = "Exchange holiday / weekend - idle"
            return

        sched = self.settings.schedule
        t = now.time()
        auth_t, open_t = _t(sched.broker_auth_time), _t(sched.market_open_time)
        sq_t, eod_t = _t(sched.auto_square_off_time), _t(sched.eod_backup_time)
        window_end_t = _t(self.arbiter.window_end)

        if t >= eod_t:
            await self._eod(now)
            return
        if ctx.skip_reason and not ctx.positions and not ctx.pending:
            self._message = ctx.skip_reason
            return

        if not ctx.prepared:
            needed = t <= window_end_t or ctx.adopt_expected
            if not needed:
                ctx.skip_reason = "Started after the trigger window - no session today"
                return
            if t < auth_t:
                self._message = f"Waiting for {sched.broker_auth_time} broker login"
                return
            await self._prepare(now)
            if not ctx.prepared:
                return

        quotes = await self._poll(now)
        # Polling can take long enough to cross the window boundary.
        now = self.clock.now()
        t = now.time()
        if ctx.pending:
            await self._manage_pending_entry(now)
        now = self.clock.now()
        t = now.time()
        for recovered_position in list(ctx.positions.values()):
            await self._manage_position(now, quotes, sq_t, recovered_position)

        if t < open_t and not ctx.positions:
            self._message = f"Waiting for market open {sched.market_open_time}"
            return
        market_open_at = datetime.combine(now.date(), open_t, tzinfo=IST)
        if open_t <= t < window_end_t and ctx.spot and ctx.spot_open is None:
            spot_quote = quotes.get(ctx.spot.tradingsymbol)
            if spot_quote and spot_quote.open and spot_quote.open > 0 and (
                spot_quote.observed_at is None or spot_quote.observed_at >= market_open_at
            ):
                async with self.session_factory() as sess:
                    await MarketOpenRepository.save(sess, now.date().isoformat(), now, spot_quote.open,
                                                    "PENDING", f"Official session open {spot_quote.open}")
                ctx.spot_open = spot_quote.open
                self.state["spot_open"] = float(spot_quote.open)
        if not ctx.open_captured and (not ctx.positions or open_t <= t < window_end_t):
            if t >= window_end_t:
                ctx.skip_reason = (
                    "Saved market open restored; trigger window has ended"
                    if self.state.get("spot_open") is not None
                    else "Market open could not be captured inside the trigger window"
                )
                return
            await self._capture_open(now, quotes)
            if not ctx.open_captured:
                return

        if (self.selector and ctx.spot and ctx.spot.tradingsymbol in quotes
                and self.arbiter.is_within_window(now.strftime("%H:%M:%S"))):
            await self._observe_spot(quotes[ctx.spot.tradingsymbol])
        if isinstance(self.selector, PairedSelector) and quotes and (ctx.positions or ctx.pending or self.guard.window_traded):
            self.selector.refresh_display_quotes(quotes)
        if self.fsm.current_state == BotState.EVALUATING_TRIGGERS and self.selector and not self.paused and not ctx.pending and not ctx.positions and not ctx.untracked_position and not self._health_entry_lock and not self._manual_entry_lock:
            if self.guard.window_traded or self.arbiter.is_sealed:
                self.arbiter.seal_window()
                self.fsm.transition_to(BotState.MONITORING_EOD, reason="Current trigger window already traded")
            elif t < window_end_t:
                self._message = (
                    f"Waiting for trigger window {self.arbiter.window_start}-{self.arbiter.window_end}"
                    if t < _t(self.arbiter.window_start)
                    else "Evaluating strike pool"
                )
                await self._evaluate(now, quotes)
            elif self.fsm.current_state == BotState.EVALUATING_TRIGGERS:
                self.arbiter.seal_window()
                self.fsm.transition_to(BotState.MONITORING_EOD, reason="Trigger window ended without a trade")
                self.log("INFO", "STRATEGY", "WINDOW_CLOSED", "Trigger window ended; no further entries for this window.")
        if self.paused:
            self._message = "PAUSED by operator (open positions are still managed)"

    # =================================================================== day roll
    async def _new_day(self, now: datetime) -> None:
        d = now.date()
        params = self.get_params()
        w_start = params.get("trigger_window_start", self.settings.schedule.trigger_window_start)
        w_end = params.get("trigger_window_end", self.settings.schedule.trigger_window_end)
        async with self.session_factory() as s:
            try:
                from src.storage.retention import purge_old_history
                purged = await purge_old_history(s, now=now)
                total_purged = sum(purged.values())
                if total_purged > 0:
                    logger.info("15-day retention cleanup removed %d old records: %s", total_purged, purged)
            except Exception as exc:
                logger.warning("15-day retention cleanup skipped: %s", exc)
            entries = await OrderRepository.count_entry_orders(s, d.isoformat())
            open_rows = await PositionRepository.get_open_all(s)
            window_traded = await OrderRepository.has_entry_for_window(s, d.isoformat(), w_start, w_end)
            prior_entries = await OrderRepository.list_entry_orders_for_date(s, d.isoformat())
            saved_open = await MarketOpenRepository.get(s, d.isoformat())

        last_cutoff: Optional[int] = None
        for o in prior_entries:
            if o.status == "CANCELLED" and int(o.filled_quantity or 0) == 0:
                continue
            if o.submitted_at is not None:
                sub_utc = o.submitted_at if o.submitted_at.tzinfo else o.submitted_at.replace(tzinfo=timezone.utc)
                sub = sub_utc.astimezone(IST)
                sec = RaceArbiter._to_seconds(sub.strftime("%H:%M:%S"))
                cutoff = RaceArbiter._to_seconds(o.trigger_window_end) - 1 if o.trigger_window_end else sec
                last_cutoff = max(last_cutoff or 0, cutoff)

        nxt = {BotState.MONITORING_EOD: BotState.ARCHIVING_AND_BACKUP, BotState.ARCHIVING_AND_BACKUP: BotState.SYSTEM_IDLE,
               BotState.SYSTEM_IDLE: BotState.WAITING_FOR_INPUT}
        if not self.killed:
            for _ in range(4):
                cur = self.fsm.current_state
                if cur in nxt:
                    self.fsm.transition_to(nxt[cur], reason="New trading day")
        self.ctx = DayContext(d, is_trading_day(d))
        self.selector = None
        # Restore for display only: a saved open must not bypass session setup,
        # instrument resolution, the trigger window, or reconciliation.
        self.state["spot_open"] = float(saved_open.spot_open) if saved_open and saved_open.spot_open > 0 else None
        self.state["spot_price"] = None
        self.state["bias"] = "NEUTRAL"
        self.state["bias_rationale"] = "Waiting for the market open"
        self.state["pool"] = None
        self.arbiter.reset_for_new_day()
        self.guard.max_trades_per_day = self.settings.risk.max_trades_per_day
        self.state["window_reference"] = None
        self.guard.reset_for_new_day()
        self._kill_switch_sealed = False
        self._last_trade_cutoff_sec = last_cutoff
        self.paused = False
        self.arbiter.set_window(w_start, w_end)
        # a restart must never create a second entry in an already-traded window
        self.guard.seed(entries, position_open=bool(open_rows), window_traded=window_traded)
        # Always perform broker reconciliation on process/day startup, even after the
        # entry window. An untracked broker position/order must never be skipped because
        # the bot started late. The trigger window still independently blocks new entries.
        self.ctx.adopt_expected = True
        if self.ctx.trading_day:
            self.log("INFO", "FSM", "NEW_TRADING_DAY", f"{d.isoformat()} | entries already today: {entries} | open positions: {len(open_rows)}")
        else:
            self.log("INFO", "FSM", "NON_TRADING_DAY", f"{d.isoformat()} is a weekend or NSE holiday.")

    # =================================================================== prepare (login, instruments, reconcile)
    async def _prepare(self, now: datetime) -> None:
        ctx = self.ctx
        if not ctx.broker_ready:
            if ctx.last_prepare_attempt and (now - ctx.last_prepare_attempt).total_seconds() < 30:
                return
            ctx.last_prepare_attempt = now
            self._advance(BotState.PREPARING_SESSION)
            params = dict(self.get_params())
            self._message = "Logging in to broker"
            if not await self.broker.authenticate():
                self._message = "Broker login FAILED - retrying every 30s"
                self.log("CRITICAL", "BROKER", "AUTH_FAILED", "Broker authentication failed (paper mode also needs live market-data credentials).")
                await self._notify("TradeBot: broker authentication FAILED")
                return
            exchange = params.get("exchange", "NFO")
            instruments = await self.broker.get_instruments(exchange)
            if not instruments:
                self._message = "Instrument master unavailable - retrying"
                self.log("CRITICAL", "BROKER", "NO_INSTRUMENTS", f"Could not load {exchange} instruments.")
                return
            spot = self.broker.get_spot_instrument(params.get("underlying", "NIFTY"))
            if spot is None:
                ctx.skip_reason = f"No spot-index definition for {params.get('underlying')} - cannot capture market open"
                self.log("CRITICAL", "STRATEGY", "NO_SPOT_INSTRUMENT", ctx.skip_reason)
                return

            ctx.instruments = instruments
            ctx.by_symbol = {i.tradingsymbol: i for i in instruments}
            ctx.spot = spot
            ctx.prepared_exchange = str(exchange).upper()
            ctx.prepared_underlying = str(params.get("underlying", "NIFTY")).upper()
            if not ctx.params:
                ctx.params = dict(params)
            await self._reconcile(now)
            self._advance(BotState.CONNECTING_FEED)
            ctx.broker_ready = True

        probe = await self.broker.get_quotes([ctx.spot])
        if ctx.spot.tradingsymbol not in probe:
            self._message = "Market data not available yet - retrying"
            if not ctx.last_quote_warn_at or (now - ctx.last_quote_warn_at).total_seconds() >= 30:
                ctx.last_quote_warn_at = now
                self.log("WARNING", "FEED", "NO_QUOTE", "Spot quote unavailable; retrying.")
            return
        self._advance(BotState.WAITING_MARKET_OPEN)
        ctx.prepared = True
        self._message = "Session prepared"
        self.log("INFO", "FSM", "SESSION_PREPARED", f"{len(ctx.instruments)} {self._exchange()} instruments loaded; spot = {ctx.spot.tradingsymbol}")

    async def _reconcile(self, now: datetime) -> None:
        ctx = self.ctx
        params = self.get_params()
        try:
            async with self.session_factory() as s:
                rec = await self.reconciler.reconcile(s, now.date().isoformat(), params.get("underlying", "NIFTY"), self.settings.TRADE_MODE)
                self._reconciliation_status = rec.get("status", "UNKNOWN")
                status = rec["status"]
                w_start = params.get("trigger_window_start", self.arbiter.window_start)
                w_end = params.get("trigger_window_end", self.arbiter.window_end)
                window_traded = await OrderRepository.has_entry_for_window(s, now.date().isoformat(), w_start, w_end)
                self.log("INFO", "RECON", "RECONCILED", f"status={status} entries_today={rec['entries_today']}")
                if status == "RECONCILED_TRACKED" and rec["db_positions"] and len(rec["db_positions"]) == len(rec["broker_positions"]):
                    broker_by_key = {(bp.exchange.upper(), bp.tradingsymbol.upper()): bp for bp in rec["broker_positions"]}
                    for row in rec["db_positions"]:
                        key = (str(row.exchange or "NFO").upper(), row.symbol.upper())
                        bp = broker_by_key.get(key)
                        if bp is None:
                            raise RuntimeError(f"Broker position missing for persisted position {row.symbol}")
                        inst = ctx.by_symbol.get(row.symbol)
                        if inst is None:
                            raise RuntimeError(f"Open position {row.symbol} missing from instrument master")
                        risk = self._make_risk(D(row.entry_price), row.quantity, params)
                        risk.current_stop_loss, risk.target_price = D(row.current_stop_loss), D(row.target_price)
                        risk.highest_ltp_seen = D(row.highest_ltp_seen)
                        risk.is_trailing_active = risk.current_stop_loss > D(row.entry_price) - risk.stop_loss_points
                        sl_row = await OrderRepository.find_open_sl(s, row.trading_date, row.symbol)
                        if sl_row and sl_row.trigger_price is not None:
                            risk.exchange_stop_loss = D(sl_row.trigger_price)
                        elif sl_row is not None:
                            risk.exchange_stop_loss = risk.current_stop_loss
                        sl = PlacedOrder(sl_row.broker_order_id, sl_row.id, BrokerOrderStatus.TRIGGER_PENDING) if sl_row and sl_row.broker_order_id else None
                        entry_order = await s.get(Order, row.entry_order_id) if row.entry_order_id else None
                        recovered_window_end = (entry_order.trigger_window_end if entry_order and entry_order.trigger_window_end
                                                else self.arbiter.window_end)
                        trade_date = date.fromisoformat(row.trading_date)
                        deadline = datetime.combine(trade_date, _t(recovered_window_end), tzinfo=IST)
                        pos = ActivePosition(row.id, inst, row.quantity, D(row.entry_price), row.entry_time, risk,
                                             entry_ref=row.id, initial_qty=int(row.initial_quantity or row.quantity),
                                             sl_order=sl, last_ltp=D(bp.last_price), window_end_at=deadline)
                        ctx.positions[row.id] = pos
                        if sl is None:
                            await self._restore_sl(s, now, pos, self._exchange())
                            if pos.sl_order is None:
                                ctx.untracked_position = True
                                self.log("CRITICAL", "RISK", "RECOVERY_SL_NOT_CONFIRMED",
                                         f"{row.symbol}: position recovered but protective SL could not be confirmed; entries remain locked.")
                        ctx.slot_insts[inst.tradingsymbol] = inst
                        self.log("WARNING", "RECON", "POSITION_ADOPTED",
                                 f"{row.symbol} qty={row.quantity} @ {row.entry_price}")
                    ctx.params = dict(params)
                    self.guard.seed(rec["entries_today"], position_open=bool(ctx.positions), window_traded=True)
                    if self.fsm.current_state != BotState.POSITION_ACTIVE:
                        self._advance(BotState.EVALUATING_TRIGGERS)
                        self.fsm.transition_to(BotState.ORDER_SUBMITTED, reason="Adopting recovered positions")
                        self.fsm.transition_to(BotState.POSITION_ACTIVE, reason="Recovered positions adopted")
                elif status == "RECONCILED_FLAT":
                    self.guard.seed(rec["entries_today"], position_open=False, window_traded=window_traded)
                else:
                    # Any multi-position or broker/DB mismatch is a hard entry lock.
                    ctx.untracked_position = True
                    self.guard.seed(rec["entries_today"], position_open=True, window_traded=True)
                    self.log("CRITICAL", "RECON", "RECONCILIATION_MISMATCH",
                             f"Manual reconciliation required: {status}; bot entries disabled.")
                    await self._notify("TradeBot: broker/database position mismatch. Automated entries disabled; reconcile manually.")
        except Exception as exc:
            # Fail closed: position API outage is not a flat account.
            self._reconciliation_status = "FAILED"
            ctx.untracked_position = True
            self.guard.seed(0, position_open=True, window_traded=True)
            self.log("CRITICAL", "RECON", "BROKER_STATE_UNKNOWN", f"Cannot reconcile broker state; entries disabled: {exc}")
            await self._notify("TradeBot: broker position state unavailable. Trading disabled pending reconciliation.")
        ctx.adopt_expected = False

    def pair_edits_blocked(self):
        ctx = self.ctx
        return (self._manual_entry_lock or self._health_entry_lock or
                (ctx and (ctx.pending or ctx.positions or ctx.untracked_position)))

    def risk_edits_allowed(self) -> bool:
        ctx = self.ctx
        return bool(
            ctx
            and not self._manual_entry_lock
            and not self._health_entry_lock
            and not ctx.pending
            and not ctx.untracked_position
        )

    async def _apply_live_risk_to_open_positions(self, ctx: DayContext, params: Dict[str, Any]) -> bool:
        try:
            new_sl_pts = D(str(params.get("stop_loss_points", 0)))
            new_target_pts = D(str(params.get("target_points", 0)))
        except Exception:
            return False
        if new_sl_pts <= 0 or new_target_pts <= 0:
            return False

        if not ctx.params:
            ctx.params = dict(self.get_params())
        ctx.params["stop_loss_points"] = float(new_sl_pts)
        ctx.params["target_points"] = float(new_target_pts)
        if "lots" in params:
            try:
                new_lots = int(params["lots"])
                if new_lots >= 1:
                    ctx.params["lots"] = new_lots
            except Exception:
                pass

        now = datetime.now(IST)
        updated_any = False
        for pos in list(ctx.positions.values()):
            if pos.exiting:
                continue
            changed, new_sl, new_target = pos.risk.update_limits(new_sl_pts, new_target_pts)
            if not changed:
                continue
            updated_any = True
            async with self.session_factory() as s:
                await PositionRepository.update_risk(
                    s, pos.db_id, new_sl, pos.risk.highest_ltp_seen, target_price=new_target
                )
                if pos.sl_order is not None and new_sl != pos.risk.exchange_stop_loss:
                    if await self.om.modify_exchange_stop_loss(s, pos.sl_order, new_sl, tick=pos.instrument.tick_size):
                        pos.risk.exchange_stop_loss = new_sl
                    else:
                        cancelled = await self.om.cancel(s, pos.sl_order)
                        old_status = await self.om.sync_order(s, pos.sl_order, now)
                        if cancelled and old_status.status in (BrokerOrderStatus.CANCELLED, BrokerOrderStatus.REJECTED):
                            pos.sl_order = await self.om.place_exchange_stop_loss(
                                s, now.date().isoformat(), pos.entry_ref, pos.symbol, pos.qty, new_sl,
                                self._exchange(), tick=pos.instrument.tick_size,
                            )
                            if pos.sl_order is not None:
                                pos.risk.exchange_stop_loss = new_sl
                            else:
                                self.log("CRITICAL", "RISK", "SL_REPLACE_FAILED",
                                         f"{pos.symbol}: could not move exchange SL to {new_sl}; software SL only.")
                        else:
                            self.log("WARNING", "RISK", "SL_MODIFY_FAILED",
                                     f"{pos.symbol}: exchange SL modify failed; software SL updated to {new_sl}.")
            self.log(
                "INFO",
                "RISK",
                "LIVE_RISK_UPDATED",
                f"{pos.symbol}: SL -> {new_sl} ({new_sl_pts} pts) | target -> {new_target} ({new_target_pts} pts)",
            )
        if updated_any:
            await self._publish()
        return True

    async def apply_strike_pool(self, config: StrikePoolConfig, publish=None, lock_held: bool = False,
                                window_reference: Optional[Decimal] = None) -> None:
        """Atomically apply a new CE/PE pool while the engine is running.

        The session-open baseline and entry guard are retained unless an explicit
        manual `window_reference` override is supplied. Condition counters are
        intentionally reset for the new configuration; existing/pending positions keep
        their original InstrumentInfo and continue to be polled/managed.
        """
        async with (nullcontext() if lock_held else self._lock):
            config = copy.deepcopy(config)
            config.strategy_version = "paired_v1"
            if self.settings.TRADE_MODE != "PAPER":
                raise ValueError("Strategy changes require paper mode pending client approval")
            errors, _ = config.validate(int(self.get_params().get("strike_step", 50)))
            if errors:
                raise ValueError("Invalid strike pool: " + "; ".join(errors))
            ctx = self.ctx
            if "paired_v1" in (config.strategy_version, self.get_pool().strategy_version):
                if config.strategy_version == "paired_v1" and self.settings.TRADE_MODE != "PAPER":
                    raise ValueError("Paired strategy requires paper mode")
                if self.pair_edits_blocked():
                    raise ValueError("Resolve pending orders, positions and safety locks before editing the paired pool")
            if window_reference is not None and ctx:
                ref = Decimal(str(window_reference))
                if ref <= 0:
                    raise ValueError("window_reference must be greater than zero")
                async with self.session_factory() as sess:
                    key = self._window_key()
                    row = await sess.get(TradingWindowState, key)
                    if row is None:
                        sess.add(TradingWindowState(**key, reference=ref))
                    else:
                        row.reference = ref
                    await sess.commit()
                ctx.window_reference = ref
                self.state["window_reference"] = float(ref)
                if ctx.skip_reason in (
                    "Missed opening quote for this trading window",
                    "Window reference unavailable: waiting for verified opening quote",
                ):
                    ctx.skip_reason = None
                self.log("INFO", "STRATEGY", "WINDOW_REFERENCE_MANUAL",
                         f"Manual window reference {ref} applied for {self.arbiter.window_start}-{self.arbiter.window_end}")
            if not ctx or not ctx.prepared or (window_reference is None and (not ctx.open_captured or not self.selector)):
                if publish:
                    await publish()
                if ctx and ctx.skip_reason and ctx.skip_reason.startswith("Strike pool invalid:"):
                    ctx.skip_reason = None
                    self.selector = None
                await self._publish()
                return
            if ctx.window_reference is None:
                raise RuntimeError("Cannot apply live strike changes: captured market-open baseline is missing")
            if not ctx.params:
                ctx.params = dict(self.get_params())
            # Build a replacement selector before mutating live state. If resolution fails,
            # the old selector and subscriptions remain untouched.
            selector_type = PairedSelector if config.strategy_version == "paired_v1" else MultiStrikeSelector
            replacement = selector_type(
                copy.deepcopy(config), self.arbiter, self.guard,
                underlying=ctx.params.get("underlying", "NIFTY"),
                strike_step=int(ctx.params.get("strike_step", 50)),
            )
            previous_selector = self.selector
            slots = replacement.start_session(ctx.window_reference, ctx.instruments, ctx.date)
            if config.strategy_version == "legacy":
                replacement.aborted_sides.update(ctx.saved_aborts)
            # Preserve the day's already-awarded execution token across a live edit.
            replacement.winner_symbol = previous_selector.winner_symbol if previous_selector else None
            if not ctx.open_captured:
                ctx.open_captured = True
                self._advance(BotState.EVALUATING_TRIGGERS)
            new_instruments: Dict[str, InstrumentInfo] = {}
            for slot in slots:
                if slot.enabled and slot.resolved and slot.symbol in ctx.by_symbol:
                    new_instruments[slot.symbol] = ctx.by_symbol[slot.symbol]
            if ctx.pending:
                new_instruments[ctx.pending.instrument.tradingsymbol] = ctx.pending.instrument
            for active_position in ctx.positions.values():
                new_instruments[active_position.instrument.tradingsymbol] = active_position.instrument
            old_symbols = set(ctx.slot_insts)
            # Stage the full desired subscription set (including immutable open/pending
            # contracts) and ask the adapter to reconcile it before swapping strategy state.
            desired_by_key = {(i.exchange, str(i.instrument_token)): i for i in ([ctx.spot] if ctx.spot else []) + list(new_instruments.values())}
            await self._reconcile_stream(desired_by_key.values())
            if publish:
                try:
                    await publish()
                except Exception:
                    await self._reconcile_stream(self._poll_set())
                    raise
            # No await between subscription success and publishing the new selector.
            if isinstance(replacement, PairedSelector):
                market_open_at = datetime.combine(ctx.date, _t(self.settings.schedule.market_open_time), tzinfo=IST)
                replacement.epoch_start = max(self.clock.now(), market_open_at)
            self.selector = replacement
            ctx.slot_insts = new_instruments
            ctx.opened = set()
            self.state["strike_pool_revision"] = int(self.state.get("strike_pool_revision", 0)) + 1
            self.state["strike_pool_applied_at"] = self.clock.now().isoformat()
            self.log("INFO", "STRATEGY", "STRIKE_POOL_LIVE_APPLIED",
                     f"Revision {self.state['strike_pool_revision']} | removed={sorted(old_symbols-set(new_instruments))} | active={sorted(new_instruments)} | open/pending positions preserved={bool(ctx.positions or ctx.pending)}")
            await self._publish()

    # =================================================================== market data
    def _poll_set(self) -> List[InstrumentInfo]:
        ctx = self.ctx
        out = [ctx.spot] if ctx.spot else []
        out += list(ctx.slot_insts.values())
        # A pending or open trade remains subscribed even when its strike is removed
        # from the configurable pool. Position identity is immutable after entry.
        if ctx.pending:
            out.append(ctx.pending.instrument)
        out.extend(pos.instrument for pos in ctx.positions.values())
        unique = { (i.exchange, str(i.instrument_token)): i for i in out if i is not None }
        return list(unique.values())

    async def _poll(self, now: datetime) -> Dict[str, Quote]:
        ctx = self.ctx
        if self.fsm.current_state == BotState.MONITORING_EOD and not ctx.positions:
            self._latest_quotes = {}
            return {}
        broker_started = monotonic_time.perf_counter()
        quotes = await self.broker.get_quotes(self._poll_set())
        self._last_broker_latency_ms = round((monotonic_time.perf_counter() - broker_started) * 1000, 2)
        received = self.clock.now()
        timeout = self.settings.system.stale_feed_timeout_seconds
        spot_quote = quotes.get(ctx.spot.tradingsymbol) if ctx.spot else None
        if not spot_quote or spot_quote.ltp <= 0:
            self._window_quote_diagnostic = "spot quote missing or invalid"
        elif spot_quote.observed_at is None:
            self._window_quote_diagnostic = "spot quote has no usable broker timestamp"
        else:
            age = (received - spot_quote.observed_at).total_seconds()
            self._window_quote_diagnostic = (
                f"spot quote observed_at={spot_quote.observed_at.isoformat()}, "
                f"age={age:.3f}s, freshness_limit={timeout}s"
            )
        raw_quotes = quotes
        quotes = {sym: q for sym, q in quotes.items() if q.ltp > 0 and
                  (q.observed_at is None or 0 <= (received - q.observed_at).total_seconds() <= timeout)}
        if ctx.spot and self.arbiter.window_start != self.settings.schedule.market_open_time:
            spot = quotes.get(ctx.spot.tradingsymbol)
            if spot and spot.observed_at is None:
                quotes.pop(ctx.spot.tradingsymbol)
        diagnostics = getattr(getattr(self.broker, "data_source", None), "quote_diagnostics", None) if self.settings.TRADE_MODE == "PAPER" else None
        if diagnostics:
            try:
                requested_diagnostic_symbols = {inst.tradingsymbol for inst in self._poll_set()}
                for symbol in diagnostics.symbols:
                    if symbol not in requested_diagnostic_symbols:
                        continue
                    original = raw_quotes.get(symbol)
                    reason = None
                    if not original:
                        reason = "No normalized quote returned by adapter"
                    elif symbol not in quotes:
                        if original.observed_at:
                            age = (received - original.observed_at).total_seconds()
                            reason = f"Engine poll filtered quote: timestamp age {age:.3f}s; limit {timeout}s"
                        else:
                            reason = "Engine poll filtered invalid quote"
                    elif not original.observed_at:
                        reason = "Selector requires a broker timestamp"
                    previous = self.selector.last_seen.get(symbol) if isinstance(self.selector, PairedSelector) else None
                    diagnostics.decision(symbol, original, previous, reason, phase="engine_poll")
            except Exception as exc:
                logger.warning("Quote diagnostics skipped (%s)", type(exc).__name__)
        self._latest_quotes = quotes
        if quotes:
            for sym, q in quotes.items():
                self.feed.on_tick_received(sym, q.ltp)
                self.sink.record_tick(now, sym, q.ltp)
            await self.broker.on_market_data(quotes)
            if len(self.sink._buffer) > 20000:
                await asyncio.to_thread(self.sink.flush_to_disk, now.date().isoformat())
        requested = self._poll_set()
        missing_symbols = [inst.tradingsymbol for inst in requested if inst.tradingsymbol not in quotes]
        healthy = not missing_symbols and (self.feed.check_feed_health() if (quotes or self.feed.last_tick_time) else True)
        self.state["stale_feed"] = not healthy
        self.state["stale_symbols"] = missing_symbols
        self.state["last_quote_poll_at"] = now.isoformat()
        if not healthy and ctx.positions and not ctx.stale_alerted:
            ctx.stale_alerted = True
            details = []
            for symbol in missing_symbols:
                quote = raw_quotes.get(symbol)
                if quote is None:
                    reason = "missing"
                elif quote.ltp <= 0:
                    reason = "invalid price"
                elif quote.observed_at is None:
                    reason = "missing timestamp"
                else:
                    reason = f"timestamp age {(received - quote.observed_at).total_seconds():.1f}s"
                details.append(f"{symbol} ({reason})")
            mode = "Paper stop execution depends on fresh market data." if self.settings.TRADE_MODE.upper() == "PAPER" else "Check the broker protective stop."
            self.log("CRITICAL", "FEED", "STALE_FEED", f"Missing or stale quotes while a position is open: {', '.join(details) or 'feed unhealthy'}. {mode}")
            await self._notify("TradeBot: market data STALE with an open position")
        if healthy:
            ctx.stale_alerted = False
        if ctx.spot and ctx.spot.tradingsymbol in quotes:
            self.state["spot_price"] = float(quotes[ctx.spot.tradingsymbol].ltp)
        return quotes

    # =================================================================== open capture
    async def _capture_open(self, now: datetime, quotes: Dict[str, Quote]) -> None:
        ctx = self.ctx
        q = quotes.get(ctx.spot.tradingsymbol)
        start = datetime.combine(now.date(), _t(self.arbiter.window_start), tzinfo=IST)

        if now < start:
            self._message = f"Waiting for window start {self.arbiter.window_start}"
            return

        # Restore first. An end-time edit retains the same opening observation.
        async with self.session_factory() as sess:
            key = self._window_key()
            row = await sess.get(TradingWindowState, key)
            if row is None:
                if self.arbiter.window_start == self.settings.schedule.market_open_time:
                    reference = ctx.spot_open
                elif (q and q.observed_at and start <= q.observed_at
                      and (q.observed_at - start).total_seconds() <= self.settings.system.stale_feed_timeout_seconds):
                    # Judge the observation time, not when the engine finished processing it.
                    reference = q.ltp
                elif (now - start).total_seconds() > self.settings.system.stale_feed_timeout_seconds:
                    ctx.skip_reason = "Missed opening quote for this trading window"
                    self._message = ctx.skip_reason
                    self.log("WARNING", "STRATEGY", "WINDOW_REFERENCE_MISSED",
                             f"{ctx.skip_reason}; {getattr(self, '_window_quote_diagnostic', 'no quote diagnostics')}")
                    return
                else:
                    reference = None
                if reference is None:
                    self._message = "Window reference unavailable: waiting for verified opening quote"
                    return
                row = TradingWindowState(**key, reference=reference)
                sess.add(row)
                await sess.commit()
            ctx.window_reference = row.reference
            self.state["window_reference"] = float(row.reference)
            ctx.saved_aborts = {side for side, aborted in ((InstrumentSide.CE, row.ce_aborted),
                                                          (InstrumentSide.PE, row.pe_aborted)) if aborted}
        self._advance(BotState.CAPTURING_OPEN)
        ctx.params = dict(self.get_params())                 # frozen for the session
        pool = copy.deepcopy(self.get_pool())
        pool.strategy_version = "paired_v1"
        ctx.params.update(trigger_window_start=self.arbiter.window_start, trigger_window_end=self.arbiter.window_end)
        try:
            if self.settings.TRADE_MODE != "PAPER":
                raise ValueError("Paired strategy requires paper mode pending approval")
            selector_type = PairedSelector if pool.strategy_version == "paired_v1" else MultiStrikeSelector
            self.selector = selector_type(pool, self.arbiter, self.guard,
                                                underlying=ctx.params.get("underlying", "NIFTY"),
                                                strike_step=int(ctx.params.get("strike_step", 50)))
        except ValueError as exc:
            ctx.skip_reason = f"Strike pool invalid: {exc}"
            self.log("CRITICAL", "STRATEGY", "POOL_INVALID", ctx.skip_reason)
            return
        try:
            slots = self.selector.start_session(ctx.window_reference, ctx.instruments, now.date())
        except ValueError as exc:
            ctx.skip_reason = f"Strike pool invalid: {exc}"
            self.selector = None
            self.log("WARNING", "STRATEGY", "POOL_INVALID", ctx.skip_reason)
            return
        if isinstance(self.selector, PairedSelector):
            self.selector.epoch_start = start
        if pool.strategy_version == "legacy":
            self.selector.aborted_sides.update(ctx.saved_aborts)
        for s in slots:
            if not s.enabled:
                continue
            if s.resolved and s.symbol in ctx.by_symbol:
                ctx.slot_insts[s.symbol] = ctx.by_symbol[s.symbol]
            else:
                self.log("WARNING", "STRATEGY", "STRIKE_UNAVAILABLE", f"{s.side.value} {s.strike} has no listed contract; it will not trade.")
        await self._reconcile_stream(self._poll_set())
        if not self.guard.can_enter(now).allowed:            # restart after a trade in current window: stay sealed
            self.selector.restore_after_restart(
                self.guard.trades_today,
                self.guard.state.value == "POSITION_OPEN",
                self.guard.state.value == "ENTRY_PENDING",
                None,
                now,
                window_traded=self.guard.window_traded,
            )
            if ctx.positions and self.selector.winner_symbol is None:
                for pos in ctx.positions.values():
                    if pos.symbol in self.selector._by_symbol:
                        self.selector.winner_symbol = pos.symbol
                        break
        ctx.open_captured = True

        self._advance(BotState.EVALUATING_TRIGGERS)
        self.state["window_reference"] = float(ctx.window_reference)
        self.log("INFO", "STRATEGY", "OPEN_CAPTURED",
                 f"Window reference {ctx.window_reference} | CE strikes {[s.strike for s in pool.ce_slots]} | PE strikes {[s.strike for s in pool.pe_slots]}")

    def _window_key(self):
        return dict(trading_date=self.ctx.date.isoformat(), exchange=self.ctx.prepared_exchange,
                    underlying=self.ctx.prepared_underlying, window_start=self.arbiter.window_start)

    async def _observe_spot(self, quote):
        sel, ctx = self.selector, self.ctx
        sel.on_spot_tick(quote.ltp)
        new_aborts = sel.aborted_sides - ctx.saved_aborts
        if new_aborts:
            async with self.session_factory() as sess:
                row = await sess.get(TradingWindowState, self._window_key())
                row.ce_aborted = InstrumentSide.CE in sel.aborted_sides
                row.pe_aborted = InstrumentSide.PE in sel.aborted_sides
                await sess.commit()
            for side in new_aborts:
                levels = [sel.trigger_level(slot) for slot in sel.slots if slot.enabled and slot.side == side]
                boundary = max(levels) if side == InstrumentSide.CE else min(levels)
                self.log("WARNING", "STRATEGY", "SIDE_OVERSHOOT",
                         f"{side.value} entries aborted for this window: spot {quote.ltp} passed {boundary}")
            ctx.saved_aborts.update(new_aborts)

    # =================================================================== evaluation / entry
    async def _evaluate(self, now: datetime, quotes: Dict[str, Quote]) -> None:
        ctx, sel = self.ctx, self.selector
        spot_q = quotes.get(ctx.spot.tradingsymbol) if ctx.spot else None
        if self.settings.TRADE_MODE != "PAPER" or not isinstance(sel, PairedSelector):
            self._message = "Entry disabled: paired strategy requires paper mode and valid configuration"
            return
        if isinstance(sel, PairedSelector):
            if self.settings.TRADE_MODE != "PAPER":
                return
            diagnostics = getattr(getattr(self.broker, "data_source", None), "quote_diagnostics", None)
            previous = dict(sel.last_seen) if diagnostics else None
            signal = sel.evaluate_batch(spot_q, quotes, now, self.settings.system.stale_feed_timeout_seconds)
            if diagnostics:
                try:
                    for symbol in diagnostics.symbols:
                        status = sel._status.get(symbol, "Not evaluated")
                        reason = status if status.startswith(("Pair offset", "Waiting for fresh spot")) else None
                        diagnostics.decision(symbol, quotes.get(symbol), previous.get(symbol), reason, status)
                except Exception as exc:
                    logger.warning("Quote diagnostics skipped (%s)", type(exc).__name__)
            if not signal and sel.decision_reason != sel.last_logged_decision:
                sel.last_logged_decision = sel.decision_reason
                self.log("INFO", "STRATEGY", "PAIRED_WAITING",
                         f"paired_v1 window={self.arbiter.window_start}-{self.arbiter.window_end} "
                         f"reference={sel.window_reference} direction={sel.direction().value}: {sel.decision_reason}")
            if signal:
                slot = ctx.slot_insts[signal.symbol]
                async with self.session_factory() as session:
                    session.add(Signal(trading_date=now.date().isoformat(), generated_at=now,
                                       instrument=signal.instrument_side.value, trading_symbol=signal.symbol,
                                       trigger_ltp=signal.trigger_price, side="BUY", is_winning_signal=True,
                                       arbitration_note=f"paired_v1 average={sel.configured_average(signal.symbol)} "
                                                        f"strike={slot.strike} window={self.arbiter.window_start}"))
                    try:
                        await session.flush()
                    except Exception as exc:
                        try:
                            await session.rollback()
                        except Exception:
                            self._manual_entry_lock = True
                            self.log("CRITICAL", "EXECUTION", "SIGNAL_ROLLBACK_UNKNOWN", "Signal persistence failed and rollback could not be confirmed; entries locked.")
                            return
                        sel.on_entry_rejected(signal.symbol)
                        self.log("ERROR", "EXECUTION", "SIGNAL_PERSIST_FAILED", f"Signal was not submitted; setup reset ({type(exc).__name__}).")
                        return
                    try:
                        await session.commit()
                    except Exception:
                        try:
                            await session.rollback()
                        except Exception:
                            logger.exception("Signal transaction rollback failed")
                        self._manual_entry_lock = True
                        self.log("CRITICAL", "EXECUTION", "SIGNAL_COMMIT_UNKNOWN", "Signal commit outcome is uncertain; entries locked pending reconciliation.")
                        return
                self.log("INFO", "STRATEGY", "PAIRED_SIGNAL", signal.reason)
                await self._enter(now, signal, ctx.slot_insts[signal.symbol], quotes[signal.symbol])
            return
        if spot_q is None:
            sel.mark_feed_missing(list(ctx.slot_insts))
            self.log("WARNING", "FEED", "SPOT_QUOTE_MISSING", "Spot quote missing; strategy evaluation skipped for this cycle.")
            return

        required_symbols = [
            slot.symbol for slot in sel.slots
            if slot.enabled and slot.resolved and slot.symbol
        ]
        missing_symbols = [
            symbol for symbol in required_symbols
            if symbol not in quotes
            or (symbol not in ctx.opened and (quotes[symbol].open is None or quotes[symbol].open <= 0))
        ]
        if missing_symbols:
            sel.mark_feed_missing(missing_symbols)
            self._message = "Waiting for fresh quotes and official opens for all enabled strikes"
            return
        for sym, inst in ctx.slot_insts.items():
            q = quotes.get(sym)
            if q is None:
                continue
            if sym not in ctx.opened:
                if not q.open:
                    continue                                 # contract has not traded yet
                sel.on_option_open(sym, q.open)
                ctx.opened.add(sym)
            signal = sel.on_option_tick(sym, q.ltp, now)
            if signal:
                await self._enter(now, signal, inst, q)
                break

    def _diagnose_entry_revalidation(self, selector, quotes, reason, phase):
        diagnostics = getattr(getattr(self.broker, "data_source", None), "quote_diagnostics", None) if self.settings.TRADE_MODE == "PAPER" else None
        if diagnostics:
            try:
                for symbol in diagnostics.symbols:
                    if symbol in selector._by_symbol:
                        diagnostics.decision(symbol, quotes.get(symbol), selector.last_seen.get(symbol), reason,
                                             "Entry revalidation", phase=phase)
            except Exception as exc:
                logger.warning("Quote diagnostics skipped (%s)", type(exc).__name__)

    async def _enter(self, now: datetime, signal: ExecutionSignal, inst: InstrumentInfo, q: Quote) -> None:
        ctx, params = self.ctx, self.ctx.params
        claimed_signal = signal
        pre_dispatch = None
        dispatch_blocked_reason = None
        lots = int(params.get("lots", 1))
        qty = lots * inst.lot_size
        r = self.settings.risk
        async with self.session_factory() as s:
            day_pnl = await PositionRepository.realized_net_today(s, now.date().isoformat())
        reject = check_pre_trade(
            PreTradeRiskConfig(r.max_bid_ask_spread_points, r.min_market_depth_quantity, r.max_order_value_inr,
                               r.max_lots_cap, r.max_daily_loss_inr),
            bid=q.bid, ask=q.ask, depth_qty=q.depth_qty, order_value=q.ltp * qty, lots=lots, day_pnl=day_pnl)
        if reject:
            self.selector.on_entry_rejected(signal.symbol)
            self.log("WARNING", "RISK", "ENTRY_BLOCKED", f"{signal.symbol}: {reject.value}")
            return
        if isinstance(self.selector, PairedSelector):
            selector = self.selector
            selected = selector._by_symbol[signal.symbol]
            opposite_side = InstrumentSide.PE if selected.side == InstrumentSide.CE else InstrumentSide.CE
            opposite = selector.pairs[selected.offset_points][opposite_side]
            instruments = [ctx.spot, inst, ctx.slot_insts[opposite.symbol]]
            try:
                current = await self.broker.get_quotes(instruments)
                observed_now = self.clock.now()
                valid, reason = selector.validate_claim(signal, current.get(ctx.spot.tradingsymbol), current,
                                                        observed_now, self.settings.system.stale_feed_timeout_seconds)
            except Exception as exc:
                valid, reason = False, f"Quote revalidation failed ({type(exc).__name__})"
                current = {}
            if valid and (self.selector is not selector or ctx.pending or ctx.positions or ctx.untracked_position or
                          self.paused or self.killed or self._manual_entry_lock or self._health_entry_lock or
                          self.settings.TRADE_MODE != "PAPER" or self.guard.state.value != "ENTRY_PENDING"):
                valid, reason = False, "Entry state changed"
            if valid and not await self.om._validate_lease():
                valid, reason = False, "Engine lease is unavailable"
            if valid and not self.arbiter.is_within_window(self.clock.now().strftime("%H:%M:%S")):
                valid, reason = False, "Entry window ended"
            if valid:
                q = current[signal.symbol]
                reject = check_pre_trade(
                    PreTradeRiskConfig(r.max_bid_ask_spread_points, r.min_market_depth_quantity, r.max_order_value_inr,
                                       r.max_lots_cap, r.max_daily_loss_inr),
                    bid=q.bid, ask=q.ask, depth_qty=q.depth_qty, order_value=q.ltp * qty, lots=lots, day_pnl=day_pnl)
                if reject:
                    valid, reason = False, reject.value
            self._diagnose_entry_revalidation(selector, current, None if valid else reason, "entry_revalidation")
            if not valid:
                selector.on_entry_rejected(signal.symbol)
                self.log("WARNING", "STRATEGY", "SIGNAL_REVALIDATION_FAILED", f"{signal.symbol}: {reason}; setup reset")
                return
            async def pre_dispatch():
                nonlocal dispatch_blocked_reason
                try:
                    latest = await self.broker.get_quotes(instruments)
                    checked_at = self.clock.now()
                    ok, reason = selector.validate_claim(claimed_signal, latest.get(ctx.spot.tradingsymbol), latest,
                                                         checked_at, self.settings.system.stale_feed_timeout_seconds)
                    if ok and (self.selector is not selector or ctx.pending or ctx.positions or ctx.untracked_position or
                               self.paused or self.killed or self._manual_entry_lock or self._health_entry_lock or
                               self.settings.TRADE_MODE != "PAPER" or self.guard.state.value != "ENTRY_PENDING"):
                        ok, reason = False, "Entry state changed"
                    if ok:
                        fresh_quote = latest[claimed_signal.symbol]
                        risk_reject = check_pre_trade(
                            PreTradeRiskConfig(r.max_bid_ask_spread_points, r.min_market_depth_quantity,
                                               r.max_order_value_inr, r.max_lots_cap, r.max_daily_loss_inr),
                            bid=fresh_quote.bid, ask=fresh_quote.ask, depth_qty=fresh_quote.depth_qty,
                            order_value=max(fresh_quote.ltp, q.ltp) * qty, lots=lots, day_pnl=day_pnl)
                        if risk_reject:
                            ok, reason = False, risk_reject.value
                    if ok and not await self.om._validate_lease():
                        ok, reason = False, "Engine lease is unavailable"
                    final_now = self.clock.now()
                    if ok:
                        ok, reason = selector.validate_claim(claimed_signal, latest.get(ctx.spot.tradingsymbol), latest,
                                                             final_now, self.settings.system.stale_feed_timeout_seconds)
                    if ok and (final_now.date() != ctx.date or not self.arbiter.is_within_window(final_now.strftime("%H:%M:%S"))):
                        ok, reason = False, "Entry window ended"
                except Exception as exc:
                    ok, reason = False, f"Dispatch validation failed ({type(exc).__name__})"
                    latest = {}
                self._diagnose_entry_revalidation(selector, latest, None if ok else reason, "pre_dispatch")
                if not ok:
                    dispatch_blocked_reason = reason
                    self.log("WARNING", "STRATEGY", "SIGNAL_DISPATCH_BLOCKED", f"{claimed_signal.symbol}: {reason}")
                    return reason
                return None
            signal = ExecutionSignal(signal.instrument_side, signal.symbol, q.ltp, signal.timestamp, signal.reason)
        # Risk checks and database calls can cross the cutoff while awaiting I/O.
        if not self.arbiter.is_within_window(self.clock.now().strftime("%H:%M:%S")):
            self.selector.on_entry_rejected(signal.symbol)
            self.arbiter.seal_window()
            self.log("WARNING", "STRATEGY", "ENTRY_WINDOW_EXPIRED", "Entry suppressed because the window has ended.")
            return
        self.fsm.transition_to(BotState.ORDER_SUBMITTED, reason=f"Signal {signal.symbol}")
        self.log("INFO", "RACE_ARBITER", "SIGNAL_WON", f"{signal.symbol} @ {signal.trigger_price} | {signal.reason}")
        eo = self.settings.order_execution
        entry_trigger = max(signal.trigger_price, q.ask) if (q.ask is not None and q.ask > 0) else signal.trigger_price
        async with self.session_factory() as s:
            placed = await self.om.execute_entry(
                s, now.date().isoformat(), signal.symbol, qty, eo.order_type, entry_trigger,
                eo.limit_buffer_points, params.get("exchange", "NFO"), max_entries=self.guard.max_trades_per_day, tick=inst.tick_size,
                window_start=self.arbiter.window_start, window_end=self.arbiter.window_end,
                pre_dispatch=pre_dispatch)
        if placed is None:
            if self._manual_entry_lock:
                self.fsm.transition_to(BotState.EVALUATING_TRIGGERS, reason="Entry submission outcome unknown")
                await self._notify(f"TradeBot: entry outcome UNKNOWN for {signal.symbol}; reconciliation required")
                return
            if not self.arbiter.is_within_window(self.clock.now().strftime("%H:%M:%S")):
                self.selector.on_entry_rejected(signal.symbol)
                self.arbiter.seal_window()
                self.fsm.transition_to(BotState.MONITORING_EOD, reason="Entry window ended before submission")
                self.log("WARNING", "EXECUTION", "ENTRY_WINDOW_EXPIRED", f"{signal.symbol}: no further entry attempts after window end.")
                return
            self.selector.on_entry_rejected(signal.symbol)
            if dispatch_blocked_reason:
                self.fsm.transition_to(BotState.EVALUATING_TRIGGERS, reason="Entry blocked before dispatch")
                self.log("WARNING", "EXECUTION", "ENTRY_NOT_SUBMITTED", f"{signal.symbol}: {dispatch_blocked_reason}; setup reset.")
                return
            self.fsm.transition_to(BotState.EVALUATING_TRIGGERS, reason="Entry order rejected")
            self.log("CRITICAL", "EXECUTION", "ENTRY_REJECTED", f"{signal.symbol}: broker rejected the entry; trade returned.")
            await self._notify(f"TradeBot: entry REJECTED for {signal.symbol}")
            return
        entry_sec = RaceArbiter._to_seconds(self.arbiter.window_end) - 1
        self._last_trade_cutoff_sec = max(self._last_trade_cutoff_sec or 0, entry_sec)
        ctx.pending = PendingEntry(placed, inst, qty, signal.trigger_price)
        self.log("INFO", "EXECUTION", "ORDER_PLACED", f"BUY {qty} {signal.symbol} ({eo.order_type}) id={placed.broker_order_id}")
        await self._manage_pending_entry(now)

    async def _manage_pending_entry(self, now: datetime) -> None:
        ctx = self.ctx
        pend = ctx.pending
        async with self.session_factory() as s:
            info = await self.om.sync_order(s, pend.placed, now)
            if info.status == BrokerOrderStatus.COMPLETE:
                if not info.average_price or info.average_price <= 0 or info.filled_qty <= 0:
                    self._lock_uncertain_fill(pend.instrument.tradingsymbol)
                    return
                await self._open_position(s, now, pend, info.average_price, info.filled_qty)
                return
            if info.status == BrokerOrderStatus.PARTIALLY_FILLED and info.filled_qty > 0:
                # Cancel the unfilled remainder, then protect the broker-confirmed filled quantity.
                cancel_ok, terminal = await self._cancel_and_confirm(s, pend.placed, now)
                if cancel_ok and terminal.status in (BrokerOrderStatus.CANCELLED, BrokerOrderStatus.COMPLETE):
                    await self._open_position(s, now, pend, terminal.average_price or info.average_price, terminal.filled_qty or info.filled_qty)
                else:
                    self.log("CRITICAL", "EXECUTION", "PARTIAL_ENTRY_UNCONFIRMED", f"{pend.instrument.tradingsymbol}: partial fill {info.filled_qty}; remainder state unresolved, keeping order locked.")
                return
            if info.status in (BrokerOrderStatus.REJECTED, BrokerOrderStatus.CANCELLED):
                if info.filled_qty > 0:
                    await self._open_position(s, now, pend, info.average_price, info.filled_qty)
                    return
                ctx.pending = None
                self.selector.on_entry_rejected(pend.instrument.tradingsymbol)
                self.fsm.transition_to(BotState.EVALUATING_TRIGGERS, reason=f"Entry {info.status.value}")
                self.log("WARNING", "EXECUTION", "ENTRY_NOT_FILLED", f"{pend.instrument.tradingsymbol}: {info.status.value} {info.message or ''}")
                return
            # still resting: cancel once the trigger window is over (unfilled_0920_action = CANCEL)
            if now.time() >= _t(self.arbiter.window_end):
                _cancelled, info = await self._cancel_and_confirm(s, pend.placed, now)
                if info.status == BrokerOrderStatus.COMPLETE:      # filled while we were cancelling
                    await self._open_position(s, now, pend, info.average_price, info.filled_qty)
                    return
                if info.status in (BrokerOrderStatus.CANCELLED, BrokerOrderStatus.REJECTED):
                    if info.filled_qty > 0:
                        await self._open_position(s, now, pend, info.average_price, info.filled_qty)
                        return
                    ctx.pending = None
                    self.guard.on_entry_unfilled()
                    self.arbiter.seal_window()
                    self.fsm.transition_to(BotState.MONITORING_EOD, reason="Entry unfilled at window end; cancellation confirmed")
                    self.log("WARNING", "EXECUTION", "ENTRY_CANCELLED", f"{pend.instrument.tradingsymbol} cancellation confirmed.")
                    await self._notify(f"TradeBot: entry for {pend.instrument.tradingsymbol} cancellation confirmed")
                else:
                    self.log("CRITICAL", "EXECUTION", "ENTRY_CANCEL_UNCONFIRMED",
                             f"{pend.instrument.tradingsymbol}: cancel request={cancelled}; broker status={info.status.value}; retaining pending order.")

    def _make_risk(self, entry: Decimal, qty: int, params: Dict[str, Any]) -> DynamicPositionRiskManager:
        r = self.settings.risk
        return DynamicPositionRiskManager(
            entry_price=D(entry), quantity=qty,
            stop_loss_points=D(str(params.get("stop_loss_points", r.stop_loss_points))),
            target_points=D(str(params.get("target_points", r.target_points))),
            trailing_enabled=r.trailing_sl_enabled,
            trailing_activation_points=r.trailing_activation_points,
            trailing_step_points=r.trailing_step_points)

    async def _open_position(self, s, now: datetime, pend: PendingEntry, avg_price: Optional[Decimal], qty: int) -> None:
        ctx = self.ctx
        if avg_price is None or avg_price <= 0 or qty <= 0 or qty > pend.qty:
            self._lock_uncertain_fill(pend.instrument.tradingsymbol)
            return
        entry = avg_price
        risk = self._make_risk(entry, qty, ctx.params)
        row = await PositionRepository.open_position(
            s, trading_date=now.date().isoformat(), symbol=pend.instrument.tradingsymbol, quantity=qty,
            entry_price=entry, entry_time=now, current_stop_loss=risk.current_stop_loss,
            target_price=risk.target_price, highest_ltp_seen=entry, trading_mode=self.settings.TRADE_MODE,
            exchange=pend.instrument.exchange, instrument_token=pend.instrument.instrument_token,
            option_type=pend.instrument.instrument_type, strike=pend.instrument.strike,
            expiry=pend.instrument.expiry.date().isoformat() if hasattr(pend.instrument.expiry, "date") else (pend.instrument.expiry.isoformat() if pend.instrument.expiry else None),
            lot_size=pend.instrument.lot_size, entry_order_id=pend.placed.db_id)
        self.guard.on_entry_filled()
        pos = ActivePosition(row.id, pend.instrument, qty, D(entry), now, risk, entry_ref=row.id,
                             initial_qty=qty, last_ltp=D(entry),
                             window_end_at=datetime.combine(now.date(), _t(self.arbiter.window_end), tzinfo=IST))
        ctx.position, ctx.pending = pos, None
        self.fsm.transition_to(BotState.POSITION_ACTIVE, reason="Entry filled")
        try:
            pos.sl_order = await self.om.place_exchange_stop_loss(
                s, now.date().isoformat(), row.id, pos.symbol, qty, risk.current_stop_loss,
                ctx.params.get("exchange", "NFO"), tick=pend.instrument.tick_size)
        except Exception as exc:
            pos.sl_order = None
            self.log("CRITICAL", "RISK", "SL_ORDER_FAILED", f"{pos.symbol}: exchange SL raised ({type(exc).__name__}); relying on software SL.")
        self.log("INFO", "EXECUTION", "ORDER_FILLED",
                 f"{pos.symbol} x{qty} @ {entry} | SL {risk.current_stop_loss} | target {risk.target_price} | "
                 f"exchange SL: {'placed' if pos.sl_order else 'FAILED - software SL only'}")
        if pos.sl_order is None:
            self.log("CRITICAL", "RISK", "SL_ORDER_FAILED", "Exchange stop-loss could not be placed; relying on software SL.")
            await self._notify(f"TradeBot: EXCHANGE SL FAILED for {pos.symbol}")
        await self._notify(f"TradeBot: ENTRY {pos.symbol} x{qty} @ {entry}")

    # =================================================================== position management
    async def _manage_position(self, now: datetime, quotes: Dict[str, Quote], sq_t: dtime,
                               pos: Optional[ActivePosition] = None) -> None:
        pos = pos or self.ctx.position
        if pos is None:
            return
        if pos.db_id in self._uncertain_positions:
            return
        q = quotes.get(pos.symbol)
        if q:
            pos.last_ltp = q.ltp
        # did the exchange SL already fire, partially fill, or disappear?
        if pos.sl_order and (pos.last_sl_check is None or (now - pos.last_sl_check).total_seconds() >= 3):
            pos.last_sl_check = now
            async with self.session_factory() as s:
                info = await self.om.sync_order(s, pos.sl_order, now)
                if info.status == BrokerOrderStatus.COMPLETE:
                    if not info.average_price or info.average_price <= 0 or info.filled_qty != pos.qty:
                        self._lock_uncertain_fill(pos.symbol, pos.db_id)
                        return
                    await self._finalize_exit(now, info.average_price, "EXCHANGE_SL", pos)
                    return
                if info.status in (BrokerOrderStatus.CANCELLED, BrokerOrderStatus.REJECTED):
                    if info.filled_qty and info.filled_qty > 0 and info.average_price and info.average_price > 0:
                        if info.filled_qty >= pos.qty:
                            await self._finalize_exit(now, info.average_price, "EXCHANGE_SL", pos)
                            return
                        await self._apply_sl_partial_fill(s, now, pos, info.filled_qty, info.average_price)
                        if pos.qty <= 0:
                            await self._finalize_exit(now, info.average_price, "EXCHANGE_SL", pos)
                            return
                    old_status = info.status.value
                    pos.sl_order = None
                    self.log(
                        "CRITICAL",
                        "RISK",
                        f"EXCHANGE_SL_{old_status}",
                        f"{pos.symbol}: protective exchange SL is {old_status} ({info.message or 'no reason'}); restoring protection.",
                    )
                    await self._restore_sl(s, now, pos, self._exchange())
                    await self._notify(f"TradeBot: EXCHANGE SL {old_status} for {pos.symbol} - restoring protection")
                elif info.status == BrokerOrderStatus.PARTIALLY_FILLED and info.filled_qty > 0 and info.average_price and info.average_price > 0:
                    await self._apply_sl_partial_fill(s, now, pos, info.filled_qty, info.average_price)
                    if pos.qty <= 0:
                        await self._finalize_exit(now, info.average_price, "EXCHANGE_SL", pos)
                        return
        if now.time() >= sq_t:
            await self._exit(now, "AUTO_SQUAREOFF", pos)
            return
        deadline = pos.window_end_at or datetime.combine(now.date(), _t(self.arbiter.window_end), tzinfo=IST)
        if now >= deadline:
            self._message = "Trading window ended; attempting to close open positions"
            await self._exit(now, "WINDOW_END", pos)
            return
        if q is None:
            return
        if self.ctx.realized_net_today is None:
            async with self.session_factory() as s:
                self.ctx.realized_net_today = await PositionRepository.realized_net_today(s, now.date().isoformat())
        realized = self.ctx.realized_net_today
        # Daily loss is an account/strategy-level limit: include every managed open
        # contract, not only the position currently being iterated.
        unreal = Decimal("0")
        for active in self.ctx.positions.values():
            active_quote = quotes.get(active.symbol)
            mark = active_quote.ltp if active_quote else (active.last_ltp or active.entry_price)
            unreal += (mark - active.entry_price) * active.qty
        if realized + unreal <= -self.settings.risk.max_daily_loss_inr:
            self.killed = self.paused = True
            self.log("CRITICAL", "RISK", "MAX_DAILY_LOSS",
                     f"Aggregate realized + unrealized P&L {realized + unreal:.2f} breached daily loss limit.")
            for active in list(self.ctx.positions.values()):
                active.last_exit_attempt = None
                await self._exit(now, "MAX_DAILY_LOSS", active)
            return
        exit_now, reason, new_sl = pos.risk.on_tick(q.ltp)
        if new_sl is not None:
            await self._ratchet(now, pos, new_sl)
        if exit_now:
            await self._exit(now, reason, pos)

    def _exchange(self) -> str:
        return (self.ctx.params or self.get_params()).get("exchange", "NFO")

    async def _cancel_and_confirm(self, session, placed: PlacedOrder, now: datetime) -> tuple[bool, Any]:
        """Cancel an order and poll briefly for exchange cancel confirmation before giving up."""
        clock = getattr(self, "clock", None)
        cancel_ack = await self.om.cancel(session, placed)
        status = await self.om.sync_order(session, placed, clock.now() if clock else now)
        if cancel_ack and status.status in (BrokerOrderStatus.OPEN, BrokerOrderStatus.TRIGGER_PENDING):
            for _ in range(3):
                await (clock.sleep(0.15) if clock else asyncio.sleep(0.15))
                status = await self.om.sync_order(session, placed, clock.now() if clock else now)
                if status.status not in (BrokerOrderStatus.OPEN, BrokerOrderStatus.TRIGGER_PENDING):
                    break
        return cancel_ack, status

    async def _apply_sl_partial_fill(
        self, session, now: datetime, pos: ActivePosition, cum_qty: int, cum_avg: Decimal
    ) -> None:
        account_key = self._account_key()
        prior_qty, prior_value = await PositionRepository.exit_allocation_basis(
            session, pos.db_id, self.settings.BROKER_TYPE, account_key, pos.sl_order.broker_order_id
        )
        delta_qty = max(0, cum_qty - prior_qty)
        if delta_qty <= 0:
            return
        if delta_qty > pos.qty:
            self._lock_uncertain_fill(pos.symbol, pos.db_id)
            return
        delta_price = (Decimal(cum_qty) * Decimal(cum_avg) - prior_value) / Decimal(delta_qty)
        position_row = await session.get(Position, pos.db_id)
        initial_qty = int((position_row.initial_quantity if position_row else None) or pos.qty)
        fee = partial_exit_charges(
            pos.entry_price, delta_price, delta_qty, initial_qty,
            self.settings.paper_engine, first_fill_for_exit_order=(prior_qty == 0),
        ).total
        applied = await PositionRepository.apply_exit_cumulative(
            session, pos.db_id, self.settings.BROKER_TYPE, account_key,
            pos.sl_order.broker_order_id, cum_qty, cum_avg, now, fee,
        )
        if applied:
            pos.qty -= applied
            if self.ctx:
                self.ctx.realized_net_today = None
            self.log(
                "WARNING",
                "EXECUTION",
                "PARTIAL_SL_ALLOCATED",
                f"{pos.symbol}: allocated {applied} SL exit units @ {delta_price}; remaining {pos.qty}.",
            )

    async def _ratchet(self, now: datetime, pos: ActivePosition, new_sl: Decimal) -> None:
        async with self.session_factory() as s:
            await PositionRepository.update_risk(s, pos.db_id, new_sl, pos.risk.highest_ltp_seen)
            if pos.sl_order is None:
                # DB updated; confirm in-memory even without an exchange SL
                pos.risk.confirm_sl_ratchet(new_sl)
                return
            if await self.om.modify_exchange_stop_loss(s, pos.sl_order, new_sl, tick=pos.instrument.tick_size):
                pos.risk.confirm_sl_ratchet(new_sl)
                self.log("INFO", "RISK", "TRAILING_SL_RATCHET", f"{pos.symbol}: SL -> {new_sl}")
                return
            # Never place a replacement until broker confirms the old SL is terminal.
            cancelled, old_status = await self._cancel_and_confirm(s, pos.sl_order, now)
            if not cancelled or old_status.status not in (BrokerOrderStatus.CANCELLED, BrokerOrderStatus.REJECTED):
                self.log("CRITICAL", "RISK", "SL_REPLACEMENT_BLOCKED",
                         f"{pos.symbol}: old SL cancellation is unconfirmed; replacement suppressed.")
                return
            pos.sl_order = await self.om.place_exchange_stop_loss(
                s, now.date().isoformat(), pos.entry_ref, pos.symbol, pos.qty, new_sl, self._exchange(),
                tick=pos.instrument.tick_size)
            if pos.sl_order is None:
                self.log("CRITICAL", "RISK", "SL_REPLACE_FAILED", f"{pos.symbol}: could not move exchange SL; software SL only.")
            else:
                pos.risk.confirm_sl_ratchet(new_sl)

    async def _exit(self, now: datetime, reason: str, position: Optional[ActivePosition] = None) -> bool:
        pos = position or self.ctx.position
        if pos is None or pos.exiting or pos.db_id in self._uncertain_positions:
            return False
        if pos.last_exit_attempt and (now - pos.last_exit_attempt).total_seconds() < 5:
            return False
        pos.last_exit_attempt = now
        pos.exiting = True
        try:
            exchange = self._exchange()
            async with self.session_factory() as s:
                # Confirm an executable quote before cancelling protection. A missing
                # bid must never leave a position unnecessarily unprotected.
                if pos.sl_order:
                    prior_sl = await self.om.sync_order(s, pos.sl_order, now)
                    if prior_sl.status == BrokerOrderStatus.COMPLETE:
                        if not prior_sl.average_price or prior_sl.average_price <= 0 or prior_sl.filled_qty != pos.qty:
                            self._lock_uncertain_fill(pos.symbol, pos.db_id)
                            return False
                        await self._finalize_exit(now, prior_sl.average_price, "EXCHANGE_SL", pos)
                        return True
                    if prior_sl.status == BrokerOrderStatus.UNKNOWN:
                        self.log("CRITICAL", "EXECUTION", "SL_STATUS_UNKNOWN", f"{pos.symbol}: protective order status unavailable; exit postponed.")
                        return False
                exit_quotes = await self.broker.get_quotes([pos.instrument])
                quote = exit_quotes.get(pos.symbol)
                ref_bid: Optional[Decimal] = None
                if quote is not None:
                    if quote.bid is not None and quote.bid > 0:
                        ref_bid = quote.bid
                    elif quote.ltp is not None and quote.ltp > 0:
                        timeout = self.settings.system.stale_feed_timeout_seconds
                        clock = getattr(self, "clock", None)
                        checked_at = clock.now() if clock else now
                        if quote.observed_at is None or 0 <= (checked_at - quote.observed_at).total_seconds() <= timeout:
                            ref_bid = quote.ltp
                            self.log(
                                "WARNING",
                                "EXECUTION",
                                "EXIT_BID_FALLBACK_LTP",
                                f"{pos.symbol}: depth bid missing; using fresh LTP {ref_bid} for {reason} exit.",
                            )
                if ref_bid is None or ref_bid <= 0:
                    self.log("CRITICAL", "EXECUTION", "EXIT_NO_BID", f"{pos.symbol}: fresh bid unavailable; refusing blind exit submission.")
                    return False
                # Cancel the exchange SL before submitting a separate sell.
                if pos.sl_order:
                    cancel_ack, sl_state = await self._cancel_and_confirm(s, pos.sl_order, now)
                    if sl_state.status == BrokerOrderStatus.COMPLETE:
                        if not sl_state.average_price or sl_state.average_price <= 0 or sl_state.filled_qty != pos.qty:
                            self._lock_uncertain_fill(pos.symbol, pos.db_id)
                            return False
                        await self._finalize_exit(now, sl_state.average_price, "EXCHANGE_SL", pos)
                        return True
                    if sl_state.status not in (BrokerOrderStatus.CANCELLED, BrokerOrderStatus.REJECTED):
                        self.log("CRITICAL", "EXECUTION", "SL_CANCEL_UNCONFIRMED",
                                 f"{pos.symbol}: cancel_ack={cancel_ack}, broker SL state={sl_state.status.value}; exit postponed to prevent double-sell.")
                        return False
                    if sl_state.filled_qty and sl_state.filled_qty > 0:
                        if sl_state.filled_qty >= pos.qty and sl_state.average_price and sl_state.average_price > 0:
                            await self._finalize_exit(now, sl_state.average_price, "EXCHANGE_SL", pos)
                            return True
                        sl_cum_qty, sl_cum_avg = await FillRepository.cumulative_for_order(s, pos.sl_order.db_id)
                        if sl_cum_qty > 0 and sl_cum_avg > 0:
                            account_key = self._account_key()
                            prior_qty, _ = await PositionRepository.exit_allocation_basis(
                                s, pos.db_id, self.settings.BROKER_TYPE, account_key, pos.sl_order.broker_order_id)
                            delta_qty = max(0, sl_cum_qty - prior_qty)
                            if delta_qty > pos.qty:
                                self._lock_uncertain_fill(pos.symbol, pos.db_id)
                                return False
                            if delta_qty > 0:
                                position_row = await s.get(Position, pos.db_id)
                                initial_qty = int((position_row.initial_quantity if position_row else None) or pos.qty)
                                fee = partial_exit_charges(
                                    pos.entry_price, sl_cum_avg, delta_qty, initial_qty,
                                    self.settings.paper_engine, first_fill_for_exit_order=(prior_qty == 0),
                                ).total
                                applied = await PositionRepository.apply_exit_cumulative(
                                    s, pos.db_id, self.settings.BROKER_TYPE, account_key,
                                    pos.sl_order.broker_order_id, sl_cum_qty, sl_cum_avg, now, fee,
                                )
                                if applied:
                                    pos.qty -= applied
                            if pos.qty <= 0:
                                await self._finalize_exit(now, sl_cum_avg, "EXCHANGE_SL", pos)
                                return True
                    pos.sl_order = None
                placed = await self.om.place_exit(s, now.date().isoformat(), pos.entry_ref, pos.symbol,
                                                  pos.qty, exchange, reason, ref_bid,
                                                  tick=pos.instrument.tick_size)
                if placed is None:
                    if self._manual_entry_lock or self.ctx.untracked_position:
                        self.log("CRITICAL", "EXECUTION", "EXIT_OUTCOME_UNKNOWN",
                                 f"{pos.symbol}: exit outcome is uncertain; protection changes blocked pending reconciliation.")
                        return False
                    self.log("CRITICAL", "EXECUTION", "EXIT_REJECTED", f"{pos.symbol}: exit order rejected ({reason}); will retry.")
                    await self._notify(f"TradeBot: EXIT FAILED for {pos.symbol} ({reason}) - retrying")
                    await self._restore_sl(s, now, pos, exchange)
                    return False
                price = None
                clock = getattr(self, "clock", None)
                for _ in range(10):
                    info = await self.om.sync_order(s, placed, clock.now() if clock else now)
                    if info.status == BrokerOrderStatus.COMPLETE:
                        if not info.average_price or info.average_price <= 0 or info.filled_qty != pos.qty:
                            self._lock_uncertain_fill(pos.symbol, pos.db_id)
                            return False
                        price = info.average_price
                        break
                    if info.status in (BrokerOrderStatus.REJECTED, BrokerOrderStatus.CANCELLED, BrokerOrderStatus.UNKNOWN):
                        break
                    await (clock.sleep(0.5) if clock else asyncio.sleep(0.5))
                if price is None:
                    # First stop the still-working exit. Never submit a replacement while its status is uncertain.
                    cancel_ok, terminal = await self._cancel_and_confirm(s, placed, clock.now() if clock else now)
                    if terminal.status == BrokerOrderStatus.COMPLETE:
                        if not terminal.average_price or terminal.average_price <= 0 or terminal.filled_qty != pos.qty:
                            self._lock_uncertain_fill(pos.symbol, pos.db_id)
                            return False
                        await self._finalize_exit(now, terminal.average_price, reason, pos)
                        return True
                    if not cancel_ok or terminal.status not in (BrokerOrderStatus.CANCELLED, BrokerOrderStatus.REJECTED):
                        self.log("CRITICAL", "EXECUTION", "EXIT_UNCONFIRMED", f"{pos.symbol}: exit cancellation/status unconfirmed; position remains locked.")
                        return False
                    # The exit may have partially filled before cancellation. Persist the
                    # newly reported cumulative fill exactly once before reconciling residuals.
                    cumulative_qty, cumulative_avg = await FillRepository.cumulative_for_order(s, placed.db_id)
                    if cumulative_qty > 0 and cumulative_avg > 0:
                        account_key = self._account_key()
                        prior_qty, prior_value = await PositionRepository.exit_allocation_basis(
                            s, pos.db_id, self.settings.BROKER_TYPE, account_key, placed.broker_order_id)
                        delta_qty = max(0, cumulative_qty - prior_qty)
                        existing_local_qty = pos.qty
                        expected_after_fill = existing_local_qty - delta_qty
                        if expected_after_fill < 0:
                            self.ctx.untracked_position = True
                            self.log("CRITICAL", "EXECUTION", "EXIT_OVERFILL",
                                     f"{pos.symbol}: reported exit fill {cumulative_qty} exceeds local quantity {existing_local_qty}; manual reconciliation required.")
                            return False
                        delta_price = ((Decimal(cumulative_qty) * Decimal(cumulative_avg) - prior_value)
                                       / Decimal(delta_qty)) if delta_qty else Decimal("0")
                        position_row = await s.get(Position, pos.db_id)
                        initial_qty = int((position_row.initial_quantity if position_row else None) or pos.qty)
                        fee = (partial_exit_charges(
                            pos.entry_price, delta_price, delta_qty, initial_qty,
                            self.settings.paper_engine, first_fill_for_exit_order=(prior_qty == 0),
                        ).total if delta_qty else Decimal("0"))
                        applied = await PositionRepository.apply_exit_cumulative(
                            s, pos.db_id, self.settings.BROKER_TYPE, account_key,
                            placed.broker_order_id, cumulative_qty, cumulative_avg,
                            now, fee,
                        )
                        if applied:
                            # Keep in-memory risk quantity aligned with the durable ledger
                            # even if the following broker position query is unavailable.
                            pos.qty -= applied
                            self.ctx.realized_net_today = None
                            self.log("WARNING", "EXECUTION", "PARTIAL_EXIT_ALLOCATED",
                                     f"{pos.symbol}: allocated {applied} exit units @ {delta_price}; fees {fee}.")
                    try:
                        broker_positions = await self.broker.get_positions()
                    except Exception as exc:
                        self.log("CRITICAL", "EXECUTION", "BROKER_POSITION_UNAVAILABLE", f"Cannot confirm residual quantity: {exc}")
                        return False
                    matching_rows = [bp for bp in broker_positions
                                     if bp.tradingsymbol.upper() == pos.symbol.upper()
                                     and bp.exchange.upper() == exchange.upper()]
                    residual = sum(int(bp.quantity) for bp in matching_rows)
                    expected_residual = pos.qty
                    if residual != expected_residual:
                        self.ctx.untracked_position = True
                        self.log("CRITICAL", "EXECUTION", "EXIT_FILL_POSITION_MISMATCH",
                                 f"{pos.symbol}: broker residual={residual}, expected from fills={expected_residual}; protection changes blocked pending reconciliation.")
                        return False
                    if residual < 0:
                        self.log("CRITICAL", "EXECUTION", "POSITION_SIGN_MISMATCH", f"Unexpected short broker quantity {residual} for {pos.symbol}; manual reconciliation required.")
                        return False
                    if residual == 0:
                        if not cumulative_qty or not cumulative_avg or cumulative_avg <= 0:
                            self._lock_uncertain_fill(pos.symbol, pos.db_id)
                            return False
                        pos.qty = 0
                        await self._finalize_exit(now, cumulative_avg, reason, pos)
                        return True
                    pos.qty = residual
                    self.log("CRITICAL", "EXECUTION", "EXIT_RESIDUAL", f"{pos.symbol}: broker confirms {residual} residual units; restoring protection.")
                    await self._restore_sl(s, now, pos, exchange)
                    return False
            await self._finalize_exit(now, price, reason, pos)
            return True
        finally:
            if pos is not None:
                pos.exiting = False

    def _account_key(self) -> str:
        broker = str(getattr(self.settings, "BROKER_TYPE", "")).upper()
        if broker == "ANGELONE":
            return getattr(self.settings, "ANGELONE_CLIENT_ID", "") or "paper-account"
        if broker == "KOTAKNEO":
            return getattr(self.settings, "KOTAKNEO_UCC", "") or "paper-account"
        if broker == "KITE":
            return getattr(self.settings, "KITE_USER_ID", "") or "paper-account"
        return "paper-account"

    async def _restore_sl(self, s, now: datetime, pos: ActivePosition, exchange: str) -> None:
        if pos.sl_order is not None:
            return
        # Check broker order book immediately before replacement to close the race between
        # restart reconciliation and protection restoration. An API failure is fail-closed.
        try:
            broker_orders = await self.broker.get_order_book()
        except Exception as exc:
            self.log("CRITICAL", "RISK", "SL_RECOVERY_ORDERBOOK_UNKNOWN",
                     f"{pos.symbol}: cannot verify existing broker SL; replacement suppressed: {exc}")
            self.ctx.untracked_position = True
            return
        active = [o for o in broker_orders if o.tradingsymbol == pos.symbol and o.exchange == exchange
                  and o.transaction_type.value == "SELL" and o.trigger_price is not None
                  and o.status in (BrokerOrderStatus.OPEN, BrokerOrderStatus.TRIGGER_PENDING,
                                   BrokerOrderStatus.PARTIALLY_FILLED, BrokerOrderStatus.UNKNOWN)]
        if len(active) > 1:
            self.log("CRITICAL", "RISK", "DUPLICATE_BROKER_SL",
                     f"{pos.symbol}: multiple active protective orders found {[o.order_id for o in active]}; manual intervention required.")
            self.ctx.untracked_position = True
            return
        if active:
            self.log("WARNING", "RISK", "EXISTING_BROKER_SL_NOT_LINKED",
                     f"{pos.symbol}: active broker order {active[0].order_id} exists but is not linked to SQL; refusing duplicate placement.")
            self.ctx.untracked_position = True
            return
        pos.sl_order = await self.om.place_exchange_stop_loss(
            s, now.date().isoformat(), pos.entry_ref, pos.symbol, pos.qty,
            pos.risk.current_stop_loss, exchange, tick=pos.instrument.tick_size)
        if pos.sl_order is None:
            self.ctx.untracked_position = True

    async def _finalize_exit(self, now: datetime, price: Decimal, reason: str,
                             position: Optional[ActivePosition] = None) -> None:
        ctx, pos = self.ctx, (position or self.ctx.position)
        price = D(price)
        gross = (price - pos.entry_price) * pos.qty
        charges = round_trip_charges(pos.entry_price, price, pos.qty, self.settings.paper_engine).total
        async with self.session_factory() as s:
            await PositionRepository.close_position(s, pos.db_id, price, now, reason, gross, charges)
        ctx.realized_net_today = None
        ctx.positions.pop(pos.db_id, None)
        if not ctx.positions:
            self.guard.on_position_closed(now)
            if self.selector:
                self.selector.on_trade_closed(now)
            exit_sec = RaceArbiter._to_seconds(now.strftime("%H:%M:%S"))
            self._last_trade_cutoff_sec = max(self._last_trade_cutoff_sec or 0, exit_sec)
            target = BotState.AUTO_SQUAREOFF if reason in ("AUTO_SQUAREOFF", "KILL_SWITCH") else BotState.POSITION_CLOSED
            if self.fsm.current_state == BotState.POSITION_ACTIVE:
                self.fsm.transition_to(target, reason=reason)
            if self.fsm.current_state in (BotState.POSITION_CLOSED, BotState.AUTO_SQUAREOFF):
                self.fsm.transition_to(BotState.MONITORING_EOD, reason="Window trade completed (1 trade max per window)")
        net = gross - charges
        self.log("INFO", "EXECUTION", reason, f"{pos.symbol} closed @ {price} | gross {gross:.2f} | charges {charges} | net {net:.2f}")
        await self._notify(f"TradeBot: EXIT {pos.symbol} @ {price} ({reason}) net {net:.2f}")

    # =================================================================== operator controls
    async def pause(self) -> None:
        async with self._lock:
            self.paused = True
            self.log("WARNING", "CONTROL", "BOT_PAUSED", "Entry evaluation paused by operator; open positions stay managed.")
            await self._publish()

    async def resume(self) -> bool:
        async with self._lock:
            if self.killed:
                return False
            self.paused = False
            self.log("INFO", "CONTROL", "BOT_RESUMED", "Entry evaluation resumed by operator.")
            await self._publish()
            return True

    async def manual_square_off(self) -> Dict[str, Any]:
        async with self._lock:
            if self.ctx and self.ctx.untracked_position and not self.ctx.positions:
                return {"status": "BLOCKED", "message": "Broker state is unresolved; check broker positions and reconcile before square-off."}
            if not self.ctx or not self.ctx.positions:
                return {"status": "NOOP", "message": "No active positions to square off."}
            now = self.clock.now()
            symbols = [pos.symbol for pos in self.ctx.positions.values()]
            outcomes = []
            for pos in list(self.ctx.positions.values()):
                pos.last_exit_attempt = None
                outcomes.append(await self._exit(now, "MANUAL_SQUARE_OFF", pos))
            await self._publish()
            ok = all(outcomes) and not self.ctx.positions
            return {"status": "SUCCESS" if ok else "FAILED",
                    "message": f"All positions squared off: {', '.join(symbols)}." if ok
                    else f"Some positions remain open: {', '.join(p.symbol for p in self.ctx.positions.values())}. Check broker reconciliation."}

    async def _cancel_pending_for_kill(self, now: datetime) -> bool:
        """Cancel an entry without dropping local ownership until broker confirms terminal state."""
        ctx = self.ctx
        if not ctx or not ctx.pending:
            return True
        pend = ctx.pending
        async with self.session_factory() as s:
            cancelled, info = await self._cancel_and_confirm(s, pend.placed, now)
            if info.status == BrokerOrderStatus.COMPLETE or (info.status == BrokerOrderStatus.PARTIALLY_FILLED and info.filled_qty > 0):
                # A fill can race with cancellation. For partial fills cancel the remainder first.
                if info.status == BrokerOrderStatus.PARTIALLY_FILLED:
                    if not cancelled:
                        return False
                    info = await self.om.sync_order(s, pend.placed, now)
                    if info.status not in (BrokerOrderStatus.CANCELLED, BrokerOrderStatus.COMPLETE):
                        return False
                await self._open_position(s, now, pend, info.average_price, info.filled_qty)
                return False
            if cancelled and info.status == BrokerOrderStatus.CANCELLED:
                ctx.pending = None
                self.guard.on_entry_unfilled()
                self.log("CRITICAL", "CONTROL", "KILL_ENTRY_CANCELLED", f"Entry {pend.placed.broker_order_id} cancelled and confirmed.")
                return True
            if info.status in (BrokerOrderStatus.CANCELLED, BrokerOrderStatus.REJECTED):
                ctx.pending = None
                self.guard.on_entry_unfilled()
                return True
            self.log("CRITICAL", "CONTROL", "KILL_ENTRY_UNCONFIRMED",
                     f"Entry {pend.placed.broker_order_id} remains broker-unconfirmed; retaining tracking and retrying.")
            return False

    async def kill_switch(self, reason: str) -> Dict[str, Any]:
        async with self._lock:
            now = self.clock.now()
            self.killed = self.paused = True
            actions: List[str] = []
            if self.ctx and self.ctx.pending:
                if await self._cancel_pending_for_kill(now):
                    actions.append("pending entry cancellation confirmed")
                else:
                    actions.append("pending entry still broker-unconfirmed; tracking retained")
            if self.ctx and self.ctx.positions:
                outcomes = []
                for open_position in list(self.ctx.positions.values()):
                    open_position.last_exit_attempt = None
                    outcomes.append(await self._exit(now, "KILL_SWITCH", open_position))
                actions.append("all positions squared off" if all(outcomes) and not self.ctx.positions
                               else f"{len(self.ctx.positions)} POSITION(S) STILL OPEN - retrying every 5s")
            if self.fsm.current_state != BotState.EMERGENCY_STOP:
                self.fsm.transition_to(BotState.EMERGENCY_STOP, reason=reason)
            async with self.session_factory() as s:
                s.add(KillSwitchLog(triggered_by="operator", reason=reason, actions_taken="; ".join(actions) or "nothing to close"))
                await s.commit()
            self.log("CRITICAL", "CONTROL", "KILL_SWITCH_ACTIVATED", f"{reason}. Actions: {'; '.join(actions) or 'none needed'}")
            await self._notify(f"TradeBot KILL SWITCH: {reason}")
            await self._publish()
            still_pending = bool(self.ctx and self.ctx.pending)
            still_open = bool(self.ctx and self.ctx.positions)
            unresolved = bool(self.ctx and self.ctx.untracked_position)
            if unresolved:
                actions.append("Broker state is unresolved; verify positions and orders directly")
            return {"status": "ACTIVE" if (still_pending or still_open or unresolved) else "STOPPED", "actions": actions,
                    "position_open": still_open, "entry_order_unresolved": still_pending,
                    "reconciliation_required": unresolved}

    async def reset_kill_switch(self) -> Dict[str, Any]:
        async with self._lock:
            if self.ctx and self.ctx.pending:
                return {"status": "BLOCKED", "message": "An entry order is unresolved at the broker; reconcile/cancel it before resetting."}
            if self.ctx and self.ctx.positions:
                return {"status": "BLOCKED", "message": "Positions are still open; close them before resetting the kill switch."}
            if self.ctx and self.ctx.untracked_position:
                return {"status": "BLOCKED", "message": "An untracked broker position exists; reconcile it before resetting."}
            self.killed = self.paused = False
            if self.fsm.current_state == BotState.EMERGENCY_STOP:
                self.fsm.transition_to(BotState.MONITORING_EOD, reason="Kill switch reset - no more trading today")
            self._kill_switch_sealed = True
            self.arbiter.seal_window()
            self.log("INFO", "CONTROL", "KILL_SWITCH_RESET", "Kill switch cleared. The bot stays flat for the rest of today and resumes next session.")
            await self._publish()
            return {"status": "RESET", "message": "Kill switch cleared. No new entries today; trading resumes next session."}

    # =================================================================== end of day
    async def _eod(self, now: datetime) -> None:
        ctx = self.ctx
        if ctx.eod_done:
            return
        if ctx.pending:
            await self._cancel_pending_for_kill(now)
        for open_position in list(ctx.positions.values()):
            await self._exit(now, "AUTO_SQUAREOFF", open_position)
        if ctx.positions or ctx.pending:
            return
        for st in (BotState.MONITORING_EOD, BotState.ARCHIVING_AND_BACKUP, BotState.SYSTEM_IDLE):
            if self.fsm.current_state != st and st in BotLifecycleFSM.VALID_TRANSITIONS.get(self.fsm.current_state, []):
                self.fsm.transition_to(st, reason="End of day")
        try:
            path = await asyncio.to_thread(self.sink.flush_to_disk, now.date().isoformat())
            self.log("INFO", "DATA", "TICKS_ARCHIVED", f"Tick archive: {path}")
        except Exception as exc:
            self.log("ERROR", "DATA", "TICK_ARCHIVE_FAILED", str(exc))
        logout = getattr(self.broker, "logout", None)
        if logout:
            await logout()
        ctx.eod_done = True
        self._message = "End of day complete"

    # =================================================================== helpers
    def _advance(self, target: BotState) -> None:
        """Walk the lifecycle chain forward to `target` (handles late starts that skip phases)."""
        chain = [BotState.WAITING_FOR_INPUT, BotState.INPUT_LOCKED, BotState.PREPARING_SESSION, BotState.CONNECTING_FEED,
                 BotState.WAITING_MARKET_OPEN, BotState.CAPTURING_OPEN, BotState.EVALUATING_TRIGGERS]
        cur = self.fsm.current_state
        if cur not in chain or target not in chain:
            return
        for st in chain[chain.index(cur) + 1: chain.index(target) + 1]:
            self.fsm.transition_to(st, reason=f"-> {target.value}")

    def log(self, level: str, category: str, name: str, message: str) -> None:
        getattr(logger, "error" if level in ("ERROR", "CRITICAL") else "info")(f"[{category}] {name}: {message}")
        self._log(level, category, name, message)

    async def _notify(self, text: str) -> None:
        try:
            await self.notifier.send_message(text)
        except Exception as exc:
            logger.warning("Notification failed: %s", exc)

    async def _publish(self) -> None:
        st, ctx, sel = self.state, self.ctx, self.selector
        st["fsm_state"] = self.fsm.current_state.value
        st["engine_health"] = self.health_snapshot()
        st["is_paused"], st["kill_switch_active"] = self.paused, self.killed
        st["trading_day"] = bool(ctx and ctx.trading_day)
        st["message"] = self._message
        st["trades_today"] = self.guard.trades_today
        st["window_start"] = self.arbiter.window_start
        st["window_end"] = self.arbiter.window_end
        if sel and sel.window_reference is not None:
            st["window_reference"] = float(sel.window_reference)
            direction = sel.direction()
            st["bias"] = direction.value
            diff = (sel.spot_ltp or sel.window_reference) - sel.window_reference
            st["bias_rationale"] = f"Spot {sel.spot_ltp} vs window reference {sel.window_reference} ({diff:+} pts) -> {direction.value}"
            st["pool"] = sel.snapshot()
            st["pool"]["spot_open"] = st.get("spot_open")
            if isinstance(sel, PairedSelector) and ctx:
                for row in st["pool"]["ce"] + st["pool"]["pe"]:
                    if not row["is_winner"]:
                        continue
                    if any(pos.symbol == row["symbol"] for pos in ctx.positions.values()):
                        row["execution_status"] = "Filled - position open"
                    elif ctx.pending and ctx.pending.instrument.tradingsymbol == row["symbol"]:
                        row["execution_status"] = "Entry submitted - awaiting fill"
                    elif self.guard.window_traded and self.guard.state.value == "IDLE":
                        row["execution_status"] = "Window consumed - see orders"
                    else:
                        row["execution_status"] = "Signal selected"
        positions = list(ctx.positions.values()) if ctx else []
        position_payloads = []
        for pos in positions:
            ltp = pos.last_ltp or pos.entry_price
            position_payloads.append({
                "id": pos.db_id, "symbol": pos.symbol, "quantity": pos.qty,
                "original_quantity": int(pos.initial_qty or pos.qty),
                "residual_quantity": pos.qty,
                "pending_exit_quantity": pos.qty if pos.exiting else 0,
                "protective_stop_loss_status": "PENDING" if pos.sl_order is None else "SUBMITTED",
                "reconciliation_status": self._reconciliation_status,
                "entry_price": float(pos.entry_price),
                "current_sl": float(pos.risk.current_stop_loss), "target": float(pos.risk.target_price),
                "highest_ltp": float(pos.risk.highest_ltp_seen), "trailing_active": pos.risk.is_trailing_active,
                "ltp": float(ltp), "unrealized_pnl": float((ltp - pos.entry_price) * pos.qty),
                "entry_time": pos.entry_time.strftime("%H:%M:%S"), "status": "OPEN",
            })
        st["positions"] = position_payloads
        # Backward-compatible field for older dashboard versions; consumers should migrate to positions.
        st["position"] = position_payloads[0] if position_payloads else None
        if self.broadcast:
            try:
                await self.broadcast()
            except Exception:
                pass
