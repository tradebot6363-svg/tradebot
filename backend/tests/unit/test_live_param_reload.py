"""Unit tests for zero-restart live updates of exchange, underlying, and strike_step."""
import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Dict, Iterable, List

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
        for strike in (24750, 24900, 24950, 25050, 25100, 25250):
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
                out[inst.tradingsymbol] = Quote(symbol=inst.tradingsymbol, ltp=px, open=px, bid=px, ask=px, depth_qty=1000)
            else:
                out[inst.tradingsymbol] = Quote(
                    symbol=inst.tradingsymbol, ltp=D("110"), open=D("110"), bid=D("109.5"), ask=D("110.5"), depth_qty=5000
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
        pool = StrikePoolConfig.default(ce_avg=D("100"), pe_avg=D("95"))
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
            await engine.step()

        try:
            await engine.initialize()
            await at(9, 0)
            await at(9, 15, 0)
            # Started on NSE: market open is captured, but zero NFO options resolved
            assert engine.ctx.open_captured is True, (engine.fsm.current_state, engine.ctx.prepared, engine.ctx.skip_reason, logs)
            assert engine.ctx.slot_insts == {}

            # Operator fixes Exchange NSE -> NFO live without restarting the engine
            params["exchange"] = "NFO"
            applied = await engine.apply_live_params(dict(params))
            assert applied is True
            await engine.apply_strike_pool(pool)
            assert sorted(engine.ctx.slot_insts) == [
                "NIFTY24750PE",
                "NIFTY24900PE",
                "NIFTY24950PE",
                "NIFTY25050CE",
                "NIFTY25100CE",
                "NIFTY25250CE",
            ]
            assert any(sym == "NIFTY24950PE" for sym in data.reconciled_batches[-1])

            # Operator switches underlying NIFTY -> BANKNIFTY live without restarting
            params["underlying"] = "BANKNIFTY"
            params["strike_step"] = 100
            pool = StrikePoolConfig(
                ce_slots=[StrikeSlot(InstrumentSide.CE, 100), StrikeSlot(InstrumentSide.CE, 200)],
                pe_slots=[StrikeSlot(InstrumentSide.PE, -100), StrikeSlot(InstrumentSide.PE, -200)],
                ce_default_average=D("100"),
                pe_default_average=D("95"),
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
                "BANKNIFTY50800PE",
                "BANKNIFTY50900PE",
                "BANKNIFTY51100CE",
                "BANKNIFTY51200CE",
            ]
        finally:
            await test_engine.dispose()

    asyncio.run(scenario())
