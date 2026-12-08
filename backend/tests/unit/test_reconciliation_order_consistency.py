import asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.brokers.models import BrokerOrderSide, BrokerOrderSnapshot, BrokerOrderStatus
from src.execution.reconciler import StartupReconciler
from src.storage.models import Base, Order


def test_terminal_broker_order_cannot_match_local_active_order():
    async def run():
        db = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with db.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(db, expire_on_commit=False)
        broker = type("Broker", (), {
            "get_positions": lambda self: asyncio.sleep(0, result=[]),
            "get_order_book": lambda self: asyncio.sleep(0, result=[
                BrokerOrderSnapshot("A", "NIFTYCE", "NFO", BrokerOrderSide.BUY, 65, BrokerOrderStatus.COMPLETE)
            ]),
        })()
        async with sessions() as session:
            session.add(Order(idempotency_key="test", trading_date="2026-12-08", instrument_symbol="NIFTYCE",
                              order_purpose="ENTRY", side="BUY", quantity=65, order_type="LIMIT",
                              status="SUBMITTED", broker_order_id="A", exchange="NFO", trading_mode="PAPER"))
            await session.commit()
            result = await StartupReconciler(broker).reconcile(session, "2026-12-08", "NIFTY", "PAPER")
            assert result["status"] == "RECONCILIATION_MISMATCH"
            assert result["mismatched_orders"][0]["order_id"] == "A"
        await db.dispose()
    asyncio.run(run())
