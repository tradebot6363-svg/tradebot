import asyncio
from decimal import Decimal
from types import SimpleNamespace

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.brokers.kotakneo.adapter import KotakNeoBrokerAdapter
from src.brokers.models import BrokerOrderRequest, BrokerOrderSide, BrokerOrderStatus, BrokerOrderType
from src.execution.order_manager import OrderExecutionManager
from src.storage.models import Base, Order


def test_kotak_order_submission_outcomes_lock_and_do_not_retry():
    async def run():
        db = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with db.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(db, expire_on_commit=False)
        adapter = KotakNeoBrokerAdapter(api_key="key", ucc="ucc", mobile_number="1234567890", mpin="1234", totp_secret="ABC")
        adapter._session = SimpleNamespace()
        request = BrokerOrderRequest("NIFTYCE", "NFO", BrokerOrderSide.BUY, 65, BrokerOrderType.LIMIT, Decimal("100"))
        calls = []
        async def timeout(*args):
            calls.append(1)
            raise httpx.ReadTimeout("response lost")
        adapter._post_jdata = timeout
        manager = OrderExecutionManager(adapter, max_retries=3, retry_delay_ms=0, trading_mode="LIVE", broker_name="KOTAKNEO")
        locked = []
        manager.on_ambiguous_submission = lambda: locked.append(True)
        async with sessions() as session:
            result = await manager._submit(session, "test-entry", "2026-12-08", "ENTRY", "NIFTYCE",
                                           BrokerOrderSide.BUY, 65, request, "LIMIT", 3)
            order = (await session.execute(select(Order))).scalar_one()
            assert result is None and order.status == "UNKNOWN" and order.broker_order_id is None
        assert len(calls) == 1 and locked == [True]

        async def incomplete(*args):
            return {"stat": "Ok"}
        adapter._post_jdata = incomplete
        assert (await adapter.place_order(request)).status == BrokerOrderStatus.UNKNOWN

        async def rejected(*args):
            return {"stat": "Not_Ok", "emsg": "rejected"}
        adapter._post_jdata = rejected
        assert (await adapter.place_order(request)).status == BrokerOrderStatus.REJECTED

        async def accepted(*args):
            return {"stat": "Ok", "nOrdNo": "123"}
        adapter._post_jdata = accepted
        placed = await adapter.place_order(request)
        assert placed.status == BrokerOrderStatus.OPEN and placed.order_id == "123"
        await db.dispose()
    asyncio.run(run())
