import asyncio
from datetime import datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.api.routes.orders import position_row
from src.api.routes.reports import compute_summary
from src.storage.models import Base, Position
from src.storage.repository import PositionRepository


def test_interrupted_position_is_visible_but_not_counted_as_a_trade():
    async def run():
        db = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with db.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(db, expire_on_commit=False)
        async with sessions() as session:
            common = dict(trading_date="2026-12-08", symbol="NIFTYCE", trading_mode="PAPER", quantity=65,
                          entry_price=Decimal("137.35"), entry_time=datetime(2026, 12, 8, 4, 25),
                          current_stop_loss=Decimal("137.35"), target_price=Decimal("177.35"),
                          highest_ltp_seen=Decimal("159.40"))
            session.add_all([Position(**common, status="INTERRUPTED", exit_reason="SIMULATION_INTERRUPTED"),
                             Position(**common, status="CLOSED", exit_price=Decimal("150"), net_pnl=Decimal("100"))])
            await session.commit()
            interrupted = await PositionRepository.list_interrupted(session)
            closed = await PositionRepository.list_closed(session)
            assert len(interrupted) == 1 and position_row(interrupted[0])["exit_price"] is None
            summary = compute_summary([position_row(p) for p in closed])
            assert summary["metrics"]["total_trades"] == 1
            assert summary["metrics"]["losing_trades"] == 0
        await db.dispose()
    asyncio.run(run())
