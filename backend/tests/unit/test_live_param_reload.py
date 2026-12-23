"""Unit tests for zero-restart live updates of exchange, underlying, and strike_step."""
import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Dict, Iterable, List

import pytest

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config.settings import global_settings
from src.brokers.angelone.adapter import AngelOneBrokerAdapter
from src.brokers.base import IBrokerAdapter
from src.brokers.mock.paper_broker import PaperBrokerAdapter
from src.brokers.models import InstrumentInfo, Quote
from src.core.calendar import is_trading_day
from src.core.clock import IST, SimulatedClock
from src.core.conditions import InstrumentSide
from src.core.fsm import BotState
from src.core.multi_strike import StrikePoolConfig, StrikeSlot
from src.data.index_spot import spot_instrument
from src.engine.trading_engine import TradingEngine
from src.storage import models


def _trading_day() -> date:
    d = date(2026, 11, 25)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


class _MultiExchangeFakeData(IBrokerAdapter):
    def __init__(self, today: date):
        self.expiry = datetime.combine(today + timedelta(days=3), datetime.min.time())
        self.nse_insts = [
            InstrumentInfo(
                instrument_token=99926000,
                exchange_token=0,
                tradingsymbol="Nifty 50",
                name="NIFTY",
                last_price=D("0"),
                expiry=None,
                strike=None,
                tick_size=D("0.05"),
                lot_size=1,
                instrument_type="",
                segment="NSE",
                exchange="NSE",
            )
        ]
        self.nfo_insts: List[InstrumentInfo] = []
        for strike in (24750, 24900, 24950, 25000, 25050, 25100, 25250):
            for typ in ("CE", "PE"):
                self.nfo_insts.append(
                    InstrumentInfo(
                        instrument_token=strike * 10 + (1 if typ == "CE" else 2),
                        exchange_token=0,
                        tradingsymbol=f"NIFTY{strike}{typ}",
                        name="NIFTY",
                        last_price=D("0"),
                        expiry=self.expiry,
                        strike=D(strike),
                        tick_size=D("0.05"),
                        lot_size=65,
                        instrument_type=typ,
                        segment="NFO-OPT",
                        exchange="NFO",
                    )
                )
        for strike in (50700, 50800, 50900, 51000, 51100, 51200, 51300):
            for typ in ("CE", "PE"):
                self.nfo_insts.append(
                    InstrumentInfo(
                        instrument_token=strike * 10 + (1 if typ == "CE" else 2),
                        exchange_token=0,
                        tradingsymbol=f"BANKNIFTY{strike}{typ}",
                        name="BANKNIFTY",
                        last_price=D("0"),
                        expiry=self.expiry,
                        strike=D(strike),
                        tick_size=D("0.05"),
                        lot_size=30,
                        instrument_type=typ,
                        segment="NFO-OPT",
                        exchange="NFO",
                    )
                )
        self.spots = {"Nifty 50": D("25000"), "Nifty Bank": D("51000")}
        self.spot_opens = {"Nifty 50": D("25000"), "Nifty Bank": D("51000")}
        self.opt: Dict[str, D] = {}
        self.opt_open: Dict[str, D] = {}
        self.reconciled_batches: List[List[str]] = []

    async def authenticate(self) -> bool:
        return True

    async def get_instruments(self, exchange: str = "NFO") -> List[InstrumentInfo]:
        return list(self.nse_insts) if str(exchange).upper() == "NSE" else list(self.nfo_insts)

    def get_spot_instrument(self, underlying: str):
        return spot_instrument(underlying, "angel")

    async def reconcile_market_data(self, instruments: Iterable[InstrumentInfo]) -> None:
        self.reconciled_batches.append([i.tradingsymbol for i in instruments])

    async def get_available_margin(self) -> D:
        return D("500000")

    async def place_order(self, request):
        raise AssertionError("paper mode must not hit place_order")

    async def modify_order(self, *args, **kwargs):
        raise AssertionError("unused")

    async def cancel_order(self, *args, **kwargs):
        raise AssertionError("unused")

    async def get_positions(self):
        return []

    async def get_order_status(self, broker_order_id: str):
        raise AssertionError("unused")

    async def get_quotes(self, instruments: Iterable[InstrumentInfo]) -> Dict[str, Quote]:
        out: Dict[str, Quote] = {}
        for inst in instruments:
            if inst.tradingsymbol in self.spots:
                px = self.spots[inst.tradingsymbol]
                op = self.spot_opens.get(inst.tradingsymbol, px)
                out[inst.tradingsymbol] = Quote(symbol=inst.tradingsymbol, ltp=px, open=op, bid=px, ask=px, depth_qty=1000, observed_at=getattr(self, "observed_at", None))
            else:
                ltp = self.opt.get(inst.tradingsymbol, D("110"))
                op = self.opt_open.get(inst.tradingsymbol, D("110"))
                out[inst.tradingsymbol] = Quote(
                    symbol=inst.tradingsymbol, ltp=ltp, open=op, bid=ltp - D("0.5"), ask=ltp + D("0.5"), depth_qty=5000, observed_at=getattr(self, "observed_at", None)
                )
        return out


class _NullSink:
    _buffer: list = []

    def record_tick(self, *args, **kwargs):
        pass

    def flush_to_disk(self, trading_date: str) -> str:
        return "none"


def test_angelone_get_instruments_cache_respects_exchange(monkeypatch, tmp_path):
    from src.brokers.angelone import adapter as adapter_mod

    raw_master = [
        {"exch_seg": "NSE", "symbol": "RELIANCE-EQ", "name": "RELIANCE", "token": "2885", "strike": "0", "expiry": "", "lotsize": "1", "tick_size": "0.05", "instrumenttype": "EQ"},
        {"exch_seg": "NFO", "symbol": "NIFTY26NOV25000CE", "name": "NIFTY", "token": "55555", "strike": "2500000", "expiry": "26NOV2026", "lotsize": "65", "tick_size": "0.05", "instrumenttype": "OPTIDX"},
    ]

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return raw_master

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            return FakeResp()

    monkeypatch.setattr(adapter_mod.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr("config.settings.BASE_DIR", Path(tmp_path))

    broker = AngelOneBrokerAdapter("k", "c", "p", "JBSWY3DPEHPK3PXP")

    async def scenario():
        nse = await broker.get_instruments("NSE")
        nfo = await broker.get_instruments("NFO")
        return nse, nfo

    nse, nfo = asyncio.run(scenario())
    assert [i.tradingsymbol for i in nse] == ["RELIANCE-EQ"]
    assert [i.tradingsymbol for i in nfo] == ["NIFTY26NOV25000CE"]
    assert nfo[0].instrument_type == "CE"


def test_live_exchange_and_underlying_switch_reloads_without_restart(tmp_path):
    today = _trading_day()

    async def scenario():
        test_engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'live.db').as_posix()}")
        async with test_engine.begin() as conn:
            await conn.run_sync(models.Base.metadata.create_all)
        test_session_factory = async_sessionmaker(test_engine, expire_on_commit=False)

        data = _MultiExchangeFakeData(today)
        broker = PaperBrokerAdapter(global_settings.paper_engine, data_source=data)
        clock = SimulatedClock(datetime.combine(today, datetime.min.time()).replace(hour=8, minute=55, tzinfo=IST))
        state: dict = {}
        logs: List[tuple] = []
        params = {
            "lots": 1,
            "stop_loss_points": 20.0,
            "target_points": 40.0,
            "exchange": "NSE",
            "underlying": "NIFTY",
            "strike_step": 50,
            "trigger_window_start": "09:15",
            "trigger_window_end": "11:30",
        }
        pool = StrikePoolConfig(
            ce_slots=[StrikeSlot(InstrumentSide.CE, offset, D("100")) for offset in (0, 50, -50)],
            pe_slots=[StrikeSlot(InstrumentSide.PE, offset, D("100")) for offset in (0, 50, -50)],
            strategy_version="paired_v1")
        notifier = type("N", (), {"send_message": lambda self, text: asyncio.sleep(0)})()

        engine = TradingEngine(
            global_settings,
            broker,
            clock,
            notifier,
            state,
            get_params=lambda: params,
            get_pool=lambda: pool,
            log=lambda *a: logs.append(a),
            session_factory=test_session_factory,
            sink=_NullSink(),
            poll_interval=1.0,
        )

        async def at(hh: int, mm: int, ss: int = 0):
            clock.set_time(datetime.combine(today, datetime.min.time()).replace(hour=hh, minute=mm, second=ss, tzinfo=IST))
            data.observed_at = clock.now()
            await engine.step()

        try:
            await engine.initialize()
            await at(9, 0)
            await at(9, 15, 0)
            # No paired NFO contracts are available on NSE, so entry must remain blocked.
            assert engine.ctx.open_captured is False
            assert "Missing required paired contracts" in engine.ctx.skip_reason
            assert engine.ctx.slot_insts == {}

            # Operator fixes Exchange NSE -> NFO live without restarting the engine
            params["exchange"] = "NFO"
            applied = await engine.apply_live_params(dict(params))
            assert applied is True
            await engine.apply_strike_pool(pool)
            await at(9, 15, 1)
            assert sorted(engine.ctx.slot_insts) == [
                "NIFTY24950CE",
                "NIFTY24950PE",
                "NIFTY25000CE",
                "NIFTY25000PE",
                "NIFTY25050CE",
                "NIFTY25050PE",
            ]
            assert any(sym == "NIFTY24950PE" for sym in data.reconciled_batches[-1])

            # Operator switches underlying NIFTY -> BANKNIFTY live without restarting
            params["underlying"] = "BANKNIFTY"
            params["strike_step"] = 100
            pool = StrikePoolConfig(
                ce_slots=[StrikeSlot(InstrumentSide.CE, offset, D("100")) for offset in (0, 100, -100)],
                pe_slots=[StrikeSlot(InstrumentSide.PE, offset, D("100")) for offset in (0, 100, -100)],
                strategy_version="paired_v1",
            )
            applied_bn = await engine.apply_live_params(dict(params))
            assert applied_bn is True
            assert engine.ctx.spot.tradingsymbol == "Nifty Bank"
            assert engine.ctx.open_captured is False

            await at(9, 16, 0)
            assert engine.ctx.open_captured is True, (engine.fsm.current_state, engine.ctx.prepared, engine.ctx.skip_reason, logs)
            assert engine.ctx.spot_open == D("51000")
            assert engine.fsm.current_state == BotState.EVALUATING_TRIGGERS
            assert sorted(engine.ctx.slot_insts) == [
                "BANKNIFTY50900CE",
                "BANKNIFTY50900PE",
                "BANKNIFTY51000CE",
                "BANKNIFTY51000PE",
                "BANKNIFTY51100CE",
                "BANKNIFTY51100PE",
            ]
        finally:
            await test_engine.dispose()

    asyncio.run(scenario())


def test_window_replacement_allows_next_trade_while_same_window_stays_sealed(tmp_path):
    today = _trading_day()

    async def scenario():
        from src.engine.trading_engine import TriggerWindowValidationError

        test_engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'multi_trades.db').as_posix()}")
        async with test_engine.begin() as conn:
            await conn.run_sync(models.Base.metadata.create_all)
        test_session_factory = async_sessionmaker(test_engine, expire_on_commit=False)

        data = _MultiExchangeFakeData(today)
        data.spots["Nifty 50"] = D("25050")
        for inst in data.nfo_insts:
            if inst.name == "NIFTY":
                if inst.instrument_type == "CE":
                    data.opt_open[inst.tradingsymbol] = D("90")
                    data.opt[inst.tradingsymbol] = D("60")
                else:
                    data.opt_open[inst.tradingsymbol] = D("120")
                    data.opt[inst.tradingsymbol] = D("70")
        data.opt["NIFTY25050CE"] = D("95")

        broker = PaperBrokerAdapter(global_settings.paper_engine, data_source=data)
        clock = SimulatedClock(datetime.combine(today, datetime.min.time()).replace(hour=8, minute=55, tzinfo=IST))
        state: dict = {}
        logs: List[tuple] = []
        params = {
            "lots": 1,
            "stop_loss_points": 20.0,
            "target_points": 40.0,
            "exchange": "NFO",
            "underlying": "NIFTY",
            "strike_step": 50,
            "trigger_window_start": "09:15",
            "trigger_window_end": "09:17",
        }
        pool = StrikePoolConfig(
            ce_slots=[StrikeSlot(InstrumentSide.CE, offset, D("100")) for offset in (0, 50, -50)],
            pe_slots=[StrikeSlot(InstrumentSide.PE, offset, D("100")) for offset in (0, 50, -50)],
            strategy_version="paired_v1")
        notifier = type("N", (), {"send_message": lambda self, text: asyncio.sleep(0)})()

        engine = TradingEngine(
            global_settings,
            broker,
            clock,
            notifier,
            state,
            get_params=lambda: params,
            get_pool=lambda: pool,
            log=lambda *a: logs.append(a),
            session_factory=test_session_factory,
            sink=_NullSink(),
            poll_interval=1.0,
        )

        async def at(hh: int, mm: int, ss: int = 0):
            clock.set_time(datetime.combine(today, datetime.min.time()).replace(hour=hh, minute=mm, second=ss, tzinfo=IST))
            data.observed_at = clock.now()
            await engine.step()

        try:
            await engine.initialize()
            await at(9, 0)
            await at(9, 15, 0)
            await at(9, 15, 1)
            data.opt["NIFTY25050CE"] = D("126")
            await at(9, 15, 2)
            await at(9, 15, 3)
            assert engine.fsm.current_state == BotState.POSITION_ACTIVE, (
                engine.fsm.current_state,
                engine.guard.trades_today,
                engine.state.get("pool"),
                logs[-6:],
            )
            assert engine.guard.trades_today == 1

            # Exit 1st trade via target hit (entry 126.25 + target 40 = 166.25) -> seals window into MONITORING_EOD
            data.opt["NIFTY25050CE"] = D("167")
            await at(9, 15, 4)
            assert engine.ctx.position is None
            assert engine.fsm.current_state == BotState.MONITORING_EOD
            assert engine.guard.window_traded is True

            # Live parameter reload (e.g. changing lots) does NOT reopen the already-traded window
            params["lots"] = 2
            applied = await engine.apply_live_params(dict(params))
            assert applied is True
            assert engine.fsm.current_state == BotState.MONITORING_EOD

            # Verify no SPOT_QUOTE_MISSING spam while waiting in MONITORING_EOD inside window
            before_logs = len(logs)
            await at(9, 16, 0)
            assert not any(entry[2] == "SPOT_QUOTE_MISSING" for entry in logs[before_logs:])

            # Option A validation: extending or overlapping the traded window fails
            with pytest.raises(TriggerWindowValidationError):
                await engine.update_trigger_window("09:15", "12:00")
            with pytest.raises(TriggerWindowValidationError):
                await engine.update_trigger_window("09:16", "11:45")
            assert engine.fsm.current_state == BotState.MONITORING_EOD

            # Valid Option A replacement: strictly future start (09:17 > 09:16)
            params["trigger_window_start"] = "09:17"
            params["trigger_window_end"] = "11:30"
            assert await engine.update_trigger_window("09:17", "11:30") is True
            assert engine.guard.window_traded is False
            assert engine.fsm.current_state == BotState.EVALUATING_TRIGGERS

            # Before 09:17: waits cleanly without entering
            data.opt["NIFTY25050CE"] = D("95")
            await at(9, 16, 30)
            assert engine.ctx.position is None

            # Inside 09:17-11:30: 2 consecutive qualifying ticks trigger Trade #2
            data.opt["NIFTY25050CE"] = D("95")
            data.spots["Nifty 50"] = D("25001")
            await at(9, 17, 0)
            data.spots["Nifty 50"] = D("25051")
            await at(9, 17, 1)
            data.opt["NIFTY25050CE"] = D("128")
            await at(9, 17, 2)
            data.opt["NIFTY25050CE"] = D("129")
            await at(9, 17, 3)
            assert engine.fsm.current_state == BotState.POSITION_ACTIVE, (
                engine.fsm.current_state,
                engine.guard.trades_today,
                engine.state.get("pool"),
                logs[-6:],
            )
            assert engine.guard.trades_today == 2

            # Close 2nd trade (entry 128.25 + target 40 = 168.25) -> window #2 sealed into MONITORING_EOD
            data.opt["NIFTY25050CE"] = D("170")
            await at(9, 17, 5)
            assert engine.ctx.position is None
            assert engine.guard.trades_today == 2
            assert engine.guard.window_traded is True
            assert engine.fsm.current_state == BotState.MONITORING_EOD
        finally:
            await test_engine.dispose()

    asyncio.run(scenario())


def test_live_risk_update_modifies_open_position_sl_and_target(tmp_path):
    today = _trading_day()

    async def scenario():
        test_engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'live_risk.db').as_posix()}")
        async with test_engine.begin() as conn:
            await conn.run_sync(models.Base.metadata.create_all)
        test_session_factory = async_sessionmaker(test_engine, expire_on_commit=False)

        data = _MultiExchangeFakeData(today)
        data.spots["Nifty 50"] = D("25050")
        for inst in data.nfo_insts:
            if inst.name == "NIFTY":
                if inst.instrument_type == "CE":
                    data.opt_open[inst.tradingsymbol] = D("90")
                    data.opt[inst.tradingsymbol] = D("60")
                else:
                    data.opt_open[inst.tradingsymbol] = D("120")
                    data.opt[inst.tradingsymbol] = D("70")
        data.opt["NIFTY25050CE"] = D("95")

        broker = PaperBrokerAdapter(global_settings.paper_engine, data_source=data)
        clock = SimulatedClock(datetime.combine(today, datetime.min.time()).replace(hour=8, minute=55, tzinfo=IST))
        state: dict = {}
        logs: List[tuple] = []
        params = {
            "lots": 1,
            "stop_loss_points": 20.0,
            "target_points": 40.0,
            "exchange": "NFO",
            "underlying": "NIFTY",
            "strike_step": 50,
            "trigger_window_start": "09:15",
            "trigger_window_end": "09:30",
        }
        pool = StrikePoolConfig(
            ce_slots=[StrikeSlot(InstrumentSide.CE, offset, D("100")) for offset in (0, 50, -50)],
            pe_slots=[StrikeSlot(InstrumentSide.PE, offset, D("100")) for offset in (0, 50, -50)],
            strategy_version="paired_v1",
        )
        notifier = type("N", (), {"send_message": lambda self, text: asyncio.sleep(0)})()

        engine = TradingEngine(
            global_settings,
            broker,
            clock,
            notifier,
            state,
            get_params=lambda: params,
            get_pool=lambda: pool,
            log=lambda *a: logs.append(a),
            session_factory=test_session_factory,
            sink=_NullSink(),
            poll_interval=1.0,
        )

        async def at(hh: int, mm: int, ss: int = 0):
            clock.set_time(datetime.combine(today, datetime.min.time()).replace(hour=hh, minute=mm, second=ss, tzinfo=IST))
            data.observed_at = clock.now()
            await engine.step()

        try:
            await engine.initialize()
            await at(9, 0)
            await at(9, 15, 0)
            await at(9, 15, 1)
            data.opt["NIFTY25050CE"] = D("128")
            await at(9, 15, 2)
            await at(9, 15, 3)

            assert engine.fsm.current_state == BotState.POSITION_ACTIVE
            pos = engine.ctx.position
            assert pos is not None
            entry = pos.entry_price
            assert pos.risk.current_stop_loss == entry - D("20")
            assert pos.risk.target_price == entry + D("40")

            # Live update while position is active: tighten SL to 10 pts, target to 15 pts, lots to 2
            applied = await engine.apply_live_params({**params, "lots": 2, "stop_loss_points": 10.0, "target_points": 15.0})
            assert applied is True
            assert engine.ctx.params["lots"] == 2
            assert pos.risk.current_stop_loss == entry - D("10")
            assert pos.risk.target_price == entry + D("15")
            assert pos.risk.exchange_stop_loss == entry - D("10")
            assert state["position"]["current_sl"] == float(entry - D("10"))
            assert state["position"]["target"] == float(entry + D("15"))

            # Verify DB Position row also reflects the updated SL & target
            async with test_session_factory() as sess:
                row = await sess.get(models.Position, pos.db_id)
                assert D(row.current_stop_loss) == entry - D("10")
                assert D(row.target_price) == entry + D("15")

            # Price reaching the new target (entry + 15) should exit immediately with TARGET_HIT
            data.opt["NIFTY25050CE"] = entry + D("15")
            await at(9, 15, 5)
            assert engine.ctx.position is None
            assert any(l[2] == "TARGET_HIT" for l in logs)
        finally:
            await test_engine.dispose()

    asyncio.run(scenario())
