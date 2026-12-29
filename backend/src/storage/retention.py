"""
src/storage/retention.py
15-day automatic retention cleanup and safe manual history purge.
Active/open positions, pending orders, and settings/pool versions are never deleted.
"""
from datetime import datetime, timedelta
from typing import Dict, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.clock import IST
from src.storage.models import (
    BrokerEvent,
    ConditionEvaluation,
    EventLog,
    Fill,
    MarketOpenPrice,
    Order,
    PnLDaily,
    Position,
    PositionExitAllocation,
    Signal,
    TradingWindowState,
)

DEFAULT_RETENTION_DAYS = 15
_TERMINAL_ORDER_STATUSES = ("FILLED", "CANCELLED", "REJECTED", "UNKNOWN")


class ActiveTradeError(RuntimeError):
    """Raised when a full history delete is requested while a position or order is still active."""


async def purge_old_history(
    session: AsyncSession,
    retain_days: int = DEFAULT_RETENTION_DAYS,
    now: Optional[datetime] = None,
) -> Dict[str, int]:
    """Delete historical records older than `retain_days` days while preserving active trades."""
    ref = now or datetime.now(IST)
    cutoff_dt = ref - timedelta(days=retain_days)
    cutoff_date = (ref.date() - timedelta(days=retain_days)).isoformat()

    counts: Dict[str, int] = {}

    counts["events_log"] = (await session.execute(
        delete(EventLog).where(EventLog.timestamp < cutoff_dt)
    )).rowcount or 0
    counts["condition_evaluations"] = (await session.execute(
        delete(ConditionEvaluation).where(ConditionEvaluation.timestamp < cutoff_dt)
    )).rowcount or 0
    counts["broker_events"] = (await session.execute(
        delete(BrokerEvent).where(BrokerEvent.occurred_at < cutoff_dt)
    )).rowcount or 0
    counts["market_open_prices"] = (await session.execute(
        delete(MarketOpenPrice).where(MarketOpenPrice.trading_date < cutoff_date)
    )).rowcount or 0
    counts["trading_window_states"] = (await session.execute(
        delete(TradingWindowState).where(TradingWindowState.trading_date < cutoff_date)
    )).rowcount or 0
    counts["signals"] = (await session.execute(
        delete(Signal).where(Signal.trading_date < cutoff_date)
    )).rowcount or 0
    # Snapshot closed trades into the permanent PnLDaily ledger before purging old detailed rows.
    from src.storage.repository import PnLDailyRepository
    await PnLDailyRepository.backfill_missing_dates(session)
    counts["pnl_daily"] = 0

    old_closed_pos_ids = list((await session.execute(
        select(Position.id).where(Position.trading_date < cutoff_date, Position.status != "OPEN")
    )).scalars().all())
    if old_closed_pos_ids:
        counts["position_exit_allocations"] = (await session.execute(
            delete(PositionExitAllocation).where(PositionExitAllocation.position_id.in_(old_closed_pos_ids))
        )).rowcount or 0
        counts["positions"] = (await session.execute(
            delete(Position).where(Position.id.in_(old_closed_pos_ids))
        )).rowcount or 0
    else:
        counts["position_exit_allocations"] = 0
        counts["positions"] = 0

    referenced_order_ids = set()
    for entry_oid, exit_oid in (await session.execute(select(Position.entry_order_id, Position.exit_order_id))).all():
        if entry_oid is not None:
            referenced_order_ids.add(entry_oid)
        if exit_oid is not None:
            referenced_order_ids.add(exit_oid)

    old_order_q = select(Order.id).where(
        Order.trading_date < cutoff_date,
        Order.status.in_(_TERMINAL_ORDER_STATUSES),
    )
    if referenced_order_ids:
        old_order_q = old_order_q.where(Order.id.notin_(referenced_order_ids))
    old_order_ids = list((await session.execute(old_order_q)).scalars().all())
    if old_order_ids:
        counts["fills"] = (await session.execute(
            delete(Fill).where(Fill.order_id.in_(old_order_ids))
        )).rowcount or 0
        counts["orders"] = (await session.execute(
            delete(Order).where(Order.id.in_(old_order_ids))
        )).rowcount or 0
    else:
        counts["fills"] = 0
        counts["orders"] = 0

    await session.commit()
    return counts


async def purge_all_closed_history(
    session: AsyncSession,
    include_events: bool = True,
    clear_pnl_ledger: bool = False,
) -> Dict[str, int]:
    """Delete all historical trade/order/report records when no open position or pending order exists."""
    open_pos = (await session.execute(select(Position.id).where(Position.status == "OPEN").limit(1))).scalar_one_or_none()
    if open_pos is not None:
        raise ActiveTradeError("Cannot delete history while an open position exists")
    pending_ord = (await session.execute(
        select(Order.id).where(Order.status.notin_(_TERMINAL_ORDER_STATUSES)).limit(1)
    )).scalar_one_or_none()
    if pending_ord is not None:
        raise ActiveTradeError("Cannot delete history while an active or pending order exists")

    from src.storage.repository import PnLDailyRepository
    await PnLDailyRepository.backfill_missing_dates(session)

    counts: Dict[str, int] = {}
    counts["position_exit_allocations"] = (await session.execute(delete(PositionExitAllocation))).rowcount or 0
    counts["positions"] = (await session.execute(delete(Position))).rowcount or 0
    counts["fills"] = (await session.execute(delete(Fill))).rowcount or 0
    counts["orders"] = (await session.execute(delete(Order))).rowcount or 0
    counts["signals"] = (await session.execute(delete(Signal))).rowcount or 0
    counts["pnl_daily"] = (
        (await session.execute(delete(PnLDaily))).rowcount or 0
        if clear_pnl_ledger
        else 0
    )
    counts["condition_evaluations"] = (await session.execute(delete(ConditionEvaluation))).rowcount or 0
    counts["broker_events"] = (await session.execute(delete(BrokerEvent))).rowcount or 0
    counts["market_open_prices"] = (await session.execute(delete(MarketOpenPrice))).rowcount or 0
    counts["trading_window_states"] = (await session.execute(delete(TradingWindowState))).rowcount or 0
    if include_events:
        counts["events_log"] = (await session.execute(delete(EventLog))).rowcount or 0
    await session.commit()
    return counts
