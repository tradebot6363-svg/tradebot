import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.brokers.models import BrokerOrderRequest, BrokerOrderSide, BrokerOrderStatus, BrokerOrderType, OrderStatusInfo
from src.core.clock import IST
from src.core.race_arbiter import RaceArbiter
from src.engine.trading_engine import TradingEngine
from src.execution.order_manager import OrderExecutionManager, PlacedOrder
from src.storage.models import Base, Order


def test_window_end_attempts_exit_at_cutoff_and_for_prior_day_position():
    async def run():
        engine = TradingEngine.__new__(TradingEngine)
        engine.arbiter = RaceArbiter("14:35", "14:40")
        engine._uncertain_positions = set()
        engine.ctx = SimpleNamespace(position=None)
        calls = []
        async def exit_position(now, reason, pos):
            calls.append((reason, pos.db_id))
            return False
        engine._exit = exit_position
        deadline = datetime(2026, 12, 8, 14, 40, tzinfo=IST)
        pos = SimpleNamespace(db_id=1, symbol="NIFTYCE", sl_order=None, last_ltp=None, window_end_at=deadline)
        await engine._manage_position(deadline - timedelta(seconds=1), {}, datetime.strptime("15:15", "%H:%M").time(), pos)
        assert not calls
        await engine._manage_position(deadline, {}, datetime.strptime("15:15", "%H:%M").time(), pos)
        assert calls == [("WINDOW_END", 1)]
        await engine._manage_position(deadline + timedelta(days=1), {}, datetime.strptime("15:15", "%H:%M").time(), pos)
        assert calls[-1] == ("WINDOW_END", 1)
    asyncio.run(run())


def test_entry_never_submitted_after_cutoff():
    async def run():
        db = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with db.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(db, expire_on_commit=False)
        calls = []
        async def submit(req):
            calls.append(req)
        manager = OrderExecutionManager(SimpleNamespace(place_order=submit))
        manager.entry_window_open = lambda: False
        request = BrokerOrderRequest("NIFTYCE", "NFO", BrokerOrderSide.BUY, 65, BrokerOrderType.LIMIT, Decimal("100"))
        async with sessions() as session:
            placed = await manager._submit(session, "late-entry", "2026-12-08", "ENTRY", "NIFTYCE",
                                           BrokerOrderSide.BUY, 65, request, "LIMIT", 1)
            row = (await session.execute(select(Order))).scalar_one()
            assert placed is None and not calls and row.status == "REJECTED"
        await db.dispose()
    asyncio.run(run())


def test_partial_fill_during_cutoff_cancellation_is_not_discarded():
    async def run():
        class Session:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
        engine = TradingEngine.__new__(TradingEngine)
        engine.arbiter = RaceArbiter("14:35", "14:40")
        pend = SimpleNamespace(placed=PlacedOrder("A", 1, BrokerOrderStatus.OPEN),
                               instrument=SimpleNamespace(tradingsymbol="NIFTYCE"), qty=65)
        engine.ctx = SimpleNamespace(pending=pend)
        engine.session_factory = Session
        statuses = iter([OrderStatusInfo("A", BrokerOrderStatus.OPEN),
                         OrderStatusInfo("A", BrokerOrderStatus.CANCELLED, 20, Decimal("100"))])
        async def sync(*args): return next(statuses)
        async def cancel(*args): return True
        engine.om = SimpleNamespace(sync_order=sync, cancel=cancel)
        captured = []
        async def open_position(session, now, pending, price, quantity): captured.append((price, quantity))
        engine._open_position = open_position
        await engine._manage_pending_entry(datetime(2026, 12, 8, 14, 40, tzinfo=IST))
        assert captured == [(Decimal("100"), 20)]
    asyncio.run(run())


def test_window_exit_keeps_stop_when_bid_is_missing():
    async def run():
        class Session:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
        engine = TradingEngine.__new__(TradingEngine)
        engine._uncertain_positions = set()
        engine.ctx = SimpleNamespace(params={"exchange": "NFO"})
        engine.session_factory = Session
        engine._log = lambda *args: None
        async def sync(*args): return OrderStatusInfo("SL", BrokerOrderStatus.TRIGGER_PENDING)
        cancelled = []
        async def cancel(*args): cancelled.append(True)
        async def quotes(*args): return {}
        engine.om = SimpleNamespace(sync_order=sync, cancel=cancel)
        engine.broker = SimpleNamespace(get_quotes=quotes)
        pos = SimpleNamespace(db_id=1, symbol="NIFTYCE", sl_order=object(), instrument=object(),
                              exiting=False, last_exit_attempt=None)
        assert not await engine._exit(datetime(2026, 12, 8, 14, 40, tzinfo=IST), "WINDOW_END", pos)
        assert not cancelled and pos.sl_order is not None
    asyncio.run(run())
