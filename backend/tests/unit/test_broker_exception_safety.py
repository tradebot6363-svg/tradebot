import asyncio
from decimal import Decimal
from types import SimpleNamespace
import pytest

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.brokers.angelone.adapter import AngelOneBrokerAdapter
from src.brokers.models import BrokerOrderRequest, BrokerOrderSide, BrokerOrderStatus, BrokerOrderType
from src.execution.order_manager import OrderExecutionManager, PlacedOrder
from src.storage.models import Base, Order


def test_angel_timeouts_and_empty_acknowledgements_are_unknown():
    async def run():
        req = BrokerOrderRequest("NIFTYCE", "NFO", BrokerOrderSide.BUY, 65, BrokerOrderType.LIMIT, Decimal("100"))
        def timeout(*args, **kwargs):
            raise TimeoutError("response lost")
        angel = AngelOneBrokerAdapter("key", "client", "password", "JBSWY3DPEHPK3PXP")
        angel._smart_api = SimpleNamespace(placeOrder=timeout)
        angel.get_symbol_token = lambda symbol: "123"
        assert (await angel.place_order(req)).status == BrokerOrderStatus.UNKNOWN
        angel._smart_api.placeOrder = lambda *args: None
        assert (await angel.place_order(req)).status == BrokerOrderStatus.UNKNOWN

    asyncio.run(run())


def test_kite_timeouts_and_empty_acknowledgements_are_unknown():
    pytest.importorskip("kiteconnect")
    from src.brokers.kite.adapter import KiteBrokerAdapter
    async def run():
        req = BrokerOrderRequest("NIFTYCE", "NFO", BrokerOrderSide.BUY, 65, BrokerOrderType.LIMIT, Decimal("100"))
        def timeout(*args, **kwargs):
            raise TimeoutError("response lost")
        kite = KiteBrokerAdapter.__new__(KiteBrokerAdapter)
        kite.kite = SimpleNamespace(ORDER_TYPE_MARKET="MARKET", ORDER_TYPE_LIMIT="LIMIT", ORDER_TYPE_SL="SL",
                                    ORDER_TYPE_SLM="SLM", TRANSACTION_TYPE_BUY="BUY", TRANSACTION_TYPE_SELL="SELL",
                                    VARIETY_REGULAR="regular", PRODUCT_MIS="MIS", place_order=timeout)
        assert (await kite.place_order(req)).status == BrokerOrderStatus.UNKNOWN
        kite.kite.place_order = lambda **kwargs: None
        assert (await kite.place_order(req)).status == BrokerOrderStatus.UNKNOWN
    asyncio.run(run())


def test_cancel_ack_does_not_mark_order_cancelled_without_confirmation():
    async def run():
        db = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with db.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(db, expire_on_commit=False)
        broker = SimpleNamespace(cancel_order=lambda oid: asyncio.sleep(0, result=True))
        manager = OrderExecutionManager(broker)
        async with sessions() as session:
            order = Order(idempotency_key="cancel-test", trading_date="2026-12-08", instrument_symbol="NIFTYCE",
                          order_purpose="ENTRY", side="BUY", quantity=65, order_type="LIMIT",
                          status="SUBMITTED", broker_order_id="ABC", trading_mode="PAPER")
            session.add(order)
            await session.commit()
            assert await manager.cancel(session, PlacedOrder("ABC", order.id, BrokerOrderStatus.OPEN))
            assert (await session.execute(select(Order))).scalar_one().status == "SUBMITTED"
        await db.dispose()
    asyncio.run(run())
