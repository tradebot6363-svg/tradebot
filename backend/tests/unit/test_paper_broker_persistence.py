import asyncio
from decimal import Decimal
import pytest

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config.settings import global_settings
from src.brokers.mock.paper_broker import PaperBrokerAdapter
from src.brokers.models import BrokerOrderRequest, BrokerOrderSide, BrokerOrderType, Quote
from src.storage.models import PaperBrokerState


def test_paper_position_and_stop_survive_restart():
    async def run():
        db = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with db.begin() as conn:
            await conn.run_sync(PaperBrokerState.__table__.create)
        sessions = async_sessionmaker(db, expire_on_commit=False)
        broker = PaperBrokerAdapter(global_settings.paper_engine, session_factory=sessions, account_key="test")
        await broker.on_market_data({"NIFTYCE": Quote("NIFTYCE", Decimal("100"))})
        entry = await broker.place_order(BrokerOrderRequest("NIFTYCE", "NFO", BrokerOrderSide.BUY, 65,
                                                             BrokerOrderType.LIMIT, Decimal("101")))
        stop = await broker.place_order(BrokerOrderRequest("NIFTYCE", "NFO", BrokerOrderSide.SELL, 65,
                                                            BrokerOrderType.SL_LIMIT, Decimal("79"), Decimal("80")))
        restarted = PaperBrokerAdapter(global_settings.paper_engine, session_factory=sessions, account_key="test")
        assert (await restarted.get_positions())[0].quantity == 65
        assert (await restarted.get_order_status(entry.order_id)).filled_qty == 65
        assert (await restarted.get_order_status(stop.order_id)).status.value == "TRIGGER_PENDING"
        await restarted.on_market_data({"NIFTYCE": Quote("NIFTYCE", Decimal("80"))})
        again = PaperBrokerAdapter(global_settings.paper_engine, session_factory=sessions, account_key="test")
        assert await again.get_positions() == []
        assert (await again.get_order_status(stop.order_id)).status.value == "COMPLETE"
        await db.dispose()
    asyncio.run(run())


def test_failed_persistence_blocks_further_use_until_restart():
    async def run():
        db = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with db.begin() as conn:
            await conn.run_sync(PaperBrokerState.__table__.create)
        sessions = async_sessionmaker(db, expire_on_commit=False)
        broker = PaperBrokerAdapter(global_settings.paper_engine, session_factory=sessions, account_key="test")
        await broker.on_market_data({"NIFTYCE": Quote("NIFTYCE", Decimal("100"))})
        entry = await broker.place_order(BrokerOrderRequest("NIFTYCE", "NFO", BrokerOrderSide.BUY, 65,
                                                             BrokerOrderType.LIMIT, Decimal("101")))
        def unavailable():
            raise RuntimeError("database unavailable")
        broker._session_factory = unavailable
        with pytest.raises(RuntimeError, match="database unavailable"):
            await broker.place_order(BrokerOrderRequest("NIFTYCE", "NFO", BrokerOrderSide.SELL, 65,
                                                        BrokerOrderType.SL_LIMIT, Decimal("79"), Decimal("80")))
        with pytest.raises(RuntimeError, match="persistence is uncertain"):
            await broker.get_positions()
        restarted = PaperBrokerAdapter(global_settings.paper_engine, session_factory=sessions, account_key="test")
        assert (await restarted.get_positions())[0].quantity == 65
        assert (await restarted.get_order_status(entry.order_id)).filled_qty == 65
        assert len(await restarted.get_order_book()) == 1
        await db.dispose()
    asyncio.run(run())


def test_resting_paper_sells_cannot_both_fill_one_position():
    async def run():
        broker = PaperBrokerAdapter(global_settings.paper_engine)
        await broker.on_market_data({"NIFTYCE": Quote("NIFTYCE", Decimal("100"))})
        await broker.place_order(BrokerOrderRequest("NIFTYCE", "NFO", BrokerOrderSide.BUY, 65,
                                                    BrokerOrderType.LIMIT, Decimal("101")))
        req = lambda: BrokerOrderRequest("NIFTYCE", "NFO", BrokerOrderSide.SELL, 65,
                                        BrokerOrderType.SL_LIMIT, Decimal("79"), Decimal("80"))
        first, second = await broker.place_order(req()), await broker.place_order(req())
        await broker.on_market_data({"NIFTYCE": Quote("NIFTYCE", Decimal("80"))})
        assert (await broker.get_order_status(first.order_id)).status.value == "COMPLETE"
        assert (await broker.get_order_status(second.order_id)).status.value == "REJECTED"
        assert await broker.get_positions() == []
    asyncio.run(run())
