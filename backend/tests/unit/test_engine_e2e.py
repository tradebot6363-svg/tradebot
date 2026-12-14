"""
End-to-end tests of the TradingEngine: a whole trading day driven step-by-step with a simulated
clock, a scripted market-data source and the paper matching engine (no network, no demo code).
"""
from datetime import datetime, date, timedelta
from decimal import Decimal as D
from typing import Dict, List

import pytest
from sqlalchemy import delete

from config.settings import global_settings
from src.brokers.base import IBrokerAdapter
from src.brokers.mock.paper_broker import PaperBrokerAdapter
from src.brokers.models import InstrumentInfo, Quote
from src.core.calendar import is_trading_day
from src.core.clock import SimulatedClock, IST
from src.core.fsm import BotState
from src.core.multi_strike import StrikePoolConfig
from src.data.index_spot import spot_instrument
from src.engine.trading_engine import TradingEngine
from src.storage import models
from src.storage.repository import OrderRepository, PositionRepository
from src.storage.session import AsyncSessionLocal, engine as db_engine, init_db

SPOT_OPEN = D("25000")


def trading_day() -> date:
    d = date(2026, 11, 25)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


class ScriptedData(IBrokerAdapter):
    """Market-data source whose prices the test controls."""
    def __init__(self, today: date):
        self.expiry = datetime.combine(today + timedelta(days=3), datetime.min.time())
        self.insts: List[InstrumentInfo] = []
        for strike in (24750, 24900, 24950, 25050, 25100, 25250):
            for typ in ("CE", "PE"):
                self.insts.append(InstrumentInfo(
                    instrument_token=strike * 10 + (1 if typ == "CE" else 2), exchange_token=0,
                    tradingsymbol=f"NIFTY{strike}{typ}", name="NIFTY", last_price=D("0"), expiry=self.expiry,
                    strike=D(strike), tick_size=D("0.05"), lot_size=65, instrument_type=typ,
                    segment="NFO-OPT", exchange="NFO"))
        self.spot = D("25000")
        self.opt: Dict[str, D] = {}
        self.open: Dict[str, D] = {}
        self.auth_ok = True

    async def authenticate(self): return self.auth_ok
    async def get_instruments(self, exchange="NFO"): return self.insts
    def get_spot_instrument(self, u): return spot_instrument(u, "angel")
    async def get_available_margin(self): return D("1000000")
    async def place_order(self, r): raise AssertionError("paper mode must never hit the real order API")
    async def modify_order(self, *a, **k): raise AssertionError("never")
    async def cancel_order(self, *a, **k): raise AssertionError("never")
    async def get_positions(self): return []
    async def get_order_status(self, oid): raise AssertionError("never")

    async def get_quotes(self, instruments):
        out = {}
        for i in instruments:
            if i.instrument_type == "INDEX":
                out[i.tradingsymbol] = Quote(i.tradingsymbol, self.spot, open=SPOT_OPEN, observed_at=self.now())
            elif i.tradingsymbol in self.opt:
                out[i.tradingsymbol] = Quote(i.tradingsymbol, self.opt[i.tradingsymbol],
                                             open=self.open.get(i.tradingsymbol),
                                             bid=self.opt[i.tradingsymbol] - D("0.25"),
                                             ask=self.opt[i.tradingsymbol] + D("0.25"), depth_qty=5000)
        return out


class Harness:
    def __init__(self, today: date):
        self.today = today
        self.data = ScriptedData(today)
        self.broker = PaperBrokerAdapter(global_settings.paper_engine, data_source=self.data)
        self.clock = SimulatedClock(datetime.combine(today, datetime.min.time()).replace(hour=8, minute=55))
        self.data.now = self.clock.now
        self.state: dict = {}
        self.logs: List[tuple] = []
        self.sent: List[str] = []
        pool = StrikePoolConfig.default(ce_avg=D("100"), pe_avg=D("95"))
        notifier = type("N", (), {"send_message": self._send})()
        self.engine = TradingEngine(
            global_settings, self.broker, self.clock, notifier, self.state,
            get_params=lambda: {"lots": 1, "stop_loss_points": 20.0, "target_points": 40.0, "exchange": "NFO",
                                "underlying": "NIFTY", "strike_step": 50,
                                "trigger_window_start": "09:15", "trigger_window_end": "09:20"},
            get_pool=lambda: pool, log=lambda *a: self.logs.append(a), sink=_NullSink(), poll_interval=1.0)

    async def _send(self, text): self.sent.append(text)

    async def at(self, hh, mm, ss=0):
        self.clock.set_time(datetime.combine(self.today, datetime.min.time()).replace(hour=hh, minute=mm, second=ss, tzinfo=IST))
        await self.engine.step()

    def set_chain(self, ce=None, pe=None, spot=None):
        """Seed a bullish confirmation pair; individual scenarios override the active side."""
        self.data.spot = D(spot) if spot is not None else self.data.spot
        for sym in [i.tradingsymbol for i in self.data.insts]:
            base = D("120") if sym.endswith("CE") else D("90")
            self.data.open.setdefault(sym, base)
            self.data.opt.setdefault(sym, base - D("30"))      # below average -> not qualified
        if ce is not None:
            self.data.opt["NIFTY25050CE"] = D(ce)
        if pe is not None:
            self.data.opt["NIFTY24950PE"] = D(pe)


class _NullSink:
    _buffer: list = []
    def record_tick(self, *a, **k): pass
    def flush_to_disk(self, d): return "none"


@pytest.fixture(autouse=True)
async def clean_db():
    await init_db()
    async with db_engine.begin() as conn:
        for table in reversed(models.Base.metadata.sorted_tables):
            await conn.execute(delete(table))
    yield


async def run_to_entry(h: Harness):
    h.set_chain(ce=125)
    await h.engine.initialize()
    await h.at(8, 59)
    await h.at(9, 0)
    await h.at(9, 15, 0)       # capture open + 1st tick
    await h.at(9, 15, 1)
    h.data.opt["NIFTY25050CE"] = D("124.5")
    await h.at(9, 15, 2)
    h.data.opt["NIFTY25050CE"] = D("125")
    await h.at(9, 15, 3)       # both legs confirmed for 2 ticks -> entry


async def test_stale_feed_warning_identifies_missing_symbol_in_paper_mode():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    await run_to_entry(h)
    missing = "NIFTY24950PE"
    del h.data.opt[missing]
    await h.at(9, 15, 4)
    warning = next(log[3] for log in reversed(h.logs) if log[2] == "STALE_FEED")
    assert f"{missing} (missing)" in warning
    assert "Paper stop execution depends on fresh market data" in warning
    assert h.state["stale_symbols"] == [missing]


async def test_full_day_target_exit_and_pnl():
    h = Harness(trading_day())
    h.data.spot = D("25050")                                   # above the 25,000 open -> bullish
    await run_to_entry(h)

    pos = h.engine.ctx.position
    assert pos is not None, h.logs[-5:]
    assert pos.symbol == "NIFTY25050CE"
    assert h.engine.fsm.current_state == BotState.POSITION_ACTIVE
    assert pos.qty == 65                                        # lot size comes from the instrument master
    assert pos.entry_price == D("125.25")                       # limit 125.50 -> filled at ltp+slippage
    assert pos.risk.current_stop_loss == D("105.25") and pos.risk.target_price == D("165.25")

    # The protective exchange SL must REST (it used to fill instantly and close the position)
    sl = await h.broker.get_order_status(pos.sl_order.broker_order_id)
    assert sl.status.value == "TRIGGER_PENDING"
    assert (await h.broker.get_positions())[0].quantity == 65

    h.data.opt["NIFTY25050CE"] = D("166")                       # target
    await h.at(9, 15, 4)
    assert h.engine.ctx.position is None
    async with AsyncSessionLocal() as s:
        row = (await PositionRepository.list_closed(s))[0]
        orders = await OrderRepository.list_orders(s)
    assert row.exit_reason == "TARGET_HIT"
    assert row.exit_price == D("165.75")                        # market sell: ltp - slippage
    assert row.gross_pnl == (D("165.75") - D("125.25")) * 65 == D("2632.50")
    assert row.charges > 0 and row.net_pnl == row.gross_pnl - row.charges
    assert {o.order_purpose for o in orders} == {"ENTRY", "STOP_LOSS", "EXIT"}
    assert [o.status for o in orders if o.order_purpose == "STOP_LOSS"] == ["CANCELLED"]
    assert (await h.broker.get_positions()) == []               # no leftover / double sell
    assert h.engine.fsm.current_state == BotState.MONITORING_EOD


async def test_stop_loss_exit_cancels_exchange_sl_no_double_sell():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    await run_to_entry(h)
    h.data.opt["NIFTY25050CE"] = D("100")                       # gaps through the SL
    await h.at(9, 15, 4)
    assert h.engine.ctx.position is None
    async with AsyncSessionLocal() as s:
        row = (await PositionRepository.list_closed(s))[0]
    assert row.exit_reason == "STOP_LOSS_HIT" and row.net_pnl < 0
    assert (await h.broker.get_positions()) == []               # flat, never short


async def test_bearish_market_never_buys_a_call():
    h = Harness(trading_day())
    h.data.spot = D("24950")                                    # below the open
    await run_to_entry(h)                                       # CE premium qualifies, but direction is bearish
    assert h.engine.ctx.position is None and h.engine.guard.trades_today == 0
    assert h.state["bias"] == "BEARISH"


async def test_bearish_buys_the_put():
    h = Harness(trading_day())
    h.set_chain(pe=118)
    h.data.spot = D("24950")
    h.data.open["NIFTY24950PE"] = D("110")                    # bearish PE trigger: open above average
    h.data.opt["NIFTY25050CE"] = D("70")
    h.data.open["NIFTY25050CE"] = D("90")                     # fresh opposite-side confirmation
    await h.engine.initialize()
    for t in [(8, 59), (9, 0), (9, 15, 0), (9, 15, 1), (9, 15, 2), (9, 15, 3)]:
        if t == (9, 15, 2):
            h.data.opt["NIFTY24950PE"] = D("119")
        await h.at(*t)
    assert h.engine.ctx.position is not None and h.engine.ctx.position.symbol == "NIFTY24950PE"


async def test_kill_switch_squares_off_and_blocks():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    await run_to_entry(h)
    res = await h.engine.kill_switch("test")
    assert res["position_open"] is False and h.engine.fsm.current_state == BotState.EMERGENCY_STOP
    assert (await h.broker.get_positions()) == []
    await h.at(9, 16)
    assert h.engine.ctx.position is None
    assert (await h.engine.reset_kill_switch())["status"] == "RESET"


async def test_live_window_extension_reopens_flat_no_trade_session():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    h.set_chain()
    await h.engine.initialize()
    for t in [(8, 59), (9, 0), (9, 15, 0), (9, 15, 1), (9, 15, 2),
              (9, 19, 59), (9, 20, 0), (9, 20, 1)]:
        await h.at(*t)

    assert h.engine.fsm.current_state == BotState.MONITORING_EOD
    assert h.engine.ctx.open_captured
    assert h.engine.guard.trades_today == 0

    applied = await h.engine.update_trigger_window("09:15", "09:25")
    assert applied is True
    assert h.engine.arbiter.window_end == "09:25"
    assert h.engine.ctx.params["trigger_window_end"] == "09:25"
    assert h.engine.fsm.current_state == BotState.EVALUATING_TRIGGERS

    h.set_chain(ce=125)
    for second in range(2, 7):
        h.data.opt["NIFTY25050CE"] += 1
        await h.at(9, 20, second)
        if h.engine.ctx.position:
            break
    assert h.engine.ctx.position is not None
    assert h.engine.ctx.position.symbol == "NIFTY25050CE"


async def test_live_window_can_recover_session_missed_before_open_capture():
    h = Harness(trading_day())
    h.set_chain()
    await h.engine.initialize()
    await h.at(9, 25)
    assert h.engine.ctx.skip_reason == "Market open could not be captured inside the trigger window"

    assert await h.engine.update_trigger_window("09:15", "09:30") is True
    assert h.engine.ctx.skip_reason is None
    await h.engine.step()
    assert h.engine.ctx.open_captured
    assert h.engine.ctx.spot_open == SPOT_OPEN


async def test_live_window_change_is_rejected_with_open_position():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    await run_to_entry(h)
    old_window = h.engine.arbiter.window_end
    settings_committed = False

    async def commit_settings():
        nonlocal settings_committed
        settings_committed = True

    from src.engine.trading_engine import TriggerWindowUpdateRejected
    with pytest.raises(TriggerWindowUpdateRejected):
        await h.engine.update_trigger_window("09:15", "09:30", on_commit=commit_settings)
    assert h.engine.arbiter.window_end == old_window
    assert settings_committed is False


async def test_live_window_update_cannot_reopen_after_kill_switch_reset():
    h = Harness(trading_day())
    h.set_chain()
    await h.engine.initialize()
    await h.at(9, 15)

    await h.engine.kill_switch("test before entry")
    await h.engine.reset_kill_switch()
    applied = await h.engine.update_trigger_window("09:15", "09:30")

    assert applied is False
    assert h.engine.arbiter.is_sealed
    assert h.engine.fsm.current_state == BotState.MONITORING_EOD
    for second in range(1, 5):
        await h.at(9, 15, second)
    assert h.engine.ctx.position is None


async def test_auto_square_off_at_1515():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    await run_to_entry(h)
    h.data.opt["NIFTY25050CE"] = D("130")
    await h.at(15, 15, 0)
    async with AsyncSessionLocal() as s:
        row = (await PositionRepository.list_closed(s))[0]
    assert row.exit_reason == "AUTO_SQUAREOFF"


async def test_restart_cannot_create_second_entry():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    await run_to_entry(h)
    h.data.opt["NIFTY25050CE"] = D("166")
    await h.at(9, 15, 4)                                        # trade done
    h2 = Harness(h.today)                                       # "process restarted" on the same DB
    h2.data.spot = D("25050")
    h2.set_chain(ce=125)
    await h2.engine.initialize()
    for t in [(9, 16, 0), (9, 16, 1), (9, 16, 2), (9, 16, 3)]:
        await h2.at(*t)
    assert h2.engine.guard.trades_today == 1 and h2.engine.ctx.position is None
    async with AsyncSessionLocal() as s:
        assert await OrderRepository.count_entry_orders(s, h.today.isoformat()) == 1


async def test_restart_after_window_restores_saved_open_for_display():
    h = Harness(trading_day())
    h.set_chain()
    await h.engine.initialize()
    await h.at(9, 15)
    assert h.state["spot_open"] == float(SPOT_OPEN)

    restarted = Harness(h.today)
    await restarted.engine.initialize()
    await restarted.at(10, 21)
    assert restarted.state["spot_open"] == float(SPOT_OPEN)
    assert restarted.engine.ctx.open_captured is False
    assert restarted.engine.selector is None
    assert restarted.engine.ctx.skip_reason == "Saved market open restored; trigger window has ended"


async def test_rejected_entry_returns_the_trade():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    h.set_chain(ce=125)
    h.data.opt["NIFTY25050CE"] = D("125")
    orig = h.broker.place_order
    async def reject(req):
        from src.brokers.models import BrokerOrderResponse, BrokerOrderStatus
        return BrokerOrderResponse("", BrokerOrderStatus.REJECTED, "insufficient margin")
    h.broker.place_order = reject
    await h.engine.initialize()
    for t in [(8, 59), (9, 0), (9, 15, 0), (9, 15, 1), (9, 15, 2), (9, 15, 3)]:
        await h.at(*t)
    assert h.engine.ctx.position is None
    assert h.engine.guard.trades_today == 0                     # refunded, not burnt for the day
    assert h.engine.fsm.current_state == BotState.EVALUATING_TRIGGERS


async def test_holiday_is_idle():
    h = Harness(date(2026, 11, 24))                             # Gurunanak Jayanti
    await h.engine.initialize()
    await h.at(9, 16)
    assert h.engine.ctx.trading_day is False and h.engine.ctx.position is None


async def test_late_start_after_window_does_nothing():
    h = Harness(trading_day())
    h.set_chain(ce=125)
    await h.engine.initialize()
    await h.at(11, 0)
    assert h.engine.ctx.skip_reason and h.engine.ctx.position is None


async def test_restart_allows_newly_replaced_window_and_blocks_old_traded_window():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    h.set_chain(ce=125)
    await h.engine.initialize()
    await h.at(8, 59)
    await h.at(9, 0)
    await h.at(9, 15, 0)
    await h.at(9, 15, 1)
    h.data.opt["NIFTY25050CE"] = D("126")
    await h.at(9, 15, 2)
    await h.at(9, 15, 3)
    assert h.engine.ctx.position is not None
    h.data.opt["NIFTY25050CE"] = D("167")
    await h.at(9, 15, 4)                                        # trade #1 closed in 09:15-09:20
    assert h.engine.guard.trades_today == 1

    # Restart inside a newly configured future window (09:22-09:30): allowed to take 1 trade
    h2 = Harness(h.today)
    h2.engine.get_params = lambda: {
        "lots": 1, "stop_loss_points": 20.0, "target_points": 40.0,
        "exchange": "NFO", "underlying": "NIFTY", "strike_step": 50,
        "trigger_window_start": "09:22", "trigger_window_end": "09:30",
    }
    h2.data.spot = D("25010")
    h2.set_chain(ce=127)
    await h2.engine.initialize()
    await h2.at(9, 21, 0)
    assert not any(e[2] == "STEP_FAILED" for e in h2.logs), h2.logs
    assert h2.engine._last_trade_cutoff_sec is not None
    await h2.at(9, 22, 0)
    h2.data.spot = D("25060")
    await h2.at(9, 22, 1)
    h2.data.opt["NIFTY25050CE"] = D("128")
    await h2.at(9, 22, 2)
    await h2.at(9, 22, 3)
    assert h2.engine.ctx.position is not None
    assert h2.engine.guard.trades_today == 2
    async with AsyncSessionLocal() as s:
        assert await OrderRepository.count_entry_orders(s, h.today.isoformat()) == 2


async def test_saving_past_window_at_eod_keeps_today_sealed():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    h.set_chain(ce=125)
    await h.engine.initialize()
    await h.at(8, 59)
    await h.at(9, 0)
    await h.at(9, 15, 0)
    await h.at(9, 15, 1)
    h.data.opt["NIFTY25050CE"] = D("126")
    await h.at(9, 15, 2)
    await h.at(9, 15, 3)
    assert h.engine.ctx.position is not None
    h.data.opt["NIFTY25050CE"] = D("167")
    await h.at(9, 15, 4)
    assert h.engine.ctx.position is None
    await h.at(14, 0, 0)
    # Resetting 09:15-09:25 at 14:00 (already past) saves for tomorrow without reopening today
    applied = await h.engine.update_trigger_window("09:15", "09:25")
    assert applied is False
    assert h.engine.fsm.current_state == BotState.MONITORING_EOD
    assert h.engine.arbiter.is_sealed is True


async def test_health_snapshot_allows_initial_prepare_grace_but_blocks_trading_ready():
    h = Harness(trading_day())
    await h.engine.initialize()
    t0 = datetime.combine(h.today, datetime.min.time()).replace(hour=9, minute=50, tzinfo=IST)
    h.clock.set_time(t0)
    h.engine._running = True
    h.engine._last_cycle_started_at = t0
    h.engine._last_cycle_completed_at = None

    snap = h.engine.health_snapshot()
    assert snap["loop_healthy"] is True
    assert snap["trading_ready"] is False

    # Beyond the 90s startup grace, a hung first cycle must report unhealthy
    h.clock.set_time(t0 + timedelta(seconds=95))
    snap_late = h.engine.health_snapshot()
    assert snap_late["loop_healthy"] is False
