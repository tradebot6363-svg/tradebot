from datetime import datetime, timedelta
from decimal import Decimal
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.core.clock import IST
from src.storage.models import Base, EventLog, Fill, Order, Position, Signal
from src.storage.pdf_report import generate_backup_pdf
from src.storage.retention import ActiveTradeError, purge_all_closed_history, purge_old_history


def test_generate_backup_pdf_returns_valid_pdf_bytes():
    now = datetime(2026, 12, 22, 11, 30, tzinfo=IST)
    summary = {
        "metrics": {
            "total_trades": 1, "winning_trades": 1, "losing_trades": 0,
            "win_rate_pct": 100.0, "profit_factor": None,
            "gross_pnl": 500.0, "total_charges": 40.0, "net_pnl": 460.0, "max_drawdown": 0.0,
        },
        "breakdown": {"ce_count": 1, "ce_pnl": 460.0, "pe_count": 0, "pe_pnl": 0.0},
    }
    closed = [{
        "date": "2026-12-22", "symbol": "NIFTY26D2225550CE", "quantity": 65,
        "entry_price": 120.0, "exit_price": 127.69, "exit_reason": "TARGET", "net_pnl": 460.0,
    }]
    orders = [{
        "date": "2026-12-22", "time": "09:16:00", "purpose": "ENTRY",
        "symbol": "NIFTY26D2225550CE", "side": "BUY", "qty": 65, "price": 120.0, "status": "FILLED",
    }]
    pdf = generate_backup_pdf(summary, closed, orders, now)
    assert pdf.startswith(b"%PDF-1.4")
    assert pdf.rstrip().endswith(b"%%EOF")


async def test_purge_old_history_keeps_last_15_days_and_open_positions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'retention.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)

    now = datetime(2026, 12, 22, 11, 30, tzinfo=IST)
    old_dt = now - timedelta(days=16)
    recent_dt = now - timedelta(days=5)
    old_date = old_dt.date().isoformat()
    recent_date = recent_dt.date().isoformat()

    try:
        async with Session() as s:
            s.add_all([
                EventLog(timestamp=old_dt, level="INFO", category="STRATEGY", event_name="OLD", details="old"),
                EventLog(timestamp=recent_dt, level="INFO", category="STRATEGY", event_name="NEW", details="new"),
                Signal(trading_date=old_date, generated_at=old_dt, instrument="CE", trading_symbol="OLDCE",
                       side="BUY", trigger_ltp=Decimal("100"), is_winning_signal=True, arbitration_note="old"),
                Signal(trading_date=recent_date, generated_at=recent_dt, instrument="CE", trading_symbol="NEWCE",
                       side="BUY", trigger_ltp=Decimal("100"), is_winning_signal=True, arbitration_note="new"),
            ])
            old_ord = Order(
                idempotency_key="old-entry", trading_date=old_date, instrument_symbol="OLDCE",
                order_purpose="ENTRY", side="BUY", quantity=50, order_type="MARKET", status="FILLED",
            )
            open_ord = Order(
                idempotency_key="open-entry", trading_date=old_date, instrument_symbol="OPENCE",
                order_purpose="ENTRY", side="BUY", quantity=50, order_type="MARKET", status="FILLED",
            )
            s.add_all([old_ord, open_ord])
            await s.flush()
            s.add(Fill(order_id=old_ord.id, broker_fill_id="fill-old", fill_time=old_dt, filled_quantity=50, fill_price=Decimal("100")))
            s.add(Position(
                trading_date=old_date, symbol="OLDCE", entry_order_id=old_ord.id, quantity=50,
                entry_price=Decimal("100"), entry_time=old_dt, current_stop_loss=Decimal("90"),
                target_price=Decimal("120"), highest_ltp_seen=Decimal("110"), status="CLOSED",
            ))
            s.add(Position(
                trading_date=old_date, symbol="OPENCE", entry_order_id=open_ord.id, quantity=50,
                entry_price=Decimal("100"), entry_time=old_dt, current_stop_loss=Decimal("90"),
                target_price=Decimal("120"), highest_ltp_seen=Decimal("100"), status="OPEN",
            ))
            await s.commit()

        async with Session() as s:
            counts = await purge_old_history(s, retain_days=15, now=now)
            assert counts["events_log"] == 1
            assert counts["signals"] == 1
            assert counts["positions"] == 1
            assert counts["orders"] == 1
            assert counts["fills"] == 1

            remaining_events = list((await s.execute(select(EventLog.event_name))).scalars().all())
            remaining_positions = list((await s.execute(select(Position.symbol))).scalars().all())
            assert remaining_events == ["NEW"]
            assert remaining_positions == ["OPENCE"]

            with pytest.raises(ActiveTradeError):
                await purge_all_closed_history(s)
    finally:
        await engine.dispose()
